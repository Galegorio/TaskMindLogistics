"""Missão 5: integridade, idempotência, concorrência e falhas no meio da transação."""

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.domain.exceptions import (
    AlreadyAssignedError,
    CapacityExceededError,
    ConcurrentModificationError,
    CourierUnavailableError,
    DuplicateOrderError,
    IdempotencyConflictError,
    InvalidTransitionError,
    OrderBlockedError,
    UnknownCourierError,
    UnknownOrderError,
    ValidationError,
)
from app.domain.models import OrderStatus
from app.repositories.orders import OrderRepository
from tests.factories import make_courier, make_order

S = OrderStatus


def seed(repo, n_couriers=2, **order_kw):
    repo.add_order(make_order("P1", **order_kw))
    for i in range(1, n_couriers + 1):
        repo.add_courier(make_courier(f"D{i}", capacity=10))


def events(repo, name, order_id="P1"):
    return [e for e in repo.audit_events(order_id) if e["event"] == name]


def raw(repo, sql, args=()):
    conn = sqlite3.connect(repo._path)
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def test_roundtrip_and_duplicates(repo):
    o = make_order("P1", dependencies=("P0",), weight=2.5)
    repo.add_order(o)
    assert repo.get_order("P1") == o and repo.get_order("NOPE") is None
    with pytest.raises(DuplicateOrderError):
        repo.add_order(o)
    repo.add_courier(make_courier("D1"))
    with pytest.raises(ValidationError, match="já existe"):
        repo.add_courier(make_courier("D1"))
    assert [c.id for c in repo.list_couriers()] == ["D1"]


def test_happy_path_updates_everything_and_audits(repo):
    seed(repo)
    r = repo.process_order("P1", "D1", "k1")
    assert (r.status, r.replayed) == ("assigned", False)
    order = repo.get_order("P1")
    assert order.status is S.ASSIGNED and order.assigned_to == "D1"
    assert repo.assignments() == {"P1": "D1"}
    assert len(events(repo, "ORDER_ASSIGNED")) == 1


def test_idempotent_replay_does_not_execute_again(repo):
    seed(repo)
    first = repo.process_order("P1", "D1", "k1")
    again = repo.process_order("P1", "D1", "k1")
    assert (first.replayed, again.replayed) == (False, True)
    assert repo.assignments() == {"P1": "D1"}
    assert len(events(repo, "ORDER_ASSIGNED")) == 1 and len(events(repo, "ORDER_ASSIGN_REPLAYED")) == 1
    repo.transition("P1", S.PENDING)  # mesmo que o estado mude depois, a chave devolve a resposta original
    assert repo.process_order("P1", "D1", "k1").replayed is True
    assert repo.get_order("P1").status is S.PENDING


def test_same_key_with_different_payload_conflicts(repo):
    seed(repo)
    repo.process_order("P1", "D1", "k1")
    with pytest.raises(IdempotencyConflictError):
        repo.process_order("P1", "D2", "k1")
    assert repo.get_order("P1").assigned_to == "D1"


def test_second_assignment_with_new_key_is_rejected_and_state_unchanged(repo):
    seed(repo)
    repo.process_order("P1", "D1", "k1")
    with pytest.raises(AlreadyAssignedError, match="D1"):
        repo.process_order("P1", "D2", "k2")
    assert repo.assignments() == {"P1": "D1"} and repo.get_order("P1").assigned_to == "D1"
    assert len(events(repo, "ORDER_ASSIGN_REJECTED")) == 1
    assert raw(repo, "SELECT COUNT(*) FROM idempotency_keys WHERE key='k2'")[0][0] == 0  # falha não consome a chave


def test_business_rule_rejections(repo):
    seed(repo)
    repo.add_courier(make_courier("OFF", active=False))
    with pytest.raises(UnknownOrderError):
        repo.process_order("NOPE", "D1", "a")
    with pytest.raises(UnknownCourierError):
        repo.process_order("P1", "NOPE", "b")
    with pytest.raises(CourierUnavailableError):
        repo.process_order("P1", "OFF", "c")
    with pytest.raises(ValidationError):
        repo.process_order("P1", "D1", "  ")
    assert repo.get_order("P1").status is S.PENDING and repo.assignments() == {}


