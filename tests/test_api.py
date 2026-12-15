"""Testes da API REST. Pulados automaticamente se FastAPI/httpx não estiverem instalados."""

import json
import sqlite3
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from app.api import create_app  # noqa: E402
from app.config import Settings  # noqa: E402

DATA = Path(__file__).resolve().parent.parent / "data"
ORDER = {"id": "P1", "title": "t", "priority": 3, "created_at": 0, "deadline": 500, "weight": 2, "destination": "B"}


def client(tmp_path, window=30):
    s = Settings(
        db_path=tmp_path / "api.db", data_dir=DATA, log_level="WARNING", log_json=False, urgent_window_minutes=window
    )
    c = TestClient(create_app(s))
    assert c.post("/orders", json=ORDER).status_code == 201
    assert c.post("/couriers", json={"id": "D1", "location": "A", "capacity": 10}).status_code == 201
    assert c.post("/couriers", json={"id": "D2", "location": "A", "capacity": 10}).status_code == 201
    return c


def test_health_and_validation_errors(tmp_path):
    c = client(tmp_path)
    assert c.get("/health").json() == {"status": "ok"}
    r = c.post("/orders", json={**ORDER, "id": "P2", "priority": 9})
    assert r.status_code == 422 and "priority" in r.json()["message"]
    assert c.post("/orders", json=ORDER).status_code == 409


def test_assign_is_idempotent_and_conflicts_are_409(tmp_path):
    c = client(tmp_path)
    h = {"Idempotency-Key": "k1"}
    first = c.post("/orders/P1/assign", json={"courier_id": "D1"}, headers=h).json()
    again = c.post("/orders/P1/assign", json={"courier_id": "D1"}, headers=h).json()
    assert first["replayed"] is False and again["replayed"] is True
    assert c.post("/orders/P1/assign", json={"courier_id": "D2"}, headers={"Idempotency-Key": "k2"}).status_code == 409
    assert c.post("/orders/P1/assign", json={"courier_id": "D2"}, headers=h).status_code == 409  # conflito de chave
    assert c.post("/orders/P1/assign", json={"courier_id": "D1"}).status_code == 422  # sem chave
    # reutilizar a chave k1 (já ligada a P1/D1) em outro pedido é conflito de idempotência, não "não encontrado"
    assert c.post("/orders/NOPE/assign", json={"courier_id": "D1"}, headers=h).status_code == 409
    assert (
        c.post("/orders/NOPE/assign", json={"courier_id": "D1"}, headers={"Idempotency-Key": "k3"}).status_code == 404
    )


def test_route_and_rank(tmp_path):
    c = client(tmp_path)
    r = c.get("/route", params={"origin": "A", "destination": "C"}).json()
    assert r["path"] == ["A", "B", "C"] and r["total_time"] == 12
    assert c.get("/route", params={"origin": "A", "destination": "H"}).json()["found"] is False
    assert c.get("/route", params={"origin": "A", "destination": "ZZ"}).status_code == 404
    assert [x["order"]["id"] for x in c.get("/rank", params={"current_time": 0}).json()] == ["P1"]


# ------------------------------------------------------------------ revisão: contratos HTTP
def test_health_is_liveness_and_ready_checks_the_database(tmp_path):
    c = client(tmp_path)
    assert c.get("/health").json() == {"status": "ok"}
    assert c.get("/ready").json() == {"status": "ready"}
    c.app.state.repo._path = str(tmp_path)  # um diretório não abre como banco
    assert c.get("/health").status_code == 200  # liveness não toca no banco
    r = c.get("/ready")
    assert r.status_code == 503 and r.json()["error"] == "DatabaseUnavailableError"


