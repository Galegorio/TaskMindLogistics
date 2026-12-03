"""Ciclo de entrega: pending -> assigned -> in_transit -> delivered, na operação real."""

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.domain.exceptions import (
    CapacityExceededError,
    ConcurrentModificationError,
    CourierUnavailableError,
    IdempotencyConflictError,
    InvalidTransitionError,
    OrderBlockedError,
    UnknownCourierError,
    UnknownOrderError,
    ValidationError,
)
from app.domain.models import ALLOWED_TRANSITIONS, OrderStatus
from app.repositories.orders import OrderRepository
from app.services.assignment import assign_orders
from tests.factories import classic_graph, make_courier, make_order

S = OrderStatus


@pytest.fixture
def repo(tmp_path):
    r = OrderRepository(tmp_path / "t.db")
    r.add_courier(make_courier("D1", capacity=10))
    r.add_order(make_order("P1", weight=6, destination="C"))
    return r


def test_full_cycle_records_history_courier_and_position(repo):
    repo.process_order("P1", "D1", "a")
    assert repo.get_order("P1").status is S.ASSIGNED  # confirmar o plano não inicia a entrega
    assert repo.start_delivery("P1", 0, "s").status == "in_transit"
    done = repo.complete_delivery("P1", 12, "d")
    assert (done.status, done.courier_id, done.replayed) == ("delivered", "D1", False)

    history = repo.order_history("P1")
    assert [(h["from"], h["to"], h["courier_id"]) for h in history] == [
        (None, "pending", None),
        ("pending", "assigned", "D1"),
        ("assigned", "in_transit", "D1"),
        ("in_transit", "delivered", "D1"),
    ]
    assert all(h["recorded_at"].endswith("Z") and "T" in h["recorded_at"] for h in history)
    assert repo.get_order("P1").assigned_to == "D1"
    courier = repo.get_courier("D1")
    assert (courier.location, courier.available_at) == ("C", 12)


def test_state_and_idempotency_survive_reopening_the_database(repo, tmp_path):
    repo.process_order("P1", "D1", "a")
    repo.start_delivery("P1", 0, "s")
    reopened = OrderRepository(tmp_path / "t.db")
    assert reopened.get_order("P1").status is S.IN_TRANSIT
    assert reopened.start_delivery("P1", 0, "s").replayed is True
    reopened.complete_delivery("P1", 5, "d")
    assert len(OrderRepository(tmp_path / "t.db").order_history("P1")) == 4


@pytest.mark.parametrize("current", list(S))
def test_start_and_deliver_only_from_the_allowed_status(repo, current):
    courier = None if current in (S.PENDING, S.BLOCKED, S.CANCELLED) else "D1"
    for target, run in (
        (S.IN_TRANSIT, lambda oid: repo.start_delivery(oid, 0, f"s-{oid}")),
        (S.DELIVERED, lambda oid: repo.complete_delivery(oid, 1, f"d-{oid}")),
    ):
        oid = f"X-{target.value}"
        repo.add_courier(make_courier(f"C-{oid}"))
        repo.add_order(make_order(oid, status=current, assigned_to=courier and f"C-{oid}"))
        if target in ALLOWED_TRANSITIONS[current]:
            assert run(oid).status == target.value
        else:
            with pytest.raises(InvalidTransitionError):
                run(oid)
            assert repo.get_order(oid).status is current


def test_generic_transition_cannot_skip_the_delivery_rules(repo):
    repo.process_order("P1", "D1", "a")
    with pytest.raises(ValidationError, match="start_delivery"):
        repo.transition("P1", S.IN_TRANSIT)
    repo.start_delivery("P1", 0, "s")
    with pytest.raises(ValidationError, match="complete_delivery"):
        repo.transition("P1", S.DELIVERED)


