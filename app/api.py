"""Interface REST (FastAPI). Opcional: o núcleo do sistema não depende de FastAPI.

Execução:  uvicorn app.api:create_app --factory --reload

Contratos importantes:
* ``GET /health``  -> liveness: o processo responde (não toca no banco).
* ``GET /ready``   -> readiness: o banco SQLite responde e o mapa está legível (503 se não).
* ``POST /plan``   -> DRY-RUN: calcula a distribuição, NÃO grava nada (``"dry_run": true``).
* ``POST /plan/commit`` -> calcula e confirma via ``process_order`` (idempotente, exige ``Idempotency-Key``).
* ``POST /orders/{id}/start`` e ``/deliver`` -> saída e conclusão da entrega; confirmar o plano só atribui.

Segurança (opcional, ``TASKMIND_AUTH_ISSUER``): token JWT em toda rota menos as sondas; alterar exige papel de
escrita. Com ela, as mesmas rotas existem em ``/organizations/{uuid}/...``: banco próprio por organização e permissões
pelo papel na organização (``app.tenancy``). Limite de requisições por cliente (``app.ratelimit``). Relógio (opcional, ``TASKMIND_SERVER_CLOCK=1``): atribuir, sair, entregar e confirmar o plano usam o
relógio do servidor, e ``current_time`` no corpo é recusado.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime
from typing import Any

from app.auth import PUBLIC_PATHS, TokenVerifier, authorize
from app.config import Settings
from app.domain.actor import current_actor
from app.domain.exceptions import (
    AlreadyAssignedError,
    CapacityExceededError,
    ConcurrentModificationError,
    CourierUnavailableError,
    DatabaseUnavailableError,
    DuplicateCourierError,
    DuplicateOrderError,
    ForbiddenError,
    IdempotencyConflictError,
    InvalidTransitionError,
    MapUnavailableError,
    MembershipUnavailableError,
    OrderBlockedError,
    TaskMindError,
    TooManyRequestsError,
    UnauthorizedError,
    UnknownCourierError,
    UnknownDependencyError,
    UnknownLocationError,
    UnknownOrderError,
    UnknownOrganizationError,
    ValidationError,
)
from app.domain.models import Courier, Graph, Order, OrderStatus, reject_unknown
from app.domain.validation import ensure_finite_number, is_valid_unicode
from app.integrations.taskmind import TaskMindClient, experimental_rank
from app.logging_config import configure_logging
from app.ratelimit import RateLimiter, retry_after
from app.repositories.files import load_graph
from app.repositories.orders import OrderRepository, ProcessResult
from app.services.assignment import AssignmentPlan, assign_orders
from app.services.prioritization import explain_rank, rank_orders
from app.services.routing import shortest_path
from app.services.simulation import SimulationRequest, simulate
from app.tenancy import (
    Memberships,
    Permission,
    TenantRepositories,
    check,
    current_repository,
    current_role,
    parse_organization,
)

MAX_PAGE = 1000  # registros por página nas listagens
MAX_OFFSET = 1_000_000_000  # cabe com folga no inteiro do SQLite
#: Maior corpo de requisição aceito (bytes). O maior corpo legítimo, uma simulação no teto de eventos, fica bem abaixo.
MAX_BODY_BYTES = 1024 * 1024
#: Simulações simultâneas por processo: cada uma pode ocupar a CPU por segundos.
MAX_CONCURRENT_SIMULATIONS = 1

#: Trechos das rotas de pedidos: num ID com barras, o endereço dele se confundiria com o de outra rota.
_RESERVED_SEGMENTS = {"history", "times", "dependencies"}

log = logging.getLogger(__name__)

#: Mapeamento exceção -> HTTP. A primeira correspondência vence (subclasses antes das bases).
_HTTP_STATUS: list[tuple[type[Exception], int]] = [
    (UnknownOrderError, 404),
    (UnknownCourierError, 404),
    (UnknownLocationError, 404),
    (UnknownOrganizationError, 404),
    (DuplicateOrderError, 409),
    (DuplicateCourierError, 409),
    (AlreadyAssignedError, 409),
    (ConcurrentModificationError, 409),
    (InvalidTransitionError, 409),
    (IdempotencyConflictError, 409),
    (CapacityExceededError, 409),
    (OrderBlockedError, 409),
    (CourierUnavailableError, 409),
    (UnauthorizedError, 401),
    (ForbiddenError, 403),
    (TooManyRequestsError, 429),
    (DatabaseUnavailableError, 503),
    (MapUnavailableError, 503),
    (MembershipUnavailableError, 503),
    (ValidationError, 422),
    (TaskMindError, 400),
]


def _plan_body(plan: AssignmentPlan) -> dict[str, Any]:
    return {
        "assignments": [asdict(a) for a in plan.assignments],
        "unassigned": [asdict(u) for u in plan.unassigned],
        "blocked": {k: list(v) for k, v in plan.blocked.items()},
        "at_risk": [a.order_id for a in plan.at_risk],
    }


def _result_body(r: ProcessResult) -> dict[str, Any]:
    return {"order_id": r.order_id, "courier_id": r.courier_id, "status": r.status, "replayed": r.replayed}


class _BodyLimit:
    """Middleware ASGI: recusa com 413 corpos acima de ``limit`` bytes, com ou sem ``Content-Length``.

    Com o cabeçalho, recusa antes de ler; sem ele (envio em partes), conta o que chega e para no limite, sem guardar
    o resto na memória.
    """

    def __init__(self, app: Any, limit: int) -> None:
        self.app = app
        self.limit = limit

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        from starlette.exceptions import HTTPException
        from starlette.responses import JSONResponse

        message = f"corpo da requisição maior que {self.limit} bytes"
        declared = dict(scope["headers"]).get(b"content-length")
        if declared is not None and declared.isdigit() and int(declared) > self.limit:
            response = JSONResponse({"error": "PayloadTooLarge", "message": message}, status_code=413)
            await response(scope, receive, send)
            return
        received = 0

        async def limited_receive() -> Any:
            nonlocal received
            event = await receive()
            if event["type"] == "http.request":
                received += len(event.get("body", b""))
                if received > self.limit:
                    raise HTTPException(status_code=413, detail=message)
            return event

        await self.app(scope, limited_receive, send)


def create_app(settings: Settings | None = None, clock: Callable[[], float] = time.time) -> Any:
    """Cria a aplicação FastAPI (importa FastAPI sob demanda).

    :param clock: segundos desde 1970 (UTC); dá o "agora" das operações reais com ``TASKMIND_SERVER_CLOCK=1``
    """
    from fastapi import APIRouter, Body, Depends, FastAPI, Header, Query, Request
    from fastapi.exceptions import RequestValidationError
    from fastapi.responses import JSONResponse
    from starlette.background import BackgroundTask
    from starlette.concurrency import run_in_threadpool

    settings = settings or Settings.from_env()
    configure_logging(settings.log_level, settings.log_json)
    repo = OrderRepository(settings.db_path, settings.retention_days)
    window = settings.urgent_window_minutes
    docs = settings.docs_enabled  # documentação interativa só quando ligada (TASKMIND_DOCS_ENABLED=1)
    epoch = datetime.fromisoformat(settings.taskmind_api_epoch.replace("Z", "+00:00")).timestamp()
    tenants = TenantRepositories(settings.db_path, settings.retention_days)
    limiter = (
        RateLimiter(settings.rate_limit_capacity, settings.rate_limit_refill) if settings.rate_limit_capacity else None
    )
    verifier = None
    memberships = None
    if settings.auth_enabled:
        verifier = TokenVerifier(settings.auth_issuer, settings.auth_jwks_url, settings.auth_audience)
        memberships = Memberships(TaskMindClient(settings.taskmind_api_url, settings.taskmind_api_timeout, retries=1))
    else:
        log.warning("auth_disabled: a API REST aceita requisições sem token (defina TASKMIND_AUTH_ISSUER)")

    def spend(key: str) -> None:
        if limiter is not None:
            wait = limiter.take(key)
            if wait:
                raise TooManyRequestsError(
                    "limite de requisições excedido; tente de novo em instantes", retry_after(wait)
                )

    async def guard(request: Request) -> None:
        """Autenticação (se ligada) e limite de requisições, em toda rota menos as sondas."""
        if request.url.path in PUBLIC_PATHS:
            return
        ip = "ip:" + (request.client.host if request.client else "?")
        if verifier is None:
            spend(ip)
            return
        try:
            # a validação pode buscar as chaves do provedor (rede): fora do laço de eventos
            actor = await run_in_threadpool(
                authorize,
                verifier.verify,
                request.method,
                request.url.path,
                request.headers.get("authorization"),
                settings.auth_write_role,
            )
        except UnauthorizedError:
            spend(ip)  # tentativas com token inválido contam no balde do endereço
            raise
        spend(f"sub:{actor}")
        current_actor.set(actor)  # a rota roda numa cópia deste contexto: a auditoria vê o autor

    async def enter_organization(request: Request) -> None:
        """Rotas ``/organizations/{id}/...``: confere a participação na TaskMind API e escolhe o banco."""
        assert memberships is not None  # as rotas por organização só existem com a autenticação ligada
        organization = parse_organization(request.path_params["organization_id"])
        token = request.headers["authorization"].strip().partition(" ")[2].strip()
        role = await run_in_threadpool(memberships.role, current_actor.get() or "", token, organization)
        current_role.set(role)
        current_repository.set(await run_in_threadpool(tenants.get, organization))

    # com "from __future__ import annotations" a anotação é texto, e Request só existe neste escopo
    guard.__annotations__["request"] = Request
    enter_organization.__annotations__["request"] = Request

    def need(permission: Permission) -> list[Any]:
        """Dependência da rota: a permissão, conferida pelo papel na organização (rotas sem organização: nada)."""

        async def checked() -> None:
            check(permission)

        return [Depends(checked)]

    def acting_courier() -> str | None:
        """Com o papel COURIER, o usuário que age: saída e entrega só dos pedidos do entregador ligado a ele."""
        return current_actor.get() if current_role.get() == "COURIER" else None

    def store() -> OrderRepository:
        """Banco da requisição: o da organização, ou o padrão nas rotas sem organização."""
        return current_repository.get() or repo

    dependencies = [Depends(guard)]
    app = FastAPI(
        title="TaskMind Logistics",
        version="1.0.0",
        docs_url="/docs" if docs else None,
        redoc_url="/redoc" if docs else None,
        openapi_url="/openapi.json" if docs else None,
        dependencies=dependencies,
    )
    app.add_middleware(_BodyLimit, limit=MAX_BODY_BYTES)
    app.state.repo = repo
    app.state.simulation_slots = threading.BoundedSemaphore(MAX_CONCURRENT_SIMULATIONS)

    def graph() -> Graph:
        try:
            return load_graph(settings.data_dir / "map.json")
        except (ValidationError, OSError) as exc:  # o motivo (com o caminho do arquivo) fica só no log
            log.error("map_unavailable", exc_info=exc)
            raise MapUnavailableError("mapa indisponível no servidor") from exc

    def operation_time(body: dict, required: bool) -> Any:
        """O "agora" de uma operação real: o do servidor, com ``TASKMIND_SERVER_CLOCK=1``; senão, o do corpo."""
        if settings.server_clock:
            if "current_time" in body:
                raise ValidationError("current_time não é aceito: o relógio é do servidor (TASKMIND_SERVER_CLOCK=1)")
            return max(0.0, (clock() - epoch) / 60)
        if required:
            return ensure_finite_number(body.get("current_time"), "current_time", minimum=0)
        return body.get("current_time")

    def require_location(name: str) -> None:
        """Local fora do mapa deixaria o pedido ou o entregador fora de todo plano, sem como corrigir pela API."""
        if name not in graph():
            raise ValidationError(f"local {name!r} não existe no mapa")

    @app.exception_handler(TaskMindError)
    async def _handle(_request: Any, exc: TaskMindError) -> Any:
        status = next(code for cls, code in _HTTP_STATUS if isinstance(exc, cls))
        headers = None
        if status == 429:
            headers = {"Retry-After": str(getattr(exc, "retry_after", 1))}
        elif status == 401:
            headers = {"WWW-Authenticate": "Bearer"}
        body = {"error": type(exc).__name__, "message": str(exc)}
        return JSONResponse(status_code=status, content=body, headers=headers)

    @app.exception_handler(sqlite3.OperationalError)
    async def _handle_database(_request: Any, exc: sqlite3.OperationalError) -> Any:
        log.error("database_error", exc_info=exc)
        body = {"error": "DatabaseUnavailableError", "message": "banco ocupado ou indisponível; tente de novo"}
        return JSONResponse(status_code=503, content=body)

    @app.exception_handler(RequestValidationError)
    async def _handle_request(_request: Any, exc: RequestValidationError) -> Any:
        # O padrão do FastAPI repete a entrada na resposta e falha (500) se ela tiver NaN ou Unicode inválido.
        detail = [{field: error[field] for field in ("type", "loc", "msg")} for error in exc.errors()]
        return JSONResponse(status_code=422, content={"detail": detail})

    @app.get("/health")
    def health() -> dict[str, str]:
        """Liveness: o processo está de pé."""
        return {"status": "ok"}

    @app.get("/ready")
    def ready() -> dict[str, str]:
        """Readiness: o banco responde e o mapa está legível. 503 caso contrário."""
        repo.ping()
        graph()
        return {"status": "ready"}

    router = APIRouter()

    @router.post("/orders", status_code=201, dependencies=need(Permission.ORDER_WRITE))
    def create_order(body: dict = Body(...)) -> dict:
        order = Order.from_dict(body)
        if order.status is not OrderStatus.PENDING:  # os demais estados têm operações próprias, com regras
            raise ValidationError(f"pedido novo {order.id!r} deve nascer 'pending' (recebido {order.status.value!r})")
        segments = order.id.split("/")
        if len(segments) > 1 and not _RESERVED_SEGMENTS.isdisjoint(segments):
            raise ValidationError(f"pedido {order.id!r}: ID com barras não pode ter {sorted(_RESERVED_SEGMENTS)}")
        if not {".", ".."}.isdisjoint(segments):  # o cliente HTTP resolve esses trechos antes de enviar
            raise ValidationError(f"pedido {order.id!r}: ID não pode ter '.' nem '..' como trecho")
        require_location(order.destination)
        # Pedidos nunca são excluídos: exigir que as dependências já existam impede também ciclos. Sem isto, um único
        # pedido com dependência inexistente faria toda simulação seguinte ser recusada, sem como corrigir pela API.
        missing = [(order.id, d) for d in order.dependencies if store().get_order(d) is None]
        if missing:
            raise UnknownDependencyError(missing)
        store().add_order(order)
        return order.to_dict()

    @router.get("/orders", dependencies=need(Permission.READ))
    def list_orders(
        status: OrderStatus | None = None,
        limit: int | None = Query(None, ge=1, le=MAX_PAGE),
        offset: int = Query(0, ge=0, le=MAX_OFFSET),
    ) -> list[dict]:
        return [o.to_dict() for o in store().list_orders(status, limit, offset)]

    @router.post("/couriers", status_code=201, dependencies=need(Permission.DISPATCH))
    def create_courier(body: dict = Body(...)) -> dict:
        courier = Courier.from_dict(body)
        require_location(courier.location)
        store().add_courier(courier)
        return courier.to_dict()  # o que foi validado e gravado, não o corpo recebido

    @router.get("/couriers", dependencies=need(Permission.READ))
    def list_couriers() -> list[dict]:
        return [c.to_dict() for c in store().list_couriers()]

    @router.post("/couriers/{courier_id:path}/availability", dependencies=need(Permission.DISPATCH))
    def courier_availability(courier_id: str, body: dict = Body(...)) -> dict:
        """Corpo: ``{"available_at": 120}`` (corrige quando fica livre) e/ou ``{"active": false}`` (afasta)."""
        if not body or not set(body) <= {"available_at", "active"} or None in body.values():
            raise ValidationError("informe 'available_at' e/ou 'active'")
        courier, released = store().update_courier(courier_id, **body)
        return {**courier.to_dict(), "released": released}

    @router.put("/couriers/{courier_id:path}/user", dependencies=need(Permission.DISPATCH))
    def link_courier_user(courier_id: str, body: dict = Body(...)) -> dict:
        """Liga o entregador a um usuário: corpo ``{"subject": "<sub do token>"}``."""
        reject_unknown(body, ("subject",), "usuário do entregador")
        subject = body.get("subject")
        if not isinstance(subject, str) or not subject.strip() or len(subject) > 255 or not is_valid_unicode(subject):
            raise ValidationError("campo 'subject' é obrigatório (até 255 caracteres)")
        store().link_courier_user(courier_id, subject)
        return {"courier_id": courier_id, "subject": subject}

    @router.get("/couriers/{courier_id:path}/user", dependencies=need(Permission.READ))
    def get_courier_user(courier_id: str) -> dict:
        if store().get_courier(courier_id) is None:
            raise UnknownCourierError(f"entregador {courier_id!r} não existe")
        return {"courier_id": courier_id, "subject": store().courier_user(courier_id)}

    @router.delete("/couriers/{courier_id:path}/user", dependencies=need(Permission.DISPATCH))
    def unlink_courier_user(courier_id: str) -> dict:
        if not store().unlink_courier_user(courier_id):
            raise UnknownCourierError(f"entregador {courier_id!r} não tem usuário ligado")
        return {"courier_id": courier_id, "subject": None}

    @router.get("/rank", dependencies=need(Permission.READ))
    def rank(current_time: float) -> Any:
        orders = store().list_orders()
        ranked = rank_orders(orders, current_time, window)
        body = [{"order": o.to_dict(), "why": explain_rank(o, current_time, window)} for o in ranked]
        if not settings.taskmind_api_enabled:
            return body
        # a comparação com a TaskMindAPI só vai para o log: roda depois da resposta, para não atrasá-la
        return JSONResponse(body, background=BackgroundTask(experimental_rank, orders, current_time, settings))

    @router.get("/route", dependencies=need(Permission.READ))
    def route(origin: str, destination: str) -> dict:
        r = shortest_path(graph(), origin, destination)
        return {"found": r.found, "path": list(r.path), "total_time": r.total_time}

    @router.post("/plan", dependencies=need(Permission.READ))
    def plan(current_time: float) -> dict:
        """DRY-RUN: calcula a distribuição e devolve o plano, sem gravar nada."""
        # mesma regra do /plan/commit: a prévia não pode aceitar um instante que a confirmação recusaria
        now = ensure_finite_number(current_time, "current_time", minimum=0)
        p = assign_orders(store().list_orders(), store().list_couriers(), graph(), now, urgent_window=window)
        return {"dry_run": True, **_plan_body(p)}

    @router.post("/plan/commit", dependencies=need(Permission.DISPATCH))
    def plan_commit(body: dict = Body(...), idempotency_key: str | None = Header(None)) -> dict:
        """Calcula e CONFIRMA o plano. Corpo: ``{"current_time": 100}``; cabeçalho ``Idempotency-Key`` obrigatório.

        O plano é calculado, confirmado e gravado numa só transação. Repetir a chave devolve o resultado original.
        """
        if not idempotency_key:
            raise ValidationError("cabeçalho Idempotency-Key é obrigatório")
        reject_unknown(body, ("current_time",), "plano")
        now = operation_time(body, required=True)
        roads = graph()

        def planner(orders: list[Order], couriers: list[Courier]) -> dict[str, Any]:
            return _plan_body(assign_orders(orders, couriers, roads, now, urgent_window=window))

        return {"dry_run": False, **store().commit_plan(planner, now, idempotency_key)}

    @router.post("/orders/{order_id:path}/assign", dependencies=need(Permission.DISPATCH))
    def assign(order_id: str, body: dict = Body(...), idempotency_key: str | None = Header(None)) -> dict:
        """Cabeçalho obrigatório ``Idempotency-Key``; corpo: ``{"courier_id": "D01"}`` (``current_time`` opcional)."""
        if not idempotency_key:
            raise ValidationError("cabeçalho Idempotency-Key é obrigatório")
        reject_unknown(body, ("courier_id", "current_time"), "atribuição")
        courier_id = body.get("courier_id")
        if not isinstance(courier_id, str) or not is_valid_unicode(courier_id):
            raise ValidationError("campo 'courier_id' é obrigatório")
        r = store().process_order(order_id, courier_id, idempotency_key, operation_time(body, required=False))
        return _result_body(r)

    @router.post("/orders/{order_id:path}/start", dependencies=need(Permission.DELIVERY))
    def start(order_id: str, body: dict = Body(...), idempotency_key: str | None = Header(None)) -> dict:
        """Registra a saída. Cabeçalho ``Idempotency-Key`` obrigatório; corpo: ``{"current_time": 100}``."""
        if not idempotency_key:
            raise ValidationError("cabeçalho Idempotency-Key é obrigatório")
        reject_unknown(body, ("current_time",), "saída")
        now = operation_time(body, required=True)
        return _result_body(store().start_delivery(order_id, now, idempotency_key, acting_courier()))

    @router.post("/orders/{order_id:path}/deliver", dependencies=need(Permission.DELIVERY))
    def deliver(order_id: str, body: dict = Body(...), idempotency_key: str | None = Header(None)) -> dict:
        """Confirma a entrega. Cabeçalho ``Idempotency-Key`` obrigatório; corpo: ``{"current_time": 120}``."""
        if not idempotency_key:
            raise ValidationError("cabeçalho Idempotency-Key é obrigatório")
        reject_unknown(body, ("current_time",), "entrega")
        now = operation_time(body, required=True)
        r = store().complete_delivery(order_id, now, idempotency_key, acting_courier())
        return {**_result_body(r), "released": list(r.released)}

    @router.get("/orders/{order_id:path}/history", dependencies=need(Permission.READ))
    def history(order_id: str) -> list[dict]:
        """Transições de status com instante do registro (UTC) e entregador responsável."""
        return store().order_history(order_id)

    @router.get("/orders/{order_id:path}/times", dependencies=need(Permission.READ))
    def times(order_id: str) -> dict:
        """Horários operacionais (minutos): atribuição, chegada prevista, saída e entrega."""
        return store().delivery_times(order_id)

    @router.get(
        "/orders/{order_id:path}", dependencies=need(Permission.READ)
    )  # depois das rotas mais específicas: o ID pode ter barras
    def get_order(order_id: str) -> dict:
        order = store().get_order(order_id)
        if order is None:
            raise UnknownOrderError(f"pedido {order_id!r} não existe")
        return order.to_dict()

    @router.post("/orders/{order_id:path}/cancel", dependencies=need(Permission.ORDER_WRITE))
    def cancel(order_id: str) -> dict:
        return store().transition(order_id, OrderStatus.CANCELLED).to_dict()

    @router.post("/orders/{order_id:path}/release", dependencies=need(Permission.ORDER_WRITE))
    def release(order_id: str) -> dict:
        """Devolve à fila um pedido atribuído que ainda não saiu."""
        return store().transition(order_id, OrderStatus.PENDING).to_dict()

    @router.delete(
        "/orders/{order_id:path}/dependencies/{dependency_id:path}", dependencies=need(Permission.ORDER_WRITE)
    )
    def remove_dependency(order_id: str, dependency_id: str) -> dict:
        """Remove uma dependência de um pedido ainda não atribuído (ex.: a dependência foi cancelada)."""
        return store().remove_dependency(order_id, dependency_id).to_dict()

    @router.get("/audit", dependencies=need(Permission.READ))
    def audit(
        order_id: str | None = None,
        limit: int | None = Query(None, ge=1, le=MAX_PAGE),
        offset: int = Query(0, ge=0, le=MAX_OFFSET),
    ) -> list[dict]:
        return store().audit_events(order_id, limit, offset)

    @router.post("/simulate", dependencies=need(Permission.READ))
    def run_simulation(body: dict = Body(...)) -> dict:
        """Corpo: ``{"events": [...], "start_time": 0}``. A estrutura inteira é validada antes de simular."""
        req = SimulationRequest.from_dict(body)
        slots = app.state.simulation_slots
        if not slots.acquire(blocking=False):
            raise TooManyRequestsError("há uma simulação em andamento; tente de novo em instantes")
        try:
            result = simulate(
                store().list_orders(), store().list_couriers(), graph(), req.events, req.start_time, window
            )
        finally:
            slots.release()
        return {
            "history": result.history,
            "at_risk": result.at_risk,
            "fingerprint": result.fingerprint(),
            "orders": {k: v.to_dict() for k, v in result.orders.items()},
        }

    app.include_router(router)
    if settings.auth_enabled:
        app.include_router(
            router, prefix="/organizations/{organization_id}", dependencies=[Depends(enter_organization)]
        )
    return app