def test_courier_response_is_the_validated_object_not_the_raw_body(tmp_path):
    c = client(tmp_path)
    r = c.post("/couriers", json={"id": "D9", "location": "A", "capacity": 10})
    assert r.status_code == 201
    assert r.json() == {"id": "D9", "location": "A", "capacity": 10, "available_at": 0, "active": True}
    r = c.post("/couriers", json={"id": "D8", "location": "A", "capacity": 10, "extra": 1})
    assert r.status_code == 422 and "extra" in r.json()["message"]


def test_plan_is_a_dry_run_and_does_not_persist(tmp_path):
    c = client(tmp_path)
    r = c.post("/plan", params={"current_time": 0})
    assert r.status_code == 200 and r.json()["dry_run"] is True and len(r.json()["assignments"]) == 1
    assert c.get("/orders").json()[0]["status"] == "pending"
    assert [e for e in c.get("/audit").json() if e["event"] == "ORDER_ASSIGNED"] == []
    assert c.post("/plan", params={"current_time": "nan"}).status_code == 422


def test_plan_preview_refuses_the_negative_time_that_commit_refuses(tmp_path):
    c = client(tmp_path)
    preview = c.post("/plan", params={"current_time": -5})
    commit = c.post("/plan/commit", json={"current_time": -5}, headers={"Idempotency-Key": "k"})
    assert preview.status_code == commit.status_code == 422
    assert "current_time" in preview.json()["message"]


def test_plan_commit_persists_and_is_idempotent(tmp_path):
    c = client(tmp_path)
    h = {"Idempotency-Key": "plan-1"}
    first = c.post("/plan/commit", json={"current_time": 0}, headers=h).json()
    assert first["dry_run"] is False and [x["outcome"] for x in first["results"]] == ["assigned"]
    assert c.get("/orders").json()[0]["status"] == "assigned"
    again = c.post("/plan/commit", json={"current_time": 0}, headers=h).json()
    assert again == {**first, "replayed": True}  # o resultado original, sem recalcular
    assert c.post("/plan/commit", json={"current_time": 1}, headers=h).status_code == 409
    assert len([e for e in c.get("/audit").json() if e["event"] == "ORDER_ASSIGNED"]) == 1
    assert c.post("/plan/commit", json={"current_time": 0}).status_code == 422  # sem Idempotency-Key
    assert c.post("/plan/commit", json={}, headers=h).status_code == 422  # sem current_time


def test_urgent_window_setting_reaches_the_rank_endpoint(tmp_path):
    def first_in_rank(window):
        c = client(tmp_path / f"w{window}", window)
        c.post(
            "/orders",
            json={
                "id": "A",
                "title": "x",
                "priority": 1,
                "created_at": 0,
                "deadline": 50,
                "weight": 1,
                "destination": "B",
            },
        )
        c.post(
            "/orders",
            json={
                "id": "B",
                "title": "x",
                "priority": 5,
                "created_at": 0,
                "deadline": 200,
                "weight": 1,
                "destination": "B",
            },
        )
        return c.get("/rank", params={"current_time": 0}).json()[0]["order"]["id"]

    (tmp_path / "w30").mkdir()
    (tmp_path / "w60").mkdir()
    assert first_in_rank(30) == "B" and first_in_rank(60) == "A"


def test_simulate_validates_the_body(tmp_path):
    c = client(tmp_path)
    assert c.post("/simulate", json={"events": []}).status_code == 200
    assert "fingerprint" in c.post("/simulate", json={"events": [], "start_time": 0}).json()
    for bad in ({"events": "x"}, {"evento": []}, {"events": [{"id": "E1"}]}, {"start_time": "0"}):
        assert c.post("/simulate", json=bad).status_code == 422


def test_simulate_refuses_more_events_than_the_limit(tmp_path):
    from app.services.simulation import MAX_SIMULATION_EVENTS

    c = client(tmp_path)
    event = {"type": "COURIER_AVAILABLE", "time": 0, "courier_id": "D1"}
    at_limit = [{**event, "id": f"E{i}"} for i in range(MAX_SIMULATION_EVENTS)]
    assert c.post("/simulate", json={"events": at_limit}).status_code == 200
    r = c.post("/simulate", json={"events": [*at_limit, {**event, "id": "extra"}]})
    assert r.status_code == 422 and str(MAX_SIMULATION_EVENTS) in r.json()["message"]


