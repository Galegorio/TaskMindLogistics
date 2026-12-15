"""Segurança da API REST (JWT do provedor OIDC), autor na auditoria e relógio do servidor."""

from __future__ import annotations

import sqlite3
import time
from dataclasses import replace
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
jwt = pytest.importorskip("jwt")

from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app.api as api_module  # noqa: E402
from app.api import create_app  # noqa: E402
from app.auth import TokenVerifier, authorize, bearer_token, realm_roles  # noqa: E402
from app.config import Settings  # noqa: E402
from app.domain.exceptions import ConfigurationError, ForbiddenError, UnauthorizedError  # noqa: E402

DATA = Path(__file__).resolve().parent.parent / "data"
ISSUER = "http://keycloak.test/realms/taskmind"
AUDIENCE = "taskmind-logistics"
ORDER = {"id": "P1", "title": "t", "priority": 3, "created_at": 0, "deadline": 500, "weight": 2, "destination": "B"}

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class _Jwks:
    """No lugar do PyJWKClient: o conjunto de chaves do provedor (só a de teste, ``kid`` "k1")."""

    def __init__(self):
        self.refreshes = 0

    def get_signing_keys(self, refresh=False):
        self.refreshes += refresh
        jwk = {**jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key(), as_dict=True), "alg": "RS256", "kid": "k1"}
        return [jwt.PyJWK.from_dict(jwk)]


def token(sub="ana", roles=("logistics-operator",), key=KEY, alg="RS256", headers=None, **claims):
    now = int(time.time())
    body = {"iss": ISSUER, "aud": AUDIENCE, "sub": sub, "iat": now, "exp": now + 300}
    body["realm_access"] = {"roles": list(roles)}
    body.update(claims)
    return {"Authorization": "Bearer " + jwt.encode(body, key, algorithm=alg, headers=headers)}


def settings(tmp_path, **kw):
    base = Settings(
        db_path=tmp_path / "api.db", data_dir=DATA, log_level="WARNING", log_json=False, urgent_window_minutes=30
    )
    return replace(base, **kw)


@pytest.fixture
def secured(tmp_path, monkeypatch):
    monkeypatch.setattr(api_module, "TokenVerifier", lambda i, _u, a: TokenVerifier(i, "", a, jwks_client=_Jwks()))
    return TestClient(create_app(settings(tmp_path, auth_issuer=ISSUER, auth_jwks_url=ISSUER + "/certs")))


# ---------- API protegida ----------


def test_probes_answer_without_token_and_everything_else_requires_one(secured):
    assert secured.get("/health").status_code == 200
    assert secured.get("/ready").status_code == 200
    r = secured.get("/orders")
    assert r.status_code == 401 and r.headers["WWW-Authenticate"] == "Bearer"
    assert secured.get("/orders", headers={"Authorization": "Basic YTpi"}).status_code == 401
    assert secured.get("/orders", headers=token()).status_code == 200


@pytest.mark.parametrize(
    "headers",
    [
        token(key=OTHER_KEY),  # assinatura de outra chave
        token(iss="http://outro/realms/x"),
        token(aud="outra-api"),
        token(exp=int(time.time()) - 3600),
        token(sub=""),
        token(sub="x" * 256),
        {"Authorization": "Bearer " + jwt.encode({"sub": "a"}, "segredo", algorithm="HS256")},
        {"Authorization": "Bearer nao.e.jwt"},
    ],
)
def test_invalid_tokens_are_401(secured, headers):
    r = secured.get("/orders", headers=headers)
    assert r.status_code == 401
    assert r.json()["error"] == "UnauthorizedError" and "token" in r.json()["message"]


def test_writing_requires_the_operator_role(secured):
    r = secured.post("/orders", json=ORDER, headers=token(roles=()))
    assert r.status_code == 403
    assert secured.get("/orders", headers=token(roles=())).json() == []  # ler basta o token
    assert secured.post("/orders", json=ORDER, headers=token()).status_code == 201


def test_audit_log_records_who_made_each_change(secured):
    secured.post("/orders", json=ORDER, headers=token(sub="ana"))
    secured.post("/orders/P1/cancel", headers=token(sub="bruno"))
    events = secured.get("/audit", headers=token()).json()
    assert [(e["event"], e["actor"]) for e in events] == [("ORDER_CREATED", "ana"), ("ORDER_STATUS_CHANGED", "bruno")]