def test_capacity_counts_assigned_load_and_is_freed_by_cancellation(repo):
    seed(repo, weight=6)
    repo.add_order(make_order("P2", weight=6))
    repo.process_order("P1", "D1", "a")
    with pytest.raises(CapacityExceededError):
        repo.process_order("P2", "D1", "b")
    repo.transition("P1", S.CANCELLED)
    assert repo.process_order("P2", "D1", "b").replayed is False
    assert repo.assignments() == {"P2": "D1"}


def test_dependencies_block_assignment_until_delivered(repo):
    seed(repo)
    repo.add_order(make_order("P2", dependencies=("P1",)))
    with pytest.raises(OrderBlockedError, match="P1"):
        repo.process_order("P2", "D2", "x")
    repo.process_order("P1", "D1", "a")
    repo.start_delivery("P1", 0, "s")
    repo.complete_delivery("P1", 10, "d")
    assert repo.process_order("P2", "D2", "y").status == "assigned"


def test_order_cancelled_during_planning_cannot_be_assigned(repo):
    seed(repo)
    repo.transition("P1", S.CANCELLED)
    with pytest.raises(InvalidTransitionError):
        repo.process_order("P1", "D1", "late-request")
    assert repo.get_order("P1").status is S.CANCELLED and repo.assignments() == {}


def test_invalid_transitions_are_rejected(repo):
    seed(repo)
    with pytest.raises(UnknownOrderError):
        repo.transition("NOPE", S.CANCELLED)
    with pytest.raises(InvalidTransitionError):
        repo.transition("P1", S.DELIVERED)  # pending -> delivered
    repo.process_order("P1", "D1", "a")
    with pytest.raises(InvalidTransitionError):
        repo.transition("P1", S.DELIVERED)  # assigned -> delivered (falta in_transit)
    repo.start_delivery("P1", 0, "s")
    with pytest.raises(InvalidTransitionError):
        repo.transition("P1", S.CANCELLED)  # em trânsito não cancela
    repo.complete_delivery("P1", 10, "d")
    for target in (S.PENDING, S.CANCELLED, S.ASSIGNED):
        with pytest.raises(InvalidTransitionError):
            repo.transition("P1", target)  # estado final
    assert repo.get_order("P1").status is S.DELIVERED


def test_release_to_pending_frees_the_assignment_slot(repo):
    seed(repo)
    repo.process_order("P1", "D1", "a")
    repo.transition("P1", S.PENDING)
    assert repo.assignments() == {} and repo.get_order("P1").assigned_to is None
    assert repo.process_order("P1", "D2", "b").courier_id == "D2"
    assert [e["details"]["to"] for e in events(repo, "ORDER_STATUS_CHANGED")] == ["pending"]


# ------------------------------------------------------------------ falhas no meio da transação
@pytest.mark.parametrize("stage", ["before_update", "after_update", "after_assignment"])
def test_failure_mid_transaction_leaves_no_partial_state(repo, stage):
    seed(repo)

    def boom(s, conn):
        if s == stage:
            raise RuntimeError("falha injetada")

    repo._fault_hook = boom
    with pytest.raises(RuntimeError, match="falha injetada"):
        repo.process_order("P1", "D1", "k1")
    assert repo.get_order("P1").status is S.PENDING and repo.get_order("P1").assigned_to is None
    assert repo.assignments() == {}
    assert raw(repo, "SELECT COUNT(*) FROM idempotency_keys")[0][0] == 0
    assert events(repo, "ORDER_ASSIGNED") == [] and len(events(repo, "ORDER_ASSIGN_REJECTED")) == 1
    repo._fault_hook = None  # a mesma chave pode ser reenviada com sucesso
    assert repo.process_order("P1", "D1", "k1").replayed is False
    assert repo.get_order("P1").status is S.ASSIGNED


