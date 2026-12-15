"""Organizações (banco por organização, papéis da TaskMind API) e limite de requisições."""

from __future__ import annotations

import uuid

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
jwt = pytest.importorskip("jwt")

from fastapi.testclient import TestClient  # noqa: E402

import app.api as api_module  # noqa: E402
import app.ratelimit as ratelimit_module  # noqa: E402
from app.api import create_app  # noqa: E402
from app.auth import TokenVerifier  # noqa: E402
from app.config import Settings  # noqa: E402
from app.domain.exceptions import (  # noqa: E402
    ConfigurationError,
    MembershipUnavailableError,
    UnauthorizedError,
    UnknownOrganizationError,
)
from app.integrations.taskmind.exceptions import (  # noqa: E402
    TaskMindApiResponseError,
    TaskMindApiUnavailableError,
)
from app.ratelimit import RateLimiter  # noqa: E402
from app.tenancy import Memberships  # noqa: E402
from tests.test_api_auth import AUDIENCE, ISSUER, ORDER, _Jwks, settings, token  # noqa: E402

ACME = str(uuid.UUID(int=1))
GLOBEX = str(uuid.UUID(int=2))
COURIER = {"id": "D1", "location": "A", "capacity": 10}


class _FakeApi:
    """No lugar da TaskMind API: papel de cada usuário (``sub`` do token repassado) em cada organização."""

    roles: dict[tuple[str, str], str | None] = {}
    failure: Exception | None = None
    calls = 0

    def __init__(self, *_args, **_kwargs):
        pass

    def organization_role(self, organization, bearer):
        type(self).calls += 1
        if type(self).failure is not None:
            raise type(self).failure
        sub = jwt.decode(bearer, options={"verify_signature": False})["sub"]
        if (sub, organization) not in type(self).roles:
            raise TaskMindApiResponseError("não encontrada", 404, "")
        return type(self).roles[(sub, organization)]


@pytest.fixture
def api(tmp_path, monkeypatch):
    _FakeApi.roles = {
        ("alice", ACME): "OWNER",
        ("bob", GLOBEX): "OWNER",
        ("vera", ACME): "VIEWER",
        ("mario", ACME): "MEMBER",
        ("carla", ACME): "COURIER",
        ("gil", ACME): "MANAGER",
        ("root", ACME): None,  # administrador da plataforma, sem ser membro
    }
    _FakeApi.failure = None
    _FakeApi.calls = 0
    monkeypatch.setattr(api_module, "TaskMindClient", _FakeApi)
    monkeypatch.setattr(api_module, "TokenVerifier", lambda i, _u, a: TokenVerifier(i, "", a, jwks_client=_Jwks()))
    s = settings(tmp_path, auth_issuer=ISSUER, auth_jwks_url=ISSUER + "/certs", rate_limit_capacity=0)
    return TestClient(create_app(s))


def org(organization):
    return f"/organizations/{organization}"


def as_(sub):
    return token(sub=sub, roles=())  # nas rotas por organização, o papel de realm não conta


# ---------- isolamento ----------


def test_each_organization_sees_only_its_own_data(api, tmp_path):
    assert api.post(org(ACME) + "/orders", json=ORDER, headers=as_("alice")).status_code == 201
    assert [o["id"] for o in api.get(org(ACME) + "/orders", headers=as_("alice")).json()] == ["P1"]
    assert api.get(org(GLOBEX) + "/orders", headers=as_("bob")).json() == []
    assert api.post(org(GLOBEX) + "/orders", json=ORDER, headers=as_("bob")).status_code == 201  # mesmo id, outra
    assert api.get("/orders", headers=token()).json() == []  # banco padrão, das rotas sem organização
    assert sorted(p.name for p in (tmp_path / "tenants").iterdir() if p.suffix == ".db") == [
        f"{ACME}.db",
        f"{GLOBEX}.db",
    ]
    events = api.get(org(ACME) + "/audit", headers=as_("alice")).json()
    assert [(e["event"], e["actor"]) for e in events] == [("ORDER_CREATED", "alice")]