def test_start_rules(repo):
    repo.add_courier(make_courier("OFF", active=False))
    repo.add_order(make_order("INATIVO", status=S.ASSIGNED, assigned_to="OFF"))
    repo.add_order(make_order("FANTASMA", status=S.ASSIGNED, assigned_to="NOPE"))
    repo.add_order(make_order("BLOQUEADO", status=S.ASSIGNED, assigned_to="D1", dependencies=("P1",)))
    for oid, error in (
        ("INATIVO", CourierUnavailableError),
        ("FANTASMA", UnknownCourierError),
        ("BLOQUEADO", OrderBlockedError),
        ("NOPE", UnknownOrderError),
    ):
        with pytest.raises(error):
            repo.start_delivery(oid, 0, "k")  # a mesma chave serve: falhas não a consomem
    assert [e["event"] for e in repo.audit_events("INATIVO")] == ["ORDER_CREATED", "ORDER_START_REJECTED"]


def test_idempotency_replays_and_detects_reuse(repo):
    repo.process_order("P1", "D1", "a")
    with pytest.raises(IdempotencyConflictError):
        repo.start_delivery("P1", 0, "a")  # chave da atribuição
    repo.start_delivery("P1", 0, "s")
    with pytest.raises(IdempotencyConflictError):
        repo.process_order("P1", "D1", "s")  # e o contrário
    repo.complete_delivery("P1", 5, "d")
    assert repo.complete_delivery("P1", 5, "d").replayed is True
    with pytest.raises(IdempotencyConflictError):
        repo.complete_delivery("P1", 6, "d")
    with pytest.raises(InvalidTransitionError):
        repo.complete_delivery("P1", 5, "outra")
    assert repo.get_courier("D1").available_at == 5 and len(repo.order_history("P1")) == 4
    for call in (lambda: repo.start_delivery("P1", 0, " "), lambda: repo.complete_delivery("P1", float("nan"), "z")):
        with pytest.raises(ValidationError):
            call()


@pytest.mark.parametrize("same_key", [True, False])
def test_concurrent_starts_and_deliveries_apply_once(repo, same_key):
    repo.process_order("P1", "D1", "a")

    def race(call):
        barrier = threading.Barrier(8)

        def run(i):
            barrier.wait()
            try:
                return call("k" if same_key else f"k{i}").replayed
            except InvalidTransitionError:
                return "rejected"

        with ThreadPoolExecutor(8) as pool:
            return list(pool.map(run, range(8)))

    others = True if same_key else "rejected"
    for outcomes in (
        race(lambda k: repo.start_delivery("P1", 0, f"s{k}")),
        race(lambda k: repo.complete_delivery("P1", 5, f"d{k}")),
    ):
        assert outcomes.count(False) == 1 and outcomes.count(others) == 7
    assert len(repo.order_history("P1")) == 4


def test_courier_on_the_road_gets_no_new_orders_until_delivery(repo):
    repo.add_order(make_order("P2", weight=1))
    repo.add_order(make_order("P3", weight=1))

    def planned():
        plan = assign_orders(repo.list_orders(), repo.list_couriers(), classic_graph(), 5)
        return [a.order_id for a in plan.assignments]

    repo.process_order("P1", "D1", "a")
    assert planned() == ["P2", "P3"]  # ainda não saiu: pode receber mais
    repo.process_order("P2", "D1", "b")
    repo.start_delivery("P1", 0, "s")
    assert planned() == []
    with pytest.raises(CourierUnavailableError, match="em trânsito"):
        repo.process_order("P3", "D1", "c")  # saiu depois de o plano ser calculado
    with pytest.raises(CourierUnavailableError, match="P1"):
        repo.start_delivery("P2", 1, "s2")  # L01: uma entrega por vez
    repo.complete_delivery("P1", 5, "d")
    repo.start_delivery("P2", 5, "s2")
    assert planned() == []
    repo.complete_delivery("P2", 5, "d2")
    assert planned() == ["P3"]