def test_conditional_update_catches_status_changed_between_check_and_write(repo):
    """Simula a corrida check-then-act: outro escritor muda o status depois da checagem."""
    seed(repo)

    def racer(stage, conn):
        if stage == "before_update":
            conn.execute("UPDATE orders SET status='cancelled' WHERE id='P1'")

    repo._fault_hook = racer
    with pytest.raises(ConcurrentModificationError):
        repo.process_order("P1", "D1", "k1")
    repo._fault_hook = None
    assert repo.get_order("P1").status is S.PENDING and repo.assignments() == {}  # tudo revertido


# ------------------------------------------------------------------ restrições do próprio banco
def test_database_enforces_single_assignment_even_if_application_is_bypassed(repo):
    seed(repo)
    repo.process_order("P1", "D1", "k1")
    with pytest.raises(sqlite3.IntegrityError):
        sqlite3.connect(repo._path).execute("INSERT INTO assignments(order_id, courier_id) VALUES ('P1','D2')")


def test_database_rejects_invalid_status_and_priority(repo):
    seed(repo)
    conn = sqlite3.connect(repo._path)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE orders SET status='flying' WHERE id='P1'")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE orders SET priority=9 WHERE id='P1'")
    conn.close()


# ------------------------------------------------------------------ concorrência
def run_parallel(repo, jobs):
    barrier = threading.Barrier(len(jobs))

    def run(job):
        barrier.wait()
        try:
            return ("ok", repo.process_order(*job))
        except Exception as exc:  # noqa: BLE001
            return ("err", exc)

    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        return list(pool.map(run, jobs))


def test_concurrent_assignments_of_same_order_yield_exactly_one_winner(repo):
    for round_ in range(5):
        oid = f"R{round_}"
        repo.add_order(make_order(oid))
    for i in range(8):
        repo.add_courier(make_courier(f"D{i}", capacity=100))
    for round_ in range(5):
        oid = f"R{round_}"
        results = run_parallel(repo, [(oid, f"D{i}", f"{oid}-key{i}") for i in range(8)])
        winners = [r for kind, r in results if kind == "ok"]
        losers = [r for kind, r in results if kind == "err"]
        assert len(winners) == 1
        assert len(losers) == 7 and all(isinstance(e, AlreadyAssignedError) for e in losers)
        assert raw(repo, "SELECT COUNT(*) FROM assignments WHERE order_id=?", (oid,))[0][0] == 1
        assert repo.get_order(oid).assigned_to == winners[0].courier_id
        assert len(events(repo, "ORDER_ASSIGNED", oid)) == 1


def test_concurrent_duplicate_requests_with_same_key_apply_once(repo):
    seed(repo)
    results = run_parallel(repo, [("P1", "D1", "same-key")] * 8)
    assert all(kind == "ok" for kind, _ in results)
    assert sorted(r.replayed for _, r in results) == [False] + [True] * 7
    assert repo.assignments() == {"P1": "D1"}
    assert len(events(repo, "ORDER_ASSIGNED")) == 1 and len(events(repo, "ORDER_ASSIGN_REPLAYED")) == 7


def test_concurrent_requests_cannot_exceed_courier_capacity(repo):
    repo.add_courier(make_courier("D1", capacity=10))
    for i in range(6):
        repo.add_order(make_order(f"W{i}", weight=4))
    results = run_parallel(repo, [(f"W{i}", "D1", f"k{i}") for i in range(6)])
    assert sum(kind == "ok" for kind, _ in results) == 2  # 2 x 4 = 8 <= 10; o terceiro estouraria
    assert all(isinstance(r, CapacityExceededError) for kind, r in results if kind == "err")


def test_memory_db_is_refused(tmp_path):
    with pytest.raises(ValidationError):
        OrderRepository(":memory:")


# ------------------------------------------------------------------ regressões da auditoria (M-01, M-04)
def test_db_check_constraint_enforces_status_courier_invariant(repo):
    seed(repo)
    conn = sqlite3.connect(repo._path)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE orders SET status='assigned' WHERE id='P1'")  # assigned sem entregador
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE orders SET assigned_to='D1' WHERE id='P1'")  # pending com entregador
    conn.close()