@pytest.mark.parametrize(
    "path, sub",
    [
        (org(ACME) + "/orders", "bob"),  # não é membro
        (org(str(uuid.UUID(int=99))) + "/orders", "alice"),  # não existe
        ("/organizations/nao-e-uuid/orders", "alice"),
        ("/organizations/..%2F..%2Fetc/orders", "alice"),
    ],
)
def test_strangers_and_bad_ids_get_404(api, path, sub):
    r = api.get(path, headers=as_(sub))
    assert r.status_code == 404


def test_organization_routes_require_a_token_and_only_exist_with_auth(api, tmp_path):
    assert api.get(org(ACME) + "/orders").status_code == 401
    (tmp_path / "sem-auth").mkdir()
    plain = TestClient(create_app(settings(tmp_path / "sem-auth", rate_limit_capacity=0)))
    assert plain.get(org(ACME) + "/orders").status_code == 404


# ---------- papéis ----------


def test_roles_decide_what_each_member_can_do(api):
    base = org(ACME)

    def post(path, sub, **kw):
        return api.post(base + path, headers={**as_(sub), **kw.pop("headers", {})}, **kw).status_code

    assert api.get(base + "/orders", headers=as_("vera")).status_code == 200
    assert post("/orders", "vera", json=ORDER) == 403  # VIEWER só lê
    assert post("/orders", "mario", json=ORDER) == 201  # MEMBER cadastra pedidos
    assert post("/couriers", "mario", json=COURIER) == 403  # ...mas não gere entregadores
    assert post("/couriers", "gil", json=COURIER) == 201  # MANAGER gere
    key = {"Idempotency-Key": "p"}
    assert post("/plan/commit", "carla", json={"current_time": 0}, headers=key) == 403  # COURIER não distribui
    assert post("/plan/commit", "root", json={"current_time": 0}, headers=key) == 200  # administrador da plataforma
    assert post("/orders/P1/start", "mario", json={"current_time": 1}, headers={"Idempotency-Key": "s"}) == 403
    assert post("/orders/P1/start", "carla", json={"current_time": 1}, headers={"Idempotency-Key": "s"}) == 403
    assert api.put(base + "/couriers/D1/user", json={"subject": "carla"}, headers=as_("gil")).status_code == 200
    assert post("/orders/P1/start", "carla", json={"current_time": 1}, headers={"Idempotency-Key": "s"}) == 200
    assert post("/orders/P1/deliver", "carla", json={"current_time": 5}, headers={"Idempotency-Key": "d"}) == 200
    assert post("/simulate", "vera", json={"events": [], "start_time": 0}) == 200  # simular não grava
    body = api.post(base + "/orders", json=ORDER, headers=as_("vera")).json()
    assert body["error"] == "ForbiddenError" and "VIEWER" in body["message"]


def test_routes_without_organization_keep_the_realm_role_rule(api):
    assert api.post("/orders", json=ORDER, headers=as_("alice")).status_code == 403
    assert api.post("/orders", json=ORDER, headers=token(sub="alice")).status_code == 201


def test_membership_failures_are_typed(api):
    _FakeApi.failure = TaskMindApiUnavailableError("fora do ar")
    r = api.get(org(ACME) + "/orders", headers=as_("alice"))
    assert r.status_code == 503 and r.json()["error"] == "MembershipUnavailableError"
    _FakeApi.failure = TaskMindApiResponseError("token", 401, "")
    r = api.get(org(ACME) + "/orders", headers=as_("alice"))
    assert r.status_code == 401 and "taskmind-api" in r.json()["message"]
    _FakeApi.failure = TaskMindApiResponseError("erro", 500, "")
    assert api.get(org(ACME) + "/orders", headers=as_("alice")).status_code == 503


def test_memberships_are_cached_for_a_short_time():
    class Client:
        calls = 0

        def organization_role(self, _org, _token):
            Client.calls += 1
            return "MEMBER"

    now = [0.0]
    m = Memberships(Client(), ttl=30, clock=lambda: now[0])
    organization = uuid.UUID(ACME)
    assert m.role("ana", "t", organization) == m.role("ana", "t", organization) == "MEMBER"
    assert Client.calls == 1
    m.role("bia", "t", organization)  # outro usuário, outra consulta
    assert Client.calls == 2
    now[0] = 31
    m.role("ana", "t", organization)
    assert Client.calls == 3