# ----------------------------------------------------------------------------------- regressões
@pytest.mark.parametrize(
    "field, raw",
    [
        ("weight", "1" + "0" * 400),  # não cabe em float
        ("deadline", "1" + "0" * 20),  # não cabe no inteiro de 64 bits do SQLite
        ("id", r'"P\ud800"'),  # substituto solto: não existe em UTF-8
        ("title", r'"\ud800"'),
    ],
)
def test_unstorable_values_are_422_not_500(tmp_path, field, raw):
    c = client(tmp_path)
    body = json.dumps({**ORDER, "id": "P2", field: "@@"}).replace('"@@"', raw)
    r = c.post("/orders", content=body.encode(), headers={"Content-Type": "application/json"})
    assert r.status_code == 422 and r.json()["error"] == "ValidationError"


def test_unknown_dependency_is_rejected_and_does_not_break_simulation(tmp_path):
    c = client(tmp_path)
    r = c.post("/orders", json={**ORDER, "id": "P2", "dependencies": ["NOPE"]})
    assert r.status_code == 422 and r.json()["error"] == "UnknownDependencyError"
    assert c.post("/orders", json={**ORDER, "id": "P2", "dependencies": ["P1"]}).status_code == 201
    assert c.post("/simulate", json={"events": []}).status_code == 200


def test_delivery_lifecycle_over_http(tmp_path):
    c = client(tmp_path)

    def key(k):
        return {"Idempotency-Key": k}

    plan = c.post("/plan/commit", json={"current_time": 0}, headers=key("p")).json()
    courier = plan["results"][0]["courier_id"]
    assert c.get("/orders").json()[0]["status"] == "assigned"
    assert c.post("/orders/P1/deliver", json={"current_time": 5}, headers=key("d")).status_code == 409  # não saiu
    assert c.post("/orders/P1/start", json={"current_time": 1}).status_code == 422  # sem chave
    assert c.post("/orders/P1/start", json={"current_time": 1}, headers=key("s")).json() == {
        "order_id": "P1",
        "courier_id": courier,
        "status": "in_transit",
        "replayed": False,
    }
    assert c.post("/orders/P1/cancel").status_code == 409
    assert c.post("/orders/P1/deliver", json={"current_time": 5}).status_code == 422
    assert c.post("/orders/P1/deliver", json={}, headers=key("d")).status_code == 422
    done = c.post("/orders/P1/deliver", json={"current_time": 5}, headers=key("d")).json()
    assert (done["status"], done["released"]) == ("delivered", [])
    assert [h["to"] for h in c.get("/orders/P1/history").json()] == ["pending", "assigned", "in_transit", "delivered"]
    assert c.get("/orders/NOPE/history").status_code == 404
    times = {"assigned_at": 0, "estimated_arrival_at": 5, "dispatched_at": 1, "delivered_at": 5}
    assert c.get("/orders/P1/times").json() == times


def test_simulating_a_committed_plan_does_not_touch_real_data(tmp_path):
    c = client(tmp_path)
    c.post("/plan/commit", json={"current_time": 0}, headers={"Idempotency-Key": "p"})
    repo = c.app.state.repo

    def snapshot():
        return repo.list_orders(), repo.list_couriers(), repo.assignments(), repo.audit_events()

    before = snapshot()
    events = [
        {"id": "E1", "time": 1, "type": "ORDER_DEPARTED", "order_id": "P1"},
        {"id": "E2", "time": 6, "type": "ORDER_DELIVERED", "order_id": "P1"},
    ]
    result = c.post("/simulate", json={"events": events}).json()
    assert result["orders"]["P1"]["status"] == "delivered"
    assert snapshot() == before


