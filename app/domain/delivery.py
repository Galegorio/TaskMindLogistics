"""Regras de saída e conclusão de entregas.

Funções puras, usadas tanto pela operação real (``OrderRepository``) quanto pela simulação: recebem o estado atual e
devolvem o novo, sem gravar nada. Quem chama decide onde guardar o resultado.
"""

from __future__ import annotations

import math
from collections.abc import Collection, Iterable, Sequence
from dataclasses import replace

from app.domain.exceptions import CourierUnavailableError, OrderBlockedError, UnknownCourierError, ValidationError
from app.domain.models import Courier, Order, OrderStatus, with_status


def fits_capacity(load: float, weight: float, capacity: float) -> bool:
    """Se ``weight`` cabe junto da carga atual, sem recusar por arredondamento (1.1 + 2.2 dá 3.3000000000000003)."""
    total = float(load) + weight
    return total <= capacity or math.isclose(total, capacity, rel_tol=1e-9)


def start_delivery(
    order: Order,
    courier: Courier | None,
    at: float,
    *,
    pending_dependencies: Sequence[str] = (),
    current_delivery: str | None = None,
    assigned_at: float | None = None,
) -> Order:
    """``assigned -> in_transit`` no minuto ``at``.

    Exige entregador cadastrado, ativo e livre (as entregas são feitas uma de cada vez: ``current_delivery`` é o pedido
    que ele já tem em trânsito), dependências entregues e horário coerente com o que já aconteceu.
    """
    started = with_status(order, OrderStatus.IN_TRANSIT)
    if courier is None:
        raise UnknownCourierError(f"entregador {order.assigned_to!r} não existe")
    if not courier.active:
        raise CourierUnavailableError(f"entregador {courier.id!r} está inativo")
    if current_delivery is not None:
        raise CourierUnavailableError(f"entregador {courier.id!r} ainda não concluiu a entrega de {current_delivery!r}")
    if at < courier.available_at:
        raise CourierUnavailableError(f"entregador {courier.id!r} só está livre a partir de {courier.available_at:g}")
    if assigned_at is not None and at < assigned_at:
        raise ValidationError(f"pedido {order.id!r}: saída ({at:g}) anterior à atribuição ({assigned_at:g})")
    if pending_dependencies:
        raise OrderBlockedError(f"pedido {order.id!r} bloqueado: dependências não entregues {[*pending_dependencies]}")
    return started


def complete_delivery(
    order: Order, courier: Courier | None, at: float, dispatched_at: float | None = None
) -> tuple[Order, Courier | None]:
    """``in_transit -> delivered``. O entregador (se ainda cadastrado) passa a estar no destino, livre desde ``at``."""
    delivered = with_status(order, OrderStatus.DELIVERED)
    if dispatched_at is not None and at < dispatched_at:
        raise ValidationError(f"pedido {order.id!r}: entrega ({at:g}) anterior à saída ({dispatched_at:g})")
    if courier is not None:
        courier = replace(courier, location=order.destination, available_at=at)
    return delivered, courier


def released_by(order_id: str, orders: Iterable[Order], delivered: Collection[str]) -> list[Order]:
    """Pedidos que a entrega de ``order_id`` desbloqueou: dependiam dele e não têm mais nada pendente.

    ``delivered`` são os IDs já entregues, incluindo ``order_id``. Quem estava gravado como ``blocked`` volta como
    ``pending``; os que já eram ``pending`` voltam iguais.
    """
    released = []
    for o in orders:
        if o.status not in (OrderStatus.PENDING, OrderStatus.BLOCKED) or order_id not in o.dependencies:
            continue
        if all(d in delivered for d in o.dependencies):
            released.append(with_status(o, OrderStatus.PENDING) if o.status is OrderStatus.BLOCKED else o)
    return released