def test_transition_cannot_assign_only_process_order_can(repo):
    seed(repo)
    with pytest.raises(ValidationError, match="process_order"):
        repo.transition("P1", S.ASSIGNED)
    assert repo.get_order("P1").status is S.PENDING and repo.assignments() == {}


def test_blocked_order_can_be_assigned_once_dependencies_are_delivered(repo):
    seed(repo)
    repo.add_order(make_order("PB", status=S.BLOCKED, dependencies=("P1",)))
    with pytest.raises(OrderBlockedError):
        repo.process_order("PB", "D2", "x")  # dependência ainda pendente
    repo.process_order("P1", "D1", "a")
    repo.start_delivery("P1", 0, "s")
    repo.complete_delivery("P1", 10, "d")
    assert repo.process_order("PB", "D2", "y").status == "assigned"
    assert repo.get_order("PB").status is S.ASSIGNED and repo.get_order("PB").assigned_to == "D2"


# ------------------------------------------------------------------ revisão: ping, commit_plan e migração
def test_ping_ok_and_failure_is_reported_as_domain_error(repo, tmp_path):
    from app.domain.exceptions import DatabaseUnavailableError

    repo.ping()
    broken = OrderRepository(tmp_path / "b.db")
    broken._path = str(tmp_path)  # um diretório não pode ser aberto como banco
    with pytest.raises(DatabaseUnavailableError, match="indisponível"):
        broken.ping()


def planner(*pairs):
    """Planejador fixo, que também conta quantas vezes foi chamado."""
    calls = []

    def plan(orders, couriers):
        calls.append(len(orders))
        return {"assignments": [{"order_id": o, "courier_id": c, "eta": 7} for o, c in pairs]}

    plan.calls = calls
    return plan


def test_commit_plan_is_stored_and_replayed_without_recalculating(repo):
    seed(repo)
    repo.add_order(make_order("P2"))
    first = repo.commit_plan(planner(("P1", "D1")), 0, "plan-1")
    assert [r["outcome"] for r in first["results"]] == ["assigned"] and first["replayed"] is False
    other = planner(("P2", "D2"))
    again = OrderRepository(repo._path).commit_plan(other, 0, "plan-1")
    assert again == {**first, "replayed": True} and other.calls == []
    assert repo.assignments() == {"P1": "D1"}
    assert repo.commit_plan(other, 0, "plan-2")["plan_id"] > first["plan_id"]


def test_commit_plan_reports_rejections_without_stopping_the_rest(repo):
    seed(repo)
    repo.add_order(make_order("P2"))
    repo.transition("P1", S.CANCELLED)
    results = repo.commit_plan(planner(("P1", "D1"), ("P2", "D1")), 0, "plan-2")["results"]
    assert results[0]["outcome"] == "rejected" and results[0]["error"] == "InvalidTransitionError"
    assert results[1]["outcome"] == "assigned"
    assert repo.assignments() == {"P2": "D1"} and len(events(repo, "ORDER_ASSIGN_REJECTED")) == 1


def test_commit_plan_reusing_a_key_for_another_time_conflicts(repo):
    seed(repo)
    repo.commit_plan(planner(("P1", "D1")), 0, "k")
    with pytest.raises(IdempotencyConflictError):
        repo.commit_plan(planner(("P1", "D1")), 1, "k")
    with pytest.raises(ValidationError):
        repo.commit_plan(planner(("P1", "D1")), 0, " ")


def test_commit_plan_is_all_or_nothing_on_unexpected_failure(repo):
    seed(repo)
    repo.add_order(make_order("P2"))
    stages = []

    def boom(stage, conn):
        stages.append(stage)
        if stages.count("after_assignment") == 2:
            raise RuntimeError("falha injetada")

    repo._fault_hook = boom
    plan = planner(("P1", "D1"), ("P2", "D2"))
    with pytest.raises(RuntimeError):
        repo.commit_plan(plan, 0, "k")
    repo._fault_hook = None
    assert repo.assignments() == {}
    assert repo.commit_plan(plan, 0, "k")["replayed"] is False