def test_capacity_is_held_until_delivery(repo):
    repo.add_order(make_order("P2", weight=6))
    repo.process_order("P1", "D1", "a")
    with pytest.raises(CapacityExceededError):
        repo.process_order("P2", "D1", "b")
    repo.start_delivery("P1", 0, "s")
    repo.complete_delivery("P1", 5, "d")
    assert repo.process_order("P2", "D1", "b").status == "assigned"


def test_delivery_releases_only_orders_with_nothing_else_pending(repo):
    repo.add_order(make_order("P2", dependencies=("P1",)))
    repo.add_order(make_order("P3", dependencies=("P1",), status=S.BLOCKED))
    repo.add_order(make_order("P4", dependencies=("P1", "P2"), status=S.BLOCKED))
    repo.process_order("P1", "D1", "a")
    repo.start_delivery("P1", 0, "s")
    assert repo.complete_delivery("P1", 5, "d").released == ("P2", "P3")
    assert repo.complete_delivery("P1", 5, "d").released == ("P2", "P3")  # a repetição devolve o mesmo
    assert repo.get_order("P3").status is S.PENDING and repo.get_order("P4").status is S.BLOCKED


def test_replanning_uses_the_position_after_delivery(repo):
    repo.add_order(make_order("P2", dependencies=("P1",), destination="D"))
    repo.process_order("P1", "D1", "a")
    repo.start_delivery("P1", 0, "s")
    repo.complete_delivery("P1", 12, "d")
    plan = assign_orders(repo.list_orders(), repo.list_couriers(), classic_graph(), 12)
    assert [(a.order_id, a.travel_time) for a in plan.assignments] == [("P2", 3)]  # C->D, não a partir de A


@pytest.mark.parametrize("stage", ["before_update", "after_update"])
def test_failure_mid_delivery_rolls_everything_back(repo, stage):
    repo.process_order("P1", "D1", "a")
    repo.start_delivery("P1", 0, "s")

    def boom(s, conn):
        if s == stage:
            raise sqlite3.OperationalError("falha injetada")

    repo._fault_hook = boom
    with pytest.raises(sqlite3.OperationalError):
        repo.complete_delivery("P1", 5, "d")
    repo._fault_hook = None
    assert repo.get_order("P1").status is S.IN_TRANSIT and repo.get_courier("D1").location == "A"
    assert repo.complete_delivery("P1", 5, "d").replayed is False


def test_status_changed_between_check_and_write_is_detected(repo):
    repo.process_order("P1", "D1", "a")

    def racer(stage, conn):
        if stage == "before_update":
            conn.execute("UPDATE orders SET status='in_transit' WHERE id='P1'")

    repo._fault_hook = racer
    with pytest.raises(ConcurrentModificationError):
        repo.start_delivery("P1", 0, "s")
    repo._fault_hook = None
    assert repo.get_order("P1").status is S.ASSIGNED


# ----------------------------------------------------------------------------------- horários (L04)
def test_events_must_follow_chronological_order(repo):
    repo.process_order("P1", "D1", "a", current_time=10)
    with pytest.raises(ValidationError, match="anterior à atribuição"):
        repo.start_delivery("P1", 9, "s")
    repo.start_delivery("P1", 20, "s")
    with pytest.raises(ValidationError, match="anterior à saída"):
        repo.complete_delivery("P1", 19, "d")
    repo.complete_delivery("P1", 30, "d")
    repo.add_order(make_order("P2"))
    repo.process_order("P2", "D1", "b")
    with pytest.raises(CourierUnavailableError, match="30"):
        repo.start_delivery("P2", 29, "s2")  # antes de concluir a entrega anterior
    times = {"assigned_at": 10, "estimated_arrival_at": None, "dispatched_at": 20, "delivered_at": 30}
    assert repo.delivery_times("P1") == times


def test_releasing_an_order_clears_its_times(repo):
    repo.process_order("P1", "D1", "a", current_time=10)
    repo.transition("P1", S.PENDING)
    assert set(repo.delivery_times("P1").values()) == {None}
