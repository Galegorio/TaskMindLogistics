"""Regras de saída e conclusão de entregas.

Funções puras, usadas tanto pela operação real (``OrderRepository``) quanto pela simulação: recebem o estado atual e
devolvem o novo, sem gravar nada. Quem chama decide onde guardar o resultado.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from dataclasses import replace

from app.domain.exceptions import CourierUnavailableError, OrderBlockedError, UnknownCourierError
from app.domain.models import Courier, Order, OrderStatus, with_status


def start_delivery(order: Order, courier: Courier | None, pending_dependencies: Sequence[str] = ()) -> Order:
    """``assigned -> in_transit``. Exige entregador cadastrado e ativo e todas as dependências entregues."""
    started = with_status(order, OrderStatus.IN_TRANSIT)
    if courier is None:
        raise UnknownCourierError(f"entregador {order.assigned_to!r} não existe")
    if not courier.active:
        raise CourierUnavailableError(f"entregador {courier.id!r} está inativo")
    if pending_dependencies:
        raise OrderBlockedError(f"pedido {order.id!r} bloqueado: dependências não entregues {[*pending_dependencies]}")
    return started


def complete_delivery(order: Order, courier: Courier | None, at: float) -> tuple[Order, Courier | None]:
    """``in_transit -> delivered``. O entregador (se ainda cadastrado) passa a estar no destino, livre desde ``at``."""
    delivered = with_status(order, OrderStatus.DELIVERED)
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