def test_concurrent_commits_with_the_same_key_create_one_plan(repo):
    seed(repo)
    plan = planner(("P1", "D1"))
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda _: repo.commit_plan(plan, 0, "k"), range(8)))
    # o cálculo roda fora do lock, então chamadas simultâneas podem calcular juntas; só uma grava e atribui
    assert [r["replayed"] for r in results].count(False) == 1 and 1 <= len(plan.calls) <= 8
    assert len({r["plan_id"] for r in results}) == 1 and repo.assignments() == {"P1": "D1"}


def test_commit_plan_recalculates_when_data_changes_during_the_calculation(repo):
    """O plano é calculado fora da transação de escrita; se um entregador sai no meio, o plano velho não vale."""
    seed(repo)
    seen = []

    def plan(orders, couriers):
        seen.append(sorted(c.id for c in couriers if c.active))
        if len(seen) == 1:  # durante o 1º cálculo, D1 é afastado por outra requisição
            repo.update_courier("D1", active=False)
        free = [c for c in sorted(couriers, key=lambda c: c.id) if c.active]
        return {"assignments": [{"order_id": "P1", "courier_id": free[0].id}]}

    result = repo.commit_plan(plan, 0, "k")
    assert seen == [["D1", "D2"], ["D2"]]
    assert result["results"][0]["outcome"] == "assigned" and repo.assignments() == {"P1": "D2"}


def test_commit_plan_calculates_under_the_lock_when_data_keeps_changing(repo):
    from app.repositories.orders import _PLAN_ATTEMPTS

    seed(repo)
    calls = []

    def plan(orders, couriers):
        calls.append(1)
        if len(calls) <= _PLAN_ATTEMPTS:  # muda os dados a cada cálculo feito fora do lock
            repo.update_courier("D2", available_at=len(calls))
        return {"assignments": [{"order_id": "P1", "courier_id": "D1"}]}

    assert repo.commit_plan(plan, 0, "k")["results"][0]["outcome"] == "assigned"
    assert len(calls) == _PLAN_ATTEMPTS + 1


def test_long_idempotency_keys_are_refused(repo):
    from app.repositories.orders import MAX_IDEMPOTENCY_KEY_LENGTH

    seed(repo)
    with pytest.raises(ValidationError, match="128"):
        repo.process_order("P1", "D1", "k" * (MAX_IDEMPOTENCY_KEY_LENGTH + 1))
    with pytest.raises(ValidationError, match="128"):
        repo.commit_plan(planner(("P1", "D1")), 0, "k" * (MAX_IDEMPOTENCY_KEY_LENGTH + 1))
    assert repo.process_order("P1", "D1", "k" * MAX_IDEMPOTENCY_KEY_LENGTH).status == "assigned"


def test_idempotency_conflict_does_not_reveal_the_previous_operation(repo):
    seed(repo)
    repo.add_order(make_order("P2"))
    repo.process_order("P1", "D1", "k")
    with pytest.raises(IdempotencyConflictError) as info:
        repo.process_order("P2", "D2", "k")
    assert "P1" not in str(info.value) and "D1" not in str(info.value)


# ------------------------------------------------------------------ retenção
def _age(repo, days):
    conn = sqlite3.connect(repo._path)
    conn.execute("UPDATE idempotency_keys SET created_at=datetime('now', ?)", (f"-{days} days",))
    conn.execute("UPDATE audit_log SET at=datetime('now', ?)", (f"-{days} days",))
    conn.execute("UPDATE delivery_plans SET created_at=datetime('now', ?)", (f"-{days} days",))
    conn.commit()
    conn.close()