@pytest.mark.parametrize("raw", [b"[NaN]", b'"\\ud800"', b"[1e999]"])
def test_malformed_bodies_are_422_not_500(tmp_path, raw):
    r = client(tmp_path).post("/orders", content=raw, headers={"Content-Type": "application/json"})
    assert r.status_code == 422 and set(r.json()["detail"][0]) == {"type", "loc", "msg"}


@pytest.mark.parametrize("status", ["assigned", "in_transit", "delivered", "cancelled", "blocked"])
def test_new_orders_must_be_pending(tmp_path, status):
    c = client(tmp_path)
    courier = "D1" if status in ("assigned", "in_transit") else None
    r = c.post("/orders", json={**ORDER, "id": "P2", "status": status, "assigned_to": courier})
    assert r.status_code == 422 and "pending" in r.json()["message"]
    assert c.post("/orders", json={**ORDER, "id": "P2", "status": "pending"}).status_code == 201


def test_ids_with_slash_work_in_every_order_route(tmp_path):
    c = client(tmp_path)
    url = "/orders/2026%2F001"
    assert c.post("/orders", json={**ORDER, "id": "2026/001"}).status_code == 201
    assert c.post(f"{url}/assign", json={"courier_id": "D1"}, headers={"Idempotency-Key": "a"}).status_code == 200
    assert c.post(f"{url}/start", json={"current_time": 1}, headers={"Idempotency-Key": "s"}).status_code == 200
    assert c.post(f"{url}/deliver", json={"current_time": 6}, headers={"Idempotency-Key": "d"}).status_code == 200
    assert c.get(f"{url}/times").json()["delivered_at"] == 6
    assert len(c.get(f"{url}/history").json()) == 4
    assert c.post(f"{url}/cancel").status_code == 409  # encontrado, mas já entregue


def test_courier_stuck_by_a_wrong_delivery_time_can_be_corrected(tmp_path):
    c = client(tmp_path)
    c.post("/orders/P1/assign", json={"courier_id": "D1"}, headers={"Idempotency-Key": "a"})
    c.post("/orders/P1/start", json={"current_time": 1}, headers={"Idempotency-Key": "s"})
    c.post("/orders/P1/deliver", json={"current_time": 10**9}, headers={"Idempotency-Key": "d"})
    c.post("/orders", json={**ORDER, "id": "P2"})

    def planned():
        return [a["courier_id"] for a in c.post("/plan", params={"current_time": 20}).json()["assignments"]]

    assert planned() == ["D2"]
    r = c.post("/couriers/D1/availability", json={"available_at": 20})
    assert r.status_code == 200 and (r.json()["available_at"], r.json()["location"]) == (20, "B")
    assert planned() == ["D1"]  # já está no destino
    event = c.get("/audit").json()[-1]
    assert (event["event"], event["details"]) == ("COURIER_UPDATED", {"available_at": {"from": 10**9, "to": 20}})
    assert c.post("/couriers/D1/availability", json={}).status_code == 422
    assert c.post("/couriers/NOPE/availability", json={"available_at": 1}).status_code == 404


def test_order_planned_with_a_wrong_time_can_go_back_to_the_queue(tmp_path):
    c = client(tmp_path)
    c.post("/plan/commit", json={"current_time": 10**9}, headers={"Idempotency-Key": "p1"})
    assert c.post("/orders/P1/start", json={"current_time": 20}, headers={"Idempotency-Key": "s"}).status_code == 422
    assert c.post("/orders/P1/release").json()["status"] == "pending"
    assert c.post("/orders/P1/release").status_code == 409  # já está na fila
    c.post("/plan/commit", json={"current_time": 10}, headers={"Idempotency-Key": "p2"})
    assert c.post("/orders/P1/start", json={"current_time": 20}, headers={"Idempotency-Key": "s"}).status_code == 200
    assert c.post("/orders/P1/release").status_code == 409  # já saiu


