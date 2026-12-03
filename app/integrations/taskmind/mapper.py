"""Pedido do Logistics -> tarefa da API, e de volta.

O Logistics mede tempo em minutos; a API usa instantes. ``epoch`` é o instante que corresponde ao minuto 0
(``TASKMIND_API_EPOCH``). Só pedidos candidatos ao ranking (``pending``/``blocked``) são enviados; pedidos
atribuídos, em trânsito, entregues e cancelados não entram na fila local e, por isso, também não vão à API.
Um pedido com dependência não entregue é enviado com ``blocked=true``.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta, timezone

from app.domain.models import Order, OrderStatus
from app.integrations.taskmind.exceptions import TaskMindApiRequestError
from app.integrations.taskmind.models import RankRequest, RankTask
from app.services.dependencies import index_orders, unsatisfied_dependencies

_CANDIDATES = (OrderStatus.PENDING, OrderStatus.BLOCKED)


def parse_epoch(epoch: str) -> datetime:
    return datetime.fromisoformat(epoch.replace("Z", "+00:00")).astimezone(timezone.utc)


def to_instant(epoch: str, minutes: float) -> str:
    """``epoch + minutes`` no formato ISO-8601 em UTC, com microssegundos só se necessário.

    :raises TaskMindApiRequestError: ``minutes`` não finito, ou o instante cairia fora do intervalo do ``datetime``
        (anos 1 a 9999); o pedido não pode ser montado e o Logistics segue com o ranking local
    """
    if isinstance(minutes, bool) or not isinstance(minutes, (int, float)) or not math.isfinite(minutes):
        raise TaskMindApiRequestError(f"minutos inválidos para converter em instante: {minutes!r}")
    try:
        moment = parse_epoch(epoch) + timedelta(minutes=minutes)
    except OverflowError as exc:
        raise TaskMindApiRequestError(
            f"{minutes} minutos a partir de {epoch} saem do intervalo de datas suportado"
        ) from exc
    fmt = "%Y-%m-%dT%H:%M:%S.%fZ" if moment.microsecond else "%Y-%m-%dT%H:%M:%SZ"
    return moment.strftime(fmt)


def build_rank_request(
    orders: Iterable[Order], current_time: float, urgent_window: float, epoch: str, strategy: str = "CONTEXTUAL"
) -> RankRequest:
    olist = list(orders)
    by_id = index_orders(olist)
    tasks = tuple(
        RankTask(
            id=o.id,
            priority=o.priority,
            created_at=to_instant(epoch, o.created_at),
            due_at=to_instant(epoch, o.deadline),
            status="PENDING",
            blocked=bool(unsatisfied_dependencies(o, by_id)),
        )
        for o in olist
        if o.status in _CANDIDATES
    )
    return RankRequest(
        strategy=strategy, now=to_instant(epoch, current_time), urgent_window_minutes=urgent_window, tasks=tasks
    )


def ranked_orders(ranked_ids: Sequence[str], orders: Iterable[Order]) -> list[Order]:
    """IDs devolvidos pela API -> pedidos. IDs desconhecidos são ignorados (a API só devolve o que recebeu)."""
    by_id = {o.id: o for o in orders}
    return [by_id[i] for i in ranked_ids if i in by_id]