@pytest.mark.parametrize("retention, kept", [(30, False), (0, True), (60, True)])
def test_expired_keys_and_attempts_are_purged_but_history_is_kept(repo, retention, kept):
    seed(repo)
    repo.add_order(make_order("P2"))
    repo.process_order("P1", "D1", "old")
    repo.process_order("P1", "D1", "old")  # ORDER_ASSIGN_REPLAYED
    with pytest.raises(AlreadyAssignedError):
        repo.process_order("P1", "D2", "x")  # ORDER_ASSIGN_REJECTED
    _age(repo, 40)
    history = repo.order_history("P1")
    OrderRepository(repo._path, retention).process_order("P2", "D2", "new")
    keys = {r[0] for r in raw(repo, "SELECT key FROM idempotency_keys")}
    assert keys == ({"old", "new"} if kept else {"new"})
    assert bool(events(repo, "ORDER_ASSIGN_REPLAYED")) is kept and bool(events(repo, "ORDER_ASSIGN_REJECTED")) is kept
    assert repo.order_history("P1") == history and len(history) == 2


@pytest.mark.parametrize("retention, kept", [(30, False), (0, True), (60, True)])
def test_expired_plans_are_purged_but_assignments_are_kept(repo, retention, kept):
    seed(repo)
    repo.add_order(make_order("P2"))
    first = repo.commit_plan(planner(("P1", "D1")), 0, "plan-old")
    _age(repo, 40)
    history = repo.order_history("P1")
    second = OrderRepository(repo._path, retention).commit_plan(planner(("P2", "D2")), 0, "plan-new")
    keys = {r[0] for r in raw(repo, "SELECT idempotency_key FROM delivery_plans")}
    assert keys == ({"plan-old", "plan-new"} if kept else {"plan-new"})
    assert second["plan_id"] > first["plan_id"]  # AUTOINCREMENT: um id apagado não volta
    assert repo.order_history("P1") == history and history