def test_unknown_role_from_the_api_is_refused():
    class Client:
        def organization_role(self, _org, _token):
            return "SUPERUSER"

    from app.domain.exceptions import ForbiddenError

    with pytest.raises(ForbiddenError):
        Memberships(Client()).role("ana", "t", uuid.UUID(ACME))


def test_membership_errors_map_to_domain_errors():
    class Client:
        def __init__(self, exc):
            self.exc = exc

        def organization_role(self, _org, _token):
            raise self.exc

    organization = uuid.UUID(ACME)
    cases = [
        (TaskMindApiResponseError("x", 404, ""), UnknownOrganizationError),
        (TaskMindApiResponseError("x", 403, ""), UnknownOrganizationError),
        (TaskMindApiResponseError("x", 401, ""), UnauthorizedError),
        (TaskMindApiResponseError("x", None, ""), MembershipUnavailableError),
        (TaskMindApiUnavailableError("x"), MembershipUnavailableError),
    ]
    for exc, expected in cases:
        with pytest.raises(expected):
            Memberships(Client(exc)).role("ana", "t", organization)


# ---------- limite de requisições ----------


def test_rate_limit_per_user_with_retry_after(tmp_path, monkeypatch):
    monkeypatch.setattr(api_module, "TokenVerifier", lambda i, _u, a: TokenVerifier(i, "", a, jwks_client=_Jwks()))
    s = settings(
        tmp_path, auth_issuer=ISSUER, auth_jwks_url=ISSUER + "/certs", rate_limit_capacity=2, rate_limit_refill=0.1
    )
    c = TestClient(create_app(s))
    assert [c.get("/orders", headers=token(sub="ana")).status_code for _ in range(3)] == [200, 200, 429]
    r = c.get("/orders", headers=token(sub="ana"))
    assert r.status_code == 429 and r.headers["Retry-After"] == "10"
    assert c.get("/orders", headers=token(sub="bia")).status_code == 200  # cada usuário tem o seu balde
    assert all(c.get("/health").status_code == 200 for _ in range(5))  # sondas fora do limite
    # tokens inválidos gastam o balde do endereço; quem tem token válido continua no próprio balde
    assert [c.get("/orders", headers={"Authorization": "Bearer x"}).status_code for _ in range(3)] == [401, 401, 429]
    assert c.get("/orders", headers=token(sub="caio")).status_code == 200


def test_rate_limit_without_auth_is_per_address(tmp_path):
    c = TestClient(create_app(settings(tmp_path, rate_limit_capacity=1, rate_limit_refill=1)))
    assert [c.get("/orders").status_code for _ in range(2)] == [200, 429]


def test_limiter_refills_and_forgets_idle_clients(monkeypatch):
    now = [0.0]
    limiter = RateLimiter(2, 1.0, clock=lambda: now[0])
    assert [limiter.take("a") for _ in range(3)] == [0.0, 0.0, 1.0]
    now[0] = 1.0
    assert limiter.take("a") == 0.0
    monkeypatch.setattr(ratelimit_module, "MAX_TRACKED_CLIENTS", 3)
    for k in ("b", "c"):
        limiter.take(k)
    now[0] = 100.0  # todos cheios de novo
    limiter.take("d")
    assert limiter.tracked_clients() == 1
    for bad in ((0, 1.0), (1, 0.0)):
        with pytest.raises(ValueError):
            RateLimiter(*bad)


def test_rate_limit_settings_are_validated():
    s = Settings.from_env({"TASKMIND_RATE_LIMIT_CAPACITY": "0"})
    assert s.rate_limit_capacity == 0
    assert Settings.from_env({}).rate_limit_capacity == 120
    for bad in (
        {"TASKMIND_RATE_LIMIT_CAPACITY": "-1"},
        {"TASKMIND_RATE_LIMIT_CAPACITY": "muitas"},
        {"TASKMIND_RATE_LIMIT_REFILL": "0"},
        {"TASKMIND_RATE_LIMIT_REFILL": "nan"},
        {"TASKMIND_RATE_LIMIT_REFILL": "inf"},
        {"TASKMIND_RATE_LIMIT_REFILL": "x"},
    ):
        with pytest.raises(ConfigurationError):
            Settings.from_env(bad)
    base = Settings.from_env({})
    from dataclasses import replace

    for kw in ({"rate_limit_capacity": True}, {"rate_limit_capacity": 1.5}, {"rate_limit_refill": 0}):
        with pytest.raises(ConfigurationError):
            replace(base, **kw)


