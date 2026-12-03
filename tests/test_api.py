"""Testes da API REST. Pulados automaticamente se FastAPI/httpx não estiverem instalados."""

import json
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