def test_database_without_key_dates_is_migrated(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE idempotency_keys (key TEXT PRIMARY KEY, order_id TEXT NOT NULL, courier_id TEXT NOT NULL, "
        "response TEXT NOT NULL)"
    )
    conn.execute("INSERT INTO idempotency_keys VALUES ('k','P1','D1','{}')")
    conn.commit()
    conn.close()
    repo = OrderRepository(path)
    assert raw(repo, "SELECT created_at IS NOT NULL FROM idempotency_keys") == [(1,)]


def _legacy_db(path, extra_orders=()):
    """Cria um banco no esquema ANTIGO (sem o CHECK de status x assigned_to)."""
    from app.repositories import orders as mod

    check = (
        "    CHECK ((status IN ('assigned','in_transit') AND assigned_to IS NOT NULL)\n"
        "        OR (status IN ('pending','blocked','cancelled') AND assigned_to IS NULL)\n"
        "        OR status = 'delivered')\n"
    )
    legacy = mod._SCHEMA.replace("    assigned_to TEXT,\n" + check, "    assigned_to TEXT\n", 1)
    assert legacy != mod._SCHEMA and "assigned_to IS NOT NULL" not in legacy
    conn = sqlite3.connect(path)
    conn.executescript(legacy)
    conn.execute("INSERT INTO couriers VALUES ('D1','A',10,0,1)")
    rows = [("P1", "pending", None), ("P2", "assigned", "D1"), ("P3", "delivered", "D1")] + list(extra_orders)
    for oid, status, courier in rows:
        conn.execute("INSERT INTO orders VALUES (?,?,3,0,100,1,'B','[]',?,?)", (oid, "t", status, courier))
    conn.execute("INSERT INTO assignments VALUES ('P2','D1','k')")
    conn.commit()
    conn.close()


def test_legacy_database_is_migrated_keeping_data_and_gaining_the_check(tmp_path):
    path = tmp_path / "old.db"
    _legacy_db(path)
    repo = OrderRepository(path)  # migra ao abrir
    assert [o.id for o in repo.list_orders()] == ["P1", "P2", "P3"]
    assert repo.assignments() == {"P2": "D1"} and repo.get_order("P2").assigned_to == "D1"
    conn = sqlite3.connect(path)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE orders SET status='assigned' WHERE id='P1'")  # o CHECK agora existe
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='orders_new'").fetchone()[0] == 0
    conn.close()
    assert repo.process_order("P1", "D1", "novo").status == "assigned"  # o banco migrado funciona
    OrderRepository(path)  # reabrir é um no-op


def test_legacy_database_with_inconsistent_rows_is_not_touched(tmp_path):
    from app.domain.exceptions import SchemaMigrationError

    path = tmp_path / "bad.db"
    _legacy_db(path, extra_orders=[("BAD1", "assigned", None), ("BAD2", "pending", "D1")])
    with pytest.raises(SchemaMigrationError, match=r"BAD1.*BAD2|BAD2.*BAD1"):
        OrderRepository(path)
    conn = sqlite3.connect(path)
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='orders'").fetchone()[0]
    assert "assigned_to IS NOT NULL" not in sql  # esquema antigo intacto
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 5  # nenhum dado perdido
    conn.close()


def test_capacity_counts_orders_registered_already_assigned(repo):
    repo.add_courier(make_courier("D1", capacity=10))
    repo.add_order(make_order("P1", weight=8, status=S.ASSIGNED, assigned_to="D1"))
    repo.add_order(make_order("P2", weight=8))
    with pytest.raises(CapacityExceededError):
        repo.process_order("P2", "D1", "k")


def test_decimal_weights_can_fill_the_exact_capacity(repo):
    repo.add_courier(make_courier("DX", capacity=3.3))
    for oid, weight in (("W1", 1.1), ("W2", 2.2), ("W3", 0.001)):
        repo.add_order(make_order(oid, weight=weight))
    repo.process_order("W1", "DX", "w1")
    repo.process_order("W2", "DX", "w2")
    with pytest.raises(CapacityExceededError):
        repo.process_order("W3", "DX", "w3")


def test_huge_integer_weights_do_not_overflow_the_load_sum(repo):
    repo.add_courier(make_courier("DX", capacity=1e300))
    for i in range(3):
        repo.add_order(make_order(f"W{i}", weight=9 * 10**18))
        repo.process_order(f"W{i}", "DX", f"w{i}")


def test_plan_keys_do_not_collide_with_ids_that_contain_the_separator(repo):
    repo.add_courier(make_courier("DX"))
    for plan_key, oid in (("k", "x:b"), ("k:x", "b")):
        repo.add_order(make_order(oid))
        item = {"order_id": oid, "courier_id": "DX"}
        result = repo.commit_plan(lambda _orders, _couriers, item=item: {"assignments": [item]}, 0, plan_key)
        assert result["results"] == [{**item, "outcome": "assigned"}]


def test_hot_queries_use_indexes(repo):
    for sql in (
        "SELECT TOTAL(weight) FROM orders WHERE assigned_to='D1' AND status IN ('assigned','in_transit')",
        "SELECT * FROM audit_log WHERE order_id='P1' ORDER BY id",
    ):
        assert "USING INDEX" in str(raw(repo, f"EXPLAIN QUERY PLAN {sql}"))


def test_several_workers_can_create_the_database_at_once(tmp_path):
    for i in range(15):
        barrier = threading.Barrier(8)

        def start(_worker, path=tmp_path / f"w{i}.db", barrier=barrier):
            barrier.wait()
            return OrderRepository(path).list_orders()

        with ThreadPoolExecutor(8) as pool:
            assert list(pool.map(start, range(8))) == [[]] * 8


def test_removing_the_last_pending_dependency_unblocks_the_order(tmp_path):
    repo = OrderRepository(tmp_path / "r.db")
    for order in (make_order("A"), make_order("B"), make_order("C", dependencies=("A", "B"))):
        repo.add_order(order)
    repo.transition("C", S.BLOCKED)
    assert repo.remove_dependency("C", "A").status is S.BLOCKED
    assert repo.remove_dependency("C", "B").status is S.PENDING
    saved = repo.get_order("C")
    assert saved.status is S.PENDING and saved.dependencies == ()
    assert repo.order_history("C")[-1]["to"] == "pending"