def test_cancelled_dependency_can_be_removed(tmp_path):
    c = client(tmp_path)
    c.post("/orders", json={**ORDER, "id": "2/b", "dependencies": ["P1"]})
    c.post("/orders/P1/cancel")
    assert c.post("/plan", params={"current_time": 0}).json()["blocked"] == {"2/b": ["P1"]}
    assert c.delete("/orders/2%2Fb/dependencies/NOPE").status_code == 422
    assert c.delete("/orders/NOPE/dependencies/P1").status_code == 404
    assert c.delete("/orders/2%2Fb/dependencies/P1").json()["dependencies"] == []
    plan = c.post("/plan/commit", json={"current_time": 0}, headers={"Idempotency-Key": "p"}).json()
    assert [r["outcome"] for r in plan["results"]] == ["assigned"]
    assert c.delete("/orders/2%2Fb/dependencies/P1").status_code == 409  # já atribuído


def test_locations_outside_the_map_are_rejected(tmp_path):
    c = client(tmp_path)
    bad_order = c.post("/orders", json={**ORDER, "id": "P2", "destination": "Bb"})
    bad_courier = c.post("/couriers", json={"id": "D3", "location": "Aa", "capacity": 1})
    for r in (bad_order, bad_courier):
        assert r.status_code == 422 and "mapa" in r.json()["message"]


