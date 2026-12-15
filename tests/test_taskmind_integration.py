"""Integração com a TaskMindAPI: mapeamento, cliente (servidor fake local), comparação e fallback."""

from __future__ import annotations

import http.client
import json
import re
import threading
import urllib.parse
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from app.config import Settings
from app.domain.exceptions import ConfigurationError
from app.domain.models import OrderStatus
from app.integrations.taskmind import (
    TaskMindApiRequestError,
    TaskMindApiResponseError,
    TaskMindApiUnavailableError,
    TaskMindClient,
    compare,
    experimental_rank,
)
from app.integrations.taskmind.client import ClientCredentials
from app.integrations.taskmind.mapper import build_rank_request, ranked_orders, to_instant
from app.integrations.taskmind.models import MAX_ID_LENGTH, MAX_RANK_TASKS, RankRequest, RankTask
from app.services.prioritization import rank_orders
from tests.factories import make_order

EPOCH = "2026-01-01T00:00:00Z"


def _answer(ranked, now=EPOCH, strategy="CONTEXTUAL"):
    """Resposta da API no contrato completo (o pedido padrão dos testes usa CONTEXTUAL e now = minuto 0)."""
    return {"strategy": strategy, "now": now, "ranked": list(ranked)}


# ---------- servidor fake ----------


class _Fake:
    """Estado do servidor fake: respostas programadas e requisições recebidas."""

    def __init__(self) -> None:
        self.responses: list[tuple[int, object]] = []
        self.requests: list[tuple[str, str, object]] = []
        self.headers: list[dict[str, str]] = []

    def next(self) -> tuple[int, object]:
        return self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]


