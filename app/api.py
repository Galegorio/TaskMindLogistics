"""Interface REST (FastAPI). Opcional: o núcleo do sistema não depende de FastAPI.

Execução:  uvicorn app.api:create_app --factory --reload

Contratos importantes:
* ``GET /health``  -> liveness: o processo responde (não toca no banco).
* ``GET /ready``   -> readiness: o banco SQLite responde (503 se não).
* ``POST /plan``   -> DRY-RUN: calcula a distribuição, NÃO grava nada (``"dry_run": true``).
* ``POST /plan/commit`` -> calcula e confirma via ``process_order`` (idempotente, exige ``Idempotency-Key``).
* ``POST /orders/{id}/start`` e ``/deliver`` -> saída e conclusão da entrega; confirmar o plano só atribui.
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from app.config import Settings
from app.domain.exceptions import (
    AlreadyAssignedError,
    CapacityExceededError,
    ConcurrentModificationError,
    CourierUnavailableError,
    DatabaseUnavailableError,
    DuplicateOrderError,
    IdempotencyConflictError,
    InvalidTransitionError,
    OrderBlockedError,
    TaskMindError,
    UnknownCourierError,
    UnknownDependencyError,
    UnknownLocationError,
    UnknownOrderError,
    ValidationError,
)
from app.domain.models import Courier, Order, OrderStatus
from app.domain.validation import ensure_finite_number, is_valid_unicode
from app.integrations.taskmind import experimental_rank
from app.logging_config import configure_logging
from app.repositories.files import load_graph
from app.repositories.orders import OrderRepository, ProcessResult
from app.services.assignment import AssignmentPlan, assign_orders
from app.services.prioritization import explain_rank
from app.services.routing import shortest_path
from app.services.simulation import SimulationRequest, simulate

#: Mapeamento exceção -> HTTP. A primeira correspondência vence (subclasses antes das bases).
_HTTP_STATUS: list[tuple[type[Exception], int]] = [
    (UnknownOrderError, 404),
    (UnknownCourierError, 404),
    (UnknownLocationError, 404),
    (DuplicateOrderError, 409),
    (AlreadyAssignedError, 409),
    (ConcurrentModificationError, 409),
    (InvalidTransitionError, 409),
    (IdempotencyConflictError, 409),
    (CapacityExceededError, 409),
    (OrderBlockedError, 409),
    (CourierUnavailableError, 409),
    (DatabaseUnavailableError, 503),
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


def create_app(settings: Settings | None = None) -> Any:
    """Cria a aplicação FastAPI (importa FastAPI sob demanda)."""
    from fastapi import Body, FastAPI, Header
    from fastapi.responses import JSONResponse

    settings = settings or Settings.from_env()
    configure_logging(settings.log_level, settings.log_json)
    repo = OrderRepository(settings.db_path, settings.retention_days)
    window = settings.urgent_window_minutes
    app = FastAPI(title="TaskMind Logistics", version="1.0.0")
    app.state.repo = repo

    def graph():
        return load_graph(settings.data_dir / "map.json")

    @app.exception_handler(TaskMindError)
    async def _handle(_request: Any, exc: TaskMindError) -> Any:
        status = next(code for cls, code in _HTTP_STATUS if isinstance(exc, cls))
        return JSONResponse(status_code=status, content={"error": type(exc).__name__, "message": str(exc)})

    @app.get("/health")
    def health() -> dict[str, str]:
        """Liveness: o processo está de pé."""
        return {"status": "ok"}

    @app.get("/ready")
    def ready() -> dict[str, str]:
        """Readiness: o banco responde. 503 (DatabaseUnavailableError) caso contrário."""
        repo.ping()
        return {"status": "ready"}

    @app.post("/orders", status_code=201)
    def create_order(body: dict = Body(...)) -> dict:
        order = Order.from_dict(body)
        # Pedidos nunca são excluídos: exigir que as dependências já existam impede também ciclos. Sem isto, um único
        # pedido com dependência inexistente faria toda simulação seguinte ser recusada, sem como corrigir pela API.
        missing = [(order.id, d) for d in order.dependencies if repo.get_order(d) is None]
        if missing:
            raise UnknownDependencyError(missing)
        repo.add_order(order)
        return order.to_dict()

    @app.get("/orders")
    def list_orders() -> list[dict]:
        return [o.to_dict() for o in repo.list_orders()]

    @app.post("/couriers", status_code=201)
    def create_courier(body: dict = Body(...)) -> dict:
        courier = Courier.from_dict(body)
        repo.add_courier(courier)
        return courier.to_dict()  # o que foi validado e gravado, não o corpo recebido

    @app.get("/rank")
    def rank(current_time: float) -> list[dict]:
        # Com TASKMIND_API_ENABLED=1 compara com a TaskMindAPI (só log); o resultado devolvido é sempre o local.
        ranked, _comparison = experimental_rank(repo.list_orders(), current_time, settings)
        return [{"order": o.to_dict(), "why": explain_rank(o, current_time, window)} for o in ranked]

    @app.get("/route")
    def route(origin: str, destination: str) -> dict:
        r = shortest_path(graph(), origin, destination)
        return {"found": r.found, "path": list(r.path), "total_time": r.total_time}

    @app.post("/plan")
    def plan(current_time: float) -> dict:
        """DRY-RUN: calcula a distribuição e devolve o plano, sem gravar nada."""
        p = assign_orders(repo.list_orders(), repo.list_couriers(), graph(), current_time, urgent_window=window)
        return {"dry_run": True, **_plan_body(p)}

    @app.post("/plan/commit")
    def plan_commit(body: dict = Body(...), idempotency_key: str | None = Header(None)) -> dict:
        """Calcula e CONFIRMA o plano. Corpo: ``{"current_time": 100}``; cabeçalho ``Idempotency-Key`` obrigatório.

        O plano é calculado, confirmado e gravado numa só transação. Repetir a chave devolve o resultado original.
        """
        if not idempotency_key:
            raise ValidationError("cabeçalho Idempotency-Key é obrigatório")
        now = ensure_finite_number(body.get("current_time"), "current_time", minimum=0)
        roads = graph()

        def planner(orders: list[Order], couriers: list[Courier]) -> dict[str, Any]:
            return _plan_body(assign_orders(orders, couriers, roads, now, urgent_window=window))

        return {"dry_run": False, **repo.commit_plan(planner, now, idempotency_key)}

    @app.post("/orders/{order_id}/assign")
    def assign(order_id: str, body: dict = Body(...), idempotency_key: str | None = Header(None)) -> dict:
        """Cabeçalho obrigatório ``Idempotency-Key``; corpo: ``{"courier_id": "D01"}`` (``current_time`` opcional)."""
        if not idempotency_key:
            raise ValidationError("cabeçalho Idempotency-Key é obrigatório")
        courier_id = body.get("courier_id")
        if not isinstance(courier_id, str) or not is_valid_unicode(courier_id):
            raise ValidationError("campo 'courier_id' é obrigatório")
        r = repo.process_order(order_id, courier_id, idempotency_key, body.get("current_time"))
        return _result_body(r)

    @app.post("/orders/{order_id}/start")
    def start(order_id: str, body: dict = Body(...), idempotency_key: str | None = Header(None)) -> dict:
        """Registra a saída. Cabeçalho ``Idempotency-Key`` obrigatório; corpo: ``{"current_time": 100}``."""
        if not idempotency_key:
            raise ValidationError("cabeçalho Idempotency-Key é obrigatório")
        now = ensure_finite_number(body.get("current_time"), "current_time", minimum=0)
        return _result_body(repo.start_delivery(order_id, now, idempotency_key))

    @app.post("/orders/{order_id}/deliver")
    def deliver(order_id: str, body: dict = Body(...), idempotency_key: str | None = Header(None)) -> dict:
        """Confirma a entrega. Cabeçalho ``Idempotency-Key`` obrigatório; corpo: ``{"current_time": 120}``."""
        if not idempotency_key:
            raise ValidationError("cabeçalho Idempotency-Key é obrigatório")
        now = ensure_finite_number(body.get("current_time"), "current_time", minimum=0)
        r = repo.complete_delivery(order_id, now, idempotency_key)
        return {**_result_body(r), "released": list(r.released)}

    @app.get("/orders/{order_id}/history")
    def history(order_id: str) -> list[dict]:
        """Transições de status com instante do registro (UTC) e entregador responsável."""
        return repo.order_history(order_id)

    @app.get("/orders/{order_id}/times")
    def times(order_id: str) -> dict:
        """Horários operacionais (minutos): atribuição, chegada prevista, saída e entrega."""
        return repo.delivery_times(order_id)

    @app.post("/orders/{order_id}/cancel")
    def cancel(order_id: str) -> dict:
        return repo.transition(order_id, OrderStatus.CANCELLED).to_dict()

    @app.get("/audit")
    def audit(order_id: str | None = None) -> list[dict]:
        return repo.audit_events(order_id)

    @app.post("/simulate")
    def run_simulation(body: dict = Body(...)) -> dict:
        """Corpo: ``{"events": [...], "start_time": 0}``. A estrutura inteira é validada antes de simular."""
        req = SimulationRequest.from_dict(body)
        result = simulate(repo.list_orders(), repo.list_couriers(), graph(), req.events, req.start_time, window)
        return {
            "history": result.history,
            "at_risk": result.at_risk,
            "fingerprint": result.fingerprint(),
            "orders": {k: v.to_dict() for k, v in result.orders.items()},
        }

    return app