# ---------- chaves do provedor ----------


def test_unknown_key_id_refreshes_the_provider_keys_at_most_once_a_minute():
    jwks = _Jwks()
    now = [0.0]
    verifier = TokenVerifier(ISSUER, "", AUDIENCE, jwks_client=jwks, clock=lambda: now[0])
    forged = token(headers={"kid": "outra"})["Authorization"].split()[1]
    for _ in range(5):
        with pytest.raises(UnauthorizedError):
            verifier.verify(forged)
    assert jwks.refreshes == 1
    now[0] = 61
    with pytest.raises(UnauthorizedError):
        verifier.verify(forged)
    assert jwks.refreshes == 2
    assert verifier.verify(token(headers={"kid": "k1"})["Authorization"].split()[1])["sub"] == "ana"


# ---------- entregador ligado a usuário ----------


def test_courier_role_acts_only_on_orders_of_its_own_courier(api):
    base = org(ACME)
    _FakeApi.roles[("davi", ACME)] = "COURIER"
    api.post(base + "/orders", json=ORDER, headers=as_("gil"))
    for courier in ("D1", "D2"):
        api.post(base + "/couriers", json={**COURIER, "id": courier}, headers=as_("gil"))
    api.put(base + "/couriers/D1/user", json={"subject": "carla"}, headers=as_("gil"))
    api.put(base + "/couriers/D2/user", json={"subject": "davi"}, headers=as_("gil"))
    key = {"Idempotency-Key": "a"}
    api.post(base + "/orders/P1/assign", json={"courier_id": "D1", "current_time": 0}, headers={**as_("gil"), **key})

    def start(sub, k):
        return api.post(base + "/orders/P1/start", json={"current_time": 1}, headers={**as_(sub), "Idempotency-Key": k})

    r = start("davi", "s1")
    assert r.status_code == 403 and "entregador ligado" in r.json()["message"]
    assert start("davi", "s1").status_code == 403  # nem repetindo a chave
    assert start("carla", "s2").status_code == 200
    assert start("davi", "s2").status_code == 403  # a resposta guardada também não sai para outro
    assert start("gil", "s2").json()["replayed"] is True  # MANAGER não precisa estar ligado
    deliver = {**as_("davi"), "Idempotency-Key": "d"}
    assert api.post(base + "/orders/P1/deliver", json={"current_time": 5}, headers=deliver).status_code == 403


def test_courier_user_link_endpoints(api):
    base = org(ACME)
    api.post(base + "/couriers", json=COURIER, headers=as_("gil"))
    api.post(base + "/couriers", json={**COURIER, "id": "D2"}, headers=as_("gil"))
    assert api.get(base + "/couriers/D1/user", headers=as_("vera")).json() == {"courier_id": "D1", "subject": None}
    assert api.put(base + "/couriers/D1/user", json={"subject": "carla"}, headers=as_("mario")).status_code == 403
    assert api.put(base + "/couriers/D1/user", json={"subject": "carla"}, headers=as_("gil")).status_code == 200
    assert api.get(base + "/couriers/D1/user", headers=as_("vera")).json()["subject"] == "carla"
    r = api.put(base + "/couriers/D2/user", json={"subject": "carla"}, headers=as_("gil"))
    assert r.status_code == 409  # um usuário, um entregador
    for bad in ({}, {"subject": ""}, {"subject": "x" * 256}, {"subject": 1}, {"subject": "a", "extra": 1}):
        assert api.put(base + "/couriers/D1/user", json=bad, headers=as_("gil")).status_code == 422
    assert api.put(base + "/couriers/NOPE/user", json={"subject": "z"}, headers=as_("gil")).status_code == 404
    assert api.get(base + "/couriers/NOPE/user", headers=as_("gil")).status_code == 404
    assert api.delete(base + "/couriers/D1/user", headers=as_("gil")).json() == {"courier_id": "D1", "subject": None}
    assert api.delete(base + "/couriers/D1/user", headers=as_("gil")).status_code == 404
    events = [e["event"] for e in api.get(base + "/audit", headers=as_("gil")).json()]
    assert events.count("COURIER_USER_LINKED") == 1 and events.count("COURIER_USER_UNLINKED") == 1