@pytest.fixture
def fake():
    state = _Fake()

    class Handler(BaseHTTPRequestHandler):
        def _reply(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw_body = self.rfile.read(length) if length else b""
            if self.headers.get("Content-Type") == "application/x-www-form-urlencoded":
                body = dict(urllib.parse.parse_qsl(raw_body.decode()))
            else:
                body = json.loads(raw_body) if raw_body else None
            state.requests.append((self.command, self.path, body))
            state.headers.append(dict(self.headers))
            status, payload = state.next()
            raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            if 300 <= status < 400:  # redirecionamento de verdade: o cliente teria para onde ir
                self.send_header("Location", "/outro-destino")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_GET = do_POST = _reply

        def log_message(self, *args):  # silencia o log do servidor
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state.url = f"http://127.0.0.1:{server.server_port}"
    yield state
    server.shutdown()
    server.server_close()


def _client(fake, **kw):
    return TaskMindClient(fake.url, timeout=2, sleep=lambda _s: None, **kw)


def _settings(fake=None, **kw):
    base = dict(
        taskmind_api_enabled=True, taskmind_api_url=fake.url if fake else "http://127.0.0.1:9", taskmind_api_timeout=2
    )
    base.update(kw)
    return replace(Settings.from_env({}), **base)


# ---------- mapeamento ----------


def test_minutes_become_instants_from_the_epoch():
    assert to_instant(EPOCH, 0) == "2026-01-01T00:00:00Z"
    assert to_instant(EPOCH, 90) == "2026-01-01T01:30:00Z"
    assert to_instant(EPOCH, 0.5) == "2026-01-01T00:00:30Z"
    assert to_instant("2026-01-01T00:00:00-03:00", 0) == "2026-01-01T03:00:00Z"


def test_request_has_only_candidates_and_flags_blocked_orders():
    orders = [
        make_order("A", priority=5, deadline=60),
        make_order("B", priority=2, dependencies=("A",)),
        make_order("C", status=OrderStatus.CANCELLED),
        make_order("D", status=OrderStatus.ASSIGNED, assigned_to="D1"),
    ]
    req = build_rank_request(orders, 10, 30, EPOCH)
    assert [t.id for t in req.tasks] == ["A", "B"]
    assert [t.blocked for t in req.tasks] == [False, True]
    body = req.to_json()
    assert body["strategy"] == "CONTEXTUAL" and body["urgentWindowMinutes"] == 30
    assert body["now"] == "2026-01-01T00:10:00Z"
    assert body["tasks"][0] == {
        "id": "A",
        "priority": 5,
        "createdAt": "2026-01-01T00:00:00Z",
        "status": "PENDING",
        "blocked": False,
        "dueAt": "2026-01-01T01:00:00Z",
    }


def test_ranked_orders_ignores_unknown_ids_and_keeps_api_order():
    orders = [make_order("A"), make_order("B")]
    assert [o.id for o in ranked_orders(["B", "X", "A"], orders)] == ["B", "A"]


# ---------- cliente ----------


def test_health(fake):
    fake.responses = [(200, {"status": "ok"})]
    assert _client(fake).health() is True
    fake.responses = [(200, {"status": "down"})]
    assert _client(fake).health() is False


def test_health_is_false_when_server_is_down():
    assert TaskMindClient("http://127.0.0.1:9", timeout=0.5, retries=0).health() is False


def test_rank_sends_contract_and_parses_response(fake):
    fake.responses = [(200, _answer(["B", "A"]))]
    req = build_rank_request([make_order("A"), make_order("B")], 0, 30, EPOCH)
    resp = _client(fake).rank(req)
    assert resp.ranked == ("B", "A")
    method, path, body = fake.requests[0]
    assert (method, path) == ("POST", "/api/prioritization/rank") and body == req.to_json()


def test_retries_on_5xx_then_succeeds(fake):
    fake.responses = [(503, {}), (503, {}), (200, _answer(["A"]))]
    req = build_rank_request([make_order("A")], 0, 30, EPOCH)
    assert _client(fake, retries=2).rank(req).ranked == ("A",)
    assert len(fake.requests) == 3


def test_gives_up_after_retries(fake):
    fake.responses = [(500, {})]
    req = build_rank_request([make_order("A")], 0, 30, EPOCH)
    with pytest.raises(TaskMindApiUnavailableError):
        _client(fake, retries=2).rank(req)
    assert len(fake.requests) == 3


def test_4xx_is_not_retried_and_keeps_status_and_body(fake):
    fake.responses = [(422, {"error": "ValidationError"})]
    req = build_rank_request([make_order("A")], 0, 30, EPOCH)
    with pytest.raises(TaskMindApiResponseError) as exc:
        _client(fake, retries=3).rank(req)
    assert exc.value.status == 422 and "ValidationError" in exc.value.body
    assert len(fake.requests) == 1


@pytest.mark.parametrize("payload", [b"isto nao e json", [1, 2], {"ranked": "A"}, {"ranked": [1]}, {}])
def test_response_outside_contract_is_rejected(fake, payload):
    fake.responses = [(200, payload)]
    req = build_rank_request([make_order("A")], 0, 30, EPOCH)
    with pytest.raises(TaskMindApiResponseError):
        _client(fake, retries=0).rank(req)


def test_error_body_is_read_only_up_to_the_limit(fake, monkeypatch):
    monkeypatch.setattr("app.integrations.taskmind.client.MAX_ERROR_BODY_BYTES", 10)
    fake.responses = [(400, {"message": "x" * 1000})]
    req = build_rank_request([make_order("A")], 0, 30, EPOCH)
    with pytest.raises(TaskMindApiResponseError) as info:
        _client(fake).rank(req)
    assert info.value.status == 400 and len(info.value.body) == 10


def test_redirects_are_not_followed(fake):
    fake.responses = [(302, {})]
    req = build_rank_request([make_order("A")], 0, 30, EPOCH)
    with pytest.raises(TaskMindApiResponseError) as info:
        _client(fake, retries=3).rank(req)
    assert info.value.status == 302 and len(fake.requests) == 1


def test_oversized_response_is_a_contract_error_and_not_retried(fake, monkeypatch):
    monkeypatch.setattr("app.integrations.taskmind.client.MAX_RESPONSE_BYTES", 16)
    fake.responses = [(200, _answer(["A"]))]
    req = build_rank_request([make_order("A")], 0, 30, EPOCH)
    with pytest.raises(TaskMindApiResponseError, match="maior que 16 bytes"):
        _client(fake, retries=3).rank(req)
    assert len(fake.requests) == 1


def test_non_utf8_response_is_a_contract_error_and_not_retried(fake):
    fake.responses = [(200, bytes([0xFF, 0xFE]) + b'{"ranked": []}')]
    req = build_rank_request([make_order("A")], 0, 30, EPOCH)
    with pytest.raises(TaskMindApiResponseError, match="UTF-8"):
        _client(fake, retries=3).rank(req)
    assert len(fake.requests) == 1


@pytest.mark.parametrize(
    "answer, reason",
    [
        (_answer(["A", "B"], strategy="BASIC"), "estratégia"),
        (_answer(["A", "B"], now="2026-01-01T00:05:00Z"), "instante"),
        (_answer(["A", "B"], now="ontem"), "now"),
        (_answer(["A", "B"], now="2026-01-01T00:00:00"), "now"),  # sem fuso
        (_answer(["A", "B"], strategy="NOVA"), "strategy"),
        (_answer(["A", "B", "X"]), "inesperados=['X']"),
        (_answer(["A"]), "ausentes=['B']"),
        (_answer(["A", "A", "B"]), "repetidos"),
        (_answer(["A", "B", "Z"]), "inesperados=['Z']"),  # Z está bloqueada: a API nunca a devolve
    ],
)
def test_response_must_be_the_answer_to_this_request(fake, answer, reason):
    fake.responses = [(200, answer)]
    req = build_rank_request([make_order("A"), make_order("B"), make_order("Z", dependencies=("A",))], 0, 30, EPOCH)
    with pytest.raises(TaskMindApiResponseError, match=re.escape(reason)):
        _client(fake, retries=0).rank(req)


def test_equivalent_instant_notation_is_accepted(fake):
    fake.responses = [(200, _answer(["A"], now="2026-01-01T00:00:00.000+00:00"))]
    req = build_rank_request([make_order("A")], 0, 30, EPOCH)
    assert _client(fake).rank(req).ranked == ("A",)


def test_oversized_batch_is_not_sent(fake):
    tasks = tuple(RankTask(id=f"t{i}", priority=3, created_at=EPOCH) for i in range(MAX_RANK_TASKS + 1))
    req = RankRequest(strategy="CONTEXTUAL", now=EPOCH, urgent_window_minutes=30, tasks=tasks)
    with pytest.raises(TaskMindApiRequestError, match=str(MAX_RANK_TASKS)):
        _client(fake).rank(req)
    assert fake.requests == []


def test_too_long_id_is_not_sent(fake):
    req = build_rank_request([make_order("P" * (MAX_ID_LENGTH + 1))], 0, 30, EPOCH)
    with pytest.raises(TaskMindApiRequestError):
        _client(fake).rank(req)
    assert fake.requests == []


@pytest.mark.parametrize("minutes", [1e12, -1e12, float("inf"), float("nan")])
def test_minutes_outside_datetime_range_are_a_request_error(minutes):
    with pytest.raises(TaskMindApiRequestError):
        to_instant(EPOCH, minutes)


def test_connection_refused_is_unavailable():
    req = build_rank_request([make_order("A")], 0, 30, EPOCH)
    with pytest.raises(TaskMindApiUnavailableError):
        TaskMindClient("http://127.0.0.1:9", timeout=0.5, retries=0).rank(req)


# ---------- comparação ----------


def test_compare_equal_and_different():
    assert compare(["A", "B"], ["A", "B"]).equal
    c = compare(["A", "B", "C"], ["B", "A", "D"])
    assert not c.equal and c.first_divergence == 0
    assert c.only_local == ("C",) and c.only_remote == ("D",)
    assert "divergem" in c.describe()
    assert compare(["A"], ["A", "B"]).first_divergence == 1
    assert compare([], []).equal and compare([], []).first_divergence is None


# ---------- modo experimental e fallback ----------


def _orders():
    return [
        make_order("A", priority=2, deadline=500),
        make_order("B", priority=5, deadline=500),
        make_order("U", priority=1, deadline=20),
        make_order("Z", dependencies=("A",)),
    ]


def test_disabled_integration_never_calls_the_api(fake):
    fake.responses = [(200, {"ranked": []})]
    local, cmp = experimental_rank(_orders(), 0, _settings(fake, taskmind_api_enabled=False))
    assert cmp is None and fake.requests == []
    assert [o.id for o in local] == [o.id for o in rank_orders(_orders(), 0, 30)]


def test_matching_ranking_is_reported_equal(fake):
    expected = [o.id for o in rank_orders(_orders(), 0, 30)]
    fake.responses = [(200, _answer(expected))]
    local, cmp = experimental_rank(_orders(), 0, _settings(fake), _client(fake))
    assert cmp.equal and [o.id for o in local] == expected
    assert fake.requests[0][2]["urgentWindowMinutes"] == 30


def test_divergence_is_logged_but_local_ranking_wins(fake, caplog):
    fake.responses = [(200, _answer(["A", "B", "U"]))]
    with caplog.at_level("WARNING", logger="taskmind.integration"):
        local, cmp = experimental_rank(_orders(), 0, _settings(fake), _client(fake))
    assert not cmp.equal
    assert [o.id for o in local] == [o.id for o in rank_orders(_orders(), 0, 30)]
    assert any("divergem" in r.getMessage() for r in caplog.records)


def test_api_failure_falls_back_to_local_ranking(fake, caplog):
    fake.responses = [(500, {})]
    with caplog.at_level("WARNING", logger="taskmind.integration"):
        local, cmp = experimental_rank(_orders(), 0, _settings(fake), _client(fake, retries=0))
    assert cmp is None
    assert [o.id for o in local] == [o.id for o in rank_orders(_orders(), 0, 30)]
    assert any("usando só o ranking local" in r.getMessage() for r in caplog.records)


def test_unrepresentable_deadline_falls_back_without_calling_the_api(fake, caplog):
    orders = _orders() + [make_order("LONGE", deadline=1e12)]
    with caplog.at_level("WARNING", logger="taskmind.integration"):
        local, cmp = experimental_rank(orders, 0, _settings(fake), _client(fake))
    assert cmp is None and fake.requests == []
    assert [o.id for o in local] == [o.id for o in rank_orders(orders, 0, 30)]
    assert any("usando só o ranking local" in r.getMessage() for r in caplog.records)


def test_malformed_api_answer_also_falls_back(fake):
    fake.responses = [(200, {"ranked": 7})]
    local, cmp = experimental_rank(_orders(), 0, _settings(fake), _client(fake, retries=0))
    assert cmp is None and local


# ---------- configuração ----------


def test_integration_is_off_by_default():
    s = Settings.from_env({})
    assert s.taskmind_api_enabled is False
    assert s.taskmind_api_url == "http://localhost:8080" and s.taskmind_api_timeout == 5.0
    assert s.taskmind_api_epoch == "2026-01-01T00:00:00Z"


def test_integration_settings_are_read_and_normalised():
    s = Settings.from_env(
        {
            "TASKMIND_API_ENABLED": "true",
            "TASKMIND_API_URL": "https://api.exemplo.com/",
            "TASKMIND_API_TIMEOUT": "2.5",
            "TASKMIND_API_EPOCH": "2026-03-01T00:00:00-03:00",
        }
    )
    assert s.taskmind_api_enabled and s.taskmind_api_url == "https://api.exemplo.com"
    assert s.taskmind_api_timeout == 2.5 and s.taskmind_api_epoch == "2026-03-01T03:00:00Z"


@pytest.mark.parametrize(
    "env,name",
    [
        ({"TASKMIND_API_ENABLED": "talvez"}, "TASKMIND_API_ENABLED"),
        ({"TASKMIND_API_URL": "localhost:8080"}, "TASKMIND_API_URL"),
        ({"TASKMIND_API_URL": "ftp://x"}, "TASKMIND_API_URL"),
        ({"TASKMIND_API_URL": "http://"}, "TASKMIND_API_URL"),
        ({"TASKMIND_API_TIMEOUT": "0"}, "TASKMIND_API_TIMEOUT"),
        ({"TASKMIND_API_TIMEOUT": "-1"}, "TASKMIND_API_TIMEOUT"),
        ({"TASKMIND_API_TIMEOUT": "abc"}, "TASKMIND_API_TIMEOUT"),
        ({"TASKMIND_API_TIMEOUT": "nan"}, "TASKMIND_API_TIMEOUT"),
        ({"TASKMIND_API_EPOCH": "ontem"}, "TASKMIND_API_EPOCH"),
        ({"TASKMIND_API_EPOCH": "2026-01-01T00:00:00"}, "TASKMIND_API_EPOCH"),
    ],
)
def test_invalid_integration_settings_name_the_variable(env, name):
    with pytest.raises(ConfigurationError, match=name):
        Settings.from_env(env)


@pytest.mark.parametrize("failure", [http.client.BadStatusLine("lixo"), http.client.IncompleteRead(b"{")])
def test_broken_http_reply_counts_as_unavailable(monkeypatch, failure):
    def broken(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr("app.integrations.taskmind.client._urlopen", broken)
    with pytest.raises(TaskMindApiUnavailableError):
        TaskMindClient("http://api", retries=0)._request("GET", "/api/health", None)


def test_comparison_does_not_retry(monkeypatch):
    calls = []

    def hang(*_args, **_kwargs):
        calls.append(1)
        raise TimeoutError

    monkeypatch.setattr("app.integrations.taskmind.client._urlopen", hang)
    settings = Settings.from_env({"TASKMIND_API_ENABLED": "1"})
    assert experimental_rank(_orders(), 0, settings)[1] is None and len(calls) == 1


# ---------- autenticação (client credentials, /api/v1) ----------


def _token(value="tok-1", expires_in=300):
    return 200, {"access_token": value, "token_type": "Bearer", "expires_in": expires_in}


def test_with_credentials_rank_goes_to_v1_with_a_cached_bearer_token(fake):
    fake.responses = [_token(), (200, _answer(["A"])), (200, _answer(["A"]))]
    creds = ClientCredentials(fake.url + "/token", "taskmind-logistics", "s3cr3t", timeout=2)
    client = _client(fake, credentials=creds)
    req = build_rank_request([make_order("A")], 0, 30, EPOCH)
    assert client.rank(req).ranked == ("A",)
    assert client.rank(req).ranked == ("A",)
    assert [r[1] for r in fake.requests] == ["/token", "/api/v1/prioritization/rank", "/api/v1/prioritization/rank"]
    assert fake.requests[0][2] == {
        "grant_type": "client_credentials",
        "client_id": "taskmind-logistics",
        "client_secret": "s3cr3t",
    }
    assert fake.headers[1]["Authorization"] == fake.headers[2]["Authorization"] == "Bearer tok-1"
    assert "s3cr3t" not in repr(creds)


def test_expired_token_is_renewed_and_a_401_drops_the_cache(fake):
    now = [0.0]
    fake.responses = [_token("t1", 60), (200, _answer(["A"])), _token("t2"), (401, {"code": "UNAUTHENTICATED"})]
    creds = ClientCredentials(fake.url + "/token", "c", "s", timeout=2, clock=lambda: now[0])
    client = _client(fake, credentials=creds, retries=0)
    req = build_rank_request([make_order("A")], 0, 30, EPOCH)
    client.rank(req)
    now[0] = 31.0  # 60 s de validade menos a margem de 30 s: vencido
    with pytest.raises(TaskMindApiResponseError):
        client.rank(req)
    assert [h.get("Authorization") for h in fake.headers if "Authorization" in h] == ["Bearer t1", "Bearer t2"]
    assert creds._token is None


@pytest.mark.parametrize(
    "answer, error",
    [
        ((401, {"error": "invalid_client"}), TaskMindApiResponseError),
        ((200, {"token_type": "Bearer"}), TaskMindApiResponseError),
        ((200, b"nao e json"), TaskMindApiResponseError),
        ((503, {}), TaskMindApiUnavailableError),
    ],
)
def test_token_failures_are_typed_and_do_not_leak_the_body(fake, answer, error):
    fake.responses = [answer]
    creds = ClientCredentials(fake.url + "/token", "c", "s", timeout=2)
    with pytest.raises(error) as exc:
        creds.token()
    assert "invalid_client" not in str(exc.value) and getattr(exc.value, "body", "") in ("", None)


def test_experimental_rank_uses_the_credentials_from_the_settings(fake):
    fake.responses = [_token(), (200, _answer(["A"]))]
    settings = _settings(
        fake,
        taskmind_api_epoch=EPOCH,
        taskmind_api_token_url=fake.url + "/token",
        taskmind_api_client_id="c",
        taskmind_api_client_secret="s",
    )
    experimental_rank([make_order("A")], 0, settings)
    assert [r[1] for r in fake.requests] == ["/token", "/api/v1/prioritization/rank"]


def test_organization_role_forwards_the_user_token_not_the_service_one(fake):
    org = "00000000-0000-0000-0000-000000000001"
    fake.responses = [(200, {"id": org, "role": "COURIER"}), (200, {"id": org, "role": None}), (200, {"role": 7})]
    creds = ClientCredentials(fake.url + "/token", "c", "s", timeout=2)
    client = _client(fake, credentials=creds)
    assert client.organization_role(org, "tok-usuario") == "COURIER"
    assert fake.requests[0][:2] == ("GET", f"/api/v1/organizations/{org}")
    assert fake.headers[0]["Authorization"] == "Bearer tok-usuario"
    assert client.organization_role(org, "t") is None  # administrador da plataforma
    with pytest.raises(TaskMindApiResponseError):
        client.organization_role(org, "t")
    assert all(r[1] != "/token" for r in fake.requests)  # a conta de serviço nunca entrou


def test_organization_role_404_is_a_response_error(fake):
    fake.responses = [(404, {"code": "ORGANIZATION_NOT_FOUND"})]
    with pytest.raises(TaskMindApiResponseError) as exc:
        _client(fake).organization_role("x", "t")
    assert exc.value.status == 404