def test_rank_compares_with_the_other_api_only_after_answering(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr("app.api.experimental_rank", lambda *args: calls.append(args))
    settings = Settings.from_env(
        {"TASKMIND_DB_PATH": str(tmp_path / "r.db"), "TASKMIND_DATA_DIR": str(DATA), "TASKMIND_API_ENABLED": "1"}
    )
    c = TestClient(create_app(settings))
    c.post("/orders", json=ORDER)
    assert [x["order"]["id"] for x in c.get("/rank", params={"current_time": 0}).json()] == ["P1"]
    assert len(calls) == 1


def test_orders_and_couriers_can_be_consulted(tmp_path):
    c = client(tmp_path)
    c.post("/orders", json={**ORDER, "id": "2026/001"})
    assert c.get("/orders/2026%2F001").json()["id"] == "2026/001"
    assert c.get("/orders/NOPE").status_code == 404
    assert [d["id"] for d in c.get("/couriers").json()] == ["D1", "D2"]
    assert c.post("/couriers", json={"id": "D1", "location": "A", "capacity": 1}).status_code == 409


def test_deactivating_a_courier_releases_only_what_has_not_left(tmp_path):
    c = client(tmp_path)
    for oid in ("P2", "P3"):
        c.post("/orders", json={**ORDER, "id": oid})
    for oid in ("P1", "P2"):
        c.post(f"/orders/{oid}/assign", json={"courier_id": "D1"}, headers={"Idempotency-Key": oid})
    c.post("/orders/P1/start", json={"current_time": 0}, headers={"Idempotency-Key": "s"})
    r = c.post("/couriers/D1/availability", json={"active": False}).json()
    assert (r["active"], r["released"]) == (False, ["P2"])
    assert [o["status"] for o in c.get("/orders").json()] == ["in_transit", "pending", "pending"]
    assert c.post("/orders/P1/deliver", json={"current_time": 5}, headers={"Idempotency-Key": "d"}).status_code == 200
    h = {"Idempotency-Key": "x"}
    assert c.post("/orders/P3/assign", json={"courier_id": "D1"}, headers=h).status_code == 409
    assert c.post("/couriers/D1/availability", json={"active": True}).json()["released"] == []
    assert c.post("/orders/P3/assign", json={"courier_id": "D1"}, headers=h).status_code == 200


@pytest.mark.parametrize("body", [{}, {"active": None}, {"active": 0}, {"available_at": -1}, {"location": "B"}])
def test_invalid_courier_changes_are_422(tmp_path, body):
    assert client(tmp_path).post("/couriers/D1/availability", json=body).status_code == 422


def test_busy_database_is_503(tmp_path, monkeypatch):
    c = client(tmp_path)
    connect = sqlite3.connect
    monkeypatch.setattr("sqlite3.connect", lambda path, **kw: connect(path, **{**kw, "timeout": 0.01}))
    other = connect(tmp_path / "api.db", isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    h = {"Idempotency-Key": "k"}
    assert c.post("/orders/P1/assign", json={"courier_id": "D1"}, headers=h).status_code == 503
    other.execute("ROLLBACK")
    other.close()
    assert c.post("/orders/P1/assign", json={"courier_id": "D1"}, headers=h).status_code == 200  # a mesma chave serve


def test_listings_can_be_filtered_and_paged(tmp_path):
    c = client(tmp_path)
    for i in range(2, 6):
        assert c.post("/orders", json={**ORDER, "id": f"P{i}"}).status_code == 201
    c.post("/orders/P1/assign", json={"courier_id": "D1"}, headers={"Idempotency-Key": "k"})

    def ids(query):
        return [o["id"] for o in c.get(f"/orders{query}").json()]

    assert ids("") == ["P1", "P2", "P3", "P4", "P5"]
    assert ids("?limit=2&offset=1") == ["P2", "P3"]
    assert ids("?status=assigned") == ["P1"]
    assert ids("?status=pending&offset=2") == ["P4", "P5"]
    events = c.get("/audit").json()
    assert len(events) > 1 and c.get("/audit?limit=1&offset=1").json() == events[1:2]
    for bad in ("limit=0", "limit=1001", "offset=-1", f"offset={10**30}", "status=x"):
        assert c.get(f"/orders?{bad}").status_code == 422


@pytest.mark.parametrize("content", [None, "{", '{"edges": [{"from": "A", "to": "B", "time": -1}]}'])
def test_missing_or_invalid_map_is_503_without_the_server_path(tmp_path, content):
    s = Settings(tmp_path / "api.db", tmp_path, "CRITICAL", False, 30)
    c = TestClient(create_app(s))
    if content is not None:
        (tmp_path / "map.json").write_text(content, encoding="utf-8")
    for r in (c.get("/ready"), c.post("/plan?current_time=1"), c.post("/orders", json=ORDER)):
        assert r.status_code == 503
        assert r.json() == {"error": "MapUnavailableError", "message": "mapa indisponível no servidor"}
    assert c.get("/health").status_code == 200


@pytest.mark.parametrize("path", ["/orders/P1/assign", "/orders/P1/start", "/orders/P1/deliver", "/plan/commit"])
def test_unknown_body_fields_are_rejected(tmp_path, path):
    c = client(tmp_path)
    r = c.post(path, json={"curent_time": 5}, headers={"Idempotency-Key": "k"})
    assert r.status_code == 422 and "você quis dizer 'current_time'?" in r.json()["message"]


def test_assign_key_reused_with_another_time_is_a_conflict(tmp_path):
    c = client(tmp_path)

    def assign(time):
        body = {"courier_id": "D1", "current_time": time}
        return c.post("/orders/P1/assign", json=body, headers={"Idempotency-Key": "k"})

    assert assign(10).json()["replayed"] is False
    assert assign(10).json()["replayed"] is True
    assert assign(99).status_code == 409
    # chave gravada antes de o horário fazer parte da resposta salva: continua valendo
    with sqlite3.connect(tmp_path / "api.db") as conn:
        conn.execute("UPDATE idempotency_keys SET response=json_remove(response, '$.current_time')")
    conn.close()
    assert assign(99).json()["replayed"] is True


@pytest.mark.parametrize("order_id", ["q/history", "q/times", "q/dependencies/x"])
def test_ids_that_clash_with_a_route_are_rejected(tmp_path, order_id):
    c = client(tmp_path)
    assert c.post("/orders", json={**ORDER, "id": order_id}).status_code == 422
    assert c.post("/orders", json={**ORDER, "id": "history"}).status_code == 201
    assert c.get("/orders/history").json()["id"] == "history"


@pytest.mark.parametrize("order_id", [".", "..", "a/../b"])
def test_ids_that_http_clients_rewrite_are_rejected(tmp_path, order_id):
    assert client(tmp_path).post("/orders", json={**ORDER, "id": order_id}).status_code == 422


def test_plan_with_a_huge_integer_time_is_saved(tmp_path):
    r = client(tmp_path).post("/plan/commit", json={"current_time": 10**20}, headers={"Idempotency-Key": "k"})
    assert r.status_code == 200 and r.json()["results"][0]["outcome"] == "assigned"


# ----------------------------------------------------------------------------------- limites e exposição
def test_bodies_above_the_limit_are_refused_with_or_without_content_length(tmp_path):
    from app.api import MAX_BODY_BYTES

    c = client(tmp_path)
    big = b'{"id": "' + b"x" * MAX_BODY_BYTES + b'"}'
    r = c.post("/orders", content=big, headers={"Content-Type": "application/json"})
    assert r.status_code == 413 and r.json()["error"] == "PayloadTooLarge"

    def chunks():  # sem Content-Length: o corpo chega em partes e é contado
        for _ in range(3):
            yield b" " * (MAX_BODY_BYTES // 2)

    r = c.post("/simulate", content=chunks(), headers={"Content-Type": "application/json"})
    assert r.status_code == 413
    assert c.post("/simulate", json={"events": []}).status_code == 200


def test_interactive_docs_are_off_by_default_and_can_be_enabled(tmp_path):
    c = client(tmp_path)
    assert c.get("/docs").status_code == 404 and c.get("/openapi.json").status_code == 404
    s = Settings(
        db_path=tmp_path / "docs.db",
        data_dir=DATA,
        log_level="WARNING",
        log_json=False,
        urgent_window_minutes=30,
        docs_enabled=True,
    )
    docs = TestClient(create_app(s))
    assert docs.get("/docs").status_code == 200 and docs.get("/openapi.json").status_code == 200


def test_only_one_simulation_runs_at_a_time(tmp_path):
    c = client(tmp_path)
    slots = c.app.state.simulation_slots
    assert slots.acquire(blocking=False)  # outra simulação em andamento
    try:
        r = c.post("/simulate", json={"events": []})
        assert r.status_code == 429 and r.headers["Retry-After"] == "1"
    finally:
        slots.release()
    assert c.post("/simulate", json={"events": []}).status_code == 200


@pytest.mark.parametrize(
    "field, value",
    [("id", "P" * 101), ("title", "t" * 201), ("destination", "B" * 101)],
)
def test_order_text_fields_have_length_limits(tmp_path, field, value):
    r = client(tmp_path).post("/orders", json={**ORDER, "id": "P9", field: value})
    assert r.status_code == 422 and value not in r.json()["message"]  # o valor não volta na mensagem


def test_order_dependencies_are_limited_in_count_and_length(tmp_path):
    from app.domain.models import MAX_DEPENDENCIES

    c = client(tmp_path)
    many = [f"D{i}" for i in range(MAX_DEPENDENCIES + 1)]
    assert c.post("/orders", json={**ORDER, "id": "P9", "dependencies": many}).status_code == 422
    assert c.post("/orders", json={**ORDER, "id": "P9", "dependencies": ["x" * 101]}).status_code == 422
    assert c.post("/orders", json={**ORDER, "id": "P9", "dependencies": ["P1"]}).status_code == 201


def test_courier_text_fields_have_length_limits(tmp_path):
    c = client(tmp_path)
    assert c.post("/couriers", json={"id": "D" * 101, "location": "A", "capacity": 1}).status_code == 422
    assert c.post("/couriers", json={"id": "D9", "location": "A" * 101, "capacity": 1}).status_code == 422