def test_without_auth_the_actor_is_empty(tmp_path):
    c = TestClient(create_app(settings(tmp_path)))
    c.post("/orders", json=ORDER)
    assert [e["actor"] for e in c.get("/audit").json()] == [None]


def test_old_databases_gain_the_actor_column(tmp_path):
    db = tmp_path / "api.db"
    TestClient(create_app(settings(tmp_path))).post("/orders", json=ORDER)
    with sqlite3.connect(db) as conn:
        conn.execute("ALTER TABLE audit_log DROP COLUMN actor")
    c = TestClient(create_app(settings(tmp_path)))
    assert c.get("/audit").json()[0]["actor"] is None


# ---------- unidades de autenticação ----------


def test_bearer_and_roles_helpers():
    assert bearer_token("bearer  abc ") == "abc"
    for bad in (None, "", "Bearer", "Bearer   ", "Token abc"):
        with pytest.raises(UnauthorizedError):
            bearer_token(bad)
    assert realm_roles({"realm_access": {"roles": ["a", 1]}}) == ["a"]
    assert realm_roles({"realm_access": "x"}) == [] and realm_roles({}) == []


def test_authorize_skips_probes_and_checks_the_role():
    def verify(_t):
        return {"sub": "ana", "realm_access": {"roles": []}}

    assert authorize(verify, "GET", "/health", None, "w") is None
    assert authorize(verify, "GET", "/orders", "Bearer t", "w") == "ana"
    with pytest.raises(ForbiddenError):
        authorize(verify, "DELETE", "/orders/P1", "Bearer t", "w")


def test_unreachable_provider_is_401_not_500():
    class Down:
        def get_signing_key_from_jwt(self, _t):
            raise jwt.PyJWKClientConnectionError("sem rede")

    with pytest.raises(UnauthorizedError):
        TokenVerifier(ISSUER, "", AUDIENCE, jwks_client=Down()).verify("x.y.z")


def test_auth_settings_are_validated():
    env = {"TASKMIND_AUTH_ISSUER": ISSUER, "TASKMIND_AUTH_JWKS_URL": ISSUER + "/certs"}
    s = Settings.from_env(env)
    assert s.auth_enabled and (s.auth_audience, s.auth_write_role) == (AUDIENCE, "logistics-operator")
    for bad in (
        {"TASKMIND_AUTH_ISSUER": ISSUER},  # falta o JWKS
        {**env, "TASKMIND_AUTH_ISSUER": "ftp://x"},
        {**env, "TASKMIND_AUTH_AUDIENCE": " "},
        {"TASKMIND_API_TOKEN_URL": "http://kc/token"},  # falta client id e segredo
    ):
        with pytest.raises(ConfigurationError):
            Settings.from_env(bad)
    s = Settings.from_env(
        {"TASKMIND_API_TOKEN_URL": "http://kc/token", "TASKMIND_API_CLIENT_ID": "c", "TASKMIND_API_CLIENT_SECRET": "s3"}
    )
    assert s.taskmind_api_auth_enabled and "s3" not in repr(s)


# ---------- relógio do servidor ----------


def test_server_clock_sets_the_time_of_real_operations(tmp_path):
    epoch = Settings.from_env({}).taskmind_api_epoch
    from datetime import datetime

    start = datetime.fromisoformat(epoch.replace("Z", "+00:00")).timestamp()
    now = [start + 10 * 60]  # minuto 10
    c = TestClient(create_app(settings(tmp_path, server_clock=True), clock=lambda: now[0]))
    c.post("/orders", json=ORDER)
    c.post("/couriers", json={"id": "D1", "location": "A", "capacity": 10})
    refused = c.post("/plan/commit", json={"current_time": 0}, headers={"Idempotency-Key": "p"})
    assert refused.status_code == 422 and "relógio é do servidor" in refused.json()["message"]
    assert c.post("/plan/commit", json={}, headers={"Idempotency-Key": "p"}).status_code == 200
    now[0] += 5 * 60
    assert c.post("/orders/P1/start", json={}, headers={"Idempotency-Key": "s"}).status_code == 200
    now[0] += 7 * 60
    assert c.post("/orders/P1/deliver", json={}, headers={"Idempotency-Key": "d"}).status_code == 200
    times = c.get("/orders/P1/times").json()
    assert (times["assigned_at"], times["dispatched_at"], times["delivered_at"]) == (10, 15, 22)
