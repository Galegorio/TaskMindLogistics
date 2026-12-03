"""Missão 4 - Distribuição de pedidos entre entregadores (heurística gulosa).

Decisões e limitações (também no README):
* Os pedidos são processados na ordem de ``rank_orders`` (urgentes primeiro). Para cada pedido escolhemos o
  entregador que minimiza, nesta ordem: (1) perder o prazo (0/1), (2) tempo de viagem, (3) ID do entregador.
  Se ninguém chega no prazo, o critério (2) passa a ser o horário de chegada, que inclui a fila de cada um.
* É GULOSA: decide pedido a pedido e nunca volta atrás. Pode, por exemplo, usar o entregador mais próximo
  em um pedido folgado e deixar um pedido seguinte sem entregador que chegue no prazo. O ótimo global é um
  problema NP-difícil (variação de VRP / atribuição com janelas de tempo); não é resolvido aqui.
* Cada entregador leva uma carga única por rodada: a soma dos pesos atribuídos (mais a carga já
  comprometida) não pode passar da capacidade. Os pedidos de um entregador são entregues em sequência:
  após cada atribuição ele "se move" para o destino e fica pronto no horário estimado de chegada.
* Quem já saiu para entrega só recebe pedidos novos depois de concluir; quem tem pedidos atribuídos, mas ainda não
  saiu, pode receber mais, com horários previstos para depois das entregas que já assumiu.
* Prazo impossível NÃO bloqueia a atribuição: o pedido é atribuído a quem chega antes e marcado
  ``late=True`` (risco sinalizado). Só fica sem atribuição se nenhum entregador for elegível.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field

from app.config import DEFAULT_URGENT_WINDOW
from app.domain.delivery import fits_capacity
from app.domain.exceptions import ValidationError
from app.domain.models import COMMITTED_STATUSES, Courier, Order, OrderStatus, with_status
from app.logging_config import log_event
from app.services.dependencies import find_blocked, index_orders
from app.services.prioritization import rank_key, rank_orders
from app.services.routing import GraphLike, RouteCache, coerce_graph

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Assignment:
    """Pedido atribuído a um entregador. ``late=True`` sinaliza risco de perder o prazo."""

    order_id: str
    courier_id: str
    departure: float
    travel_time: float
    eta: float
    late: bool
    reason: str


@dataclass(frozen=True)
class Unassigned:
    """Pedido que permaneceu sem atribuição e o motivo."""

    order_id: str
    reason: str


@dataclass(frozen=True)
class AssignmentPlan:
    """Resultado de ``assign_orders`` (não altera as entradas)."""

    assignments: tuple[Assignment, ...] = ()
    unassigned: tuple[Unassigned, ...] = ()
    blocked: dict[str, tuple[str, ...]] = field(default_factory=dict)

    @property
    def at_risk(self) -> tuple[Assignment, ...]:
        """Atribuições cujo ETA passa do prazo."""
        return tuple(a for a in self.assignments if a.late)


@dataclass
class _CourierState:
    location: str
    ready_at: float
    load: float
    capacity: float


def _follow_committed_routes(
    states: dict[str, _CourierState], orders: list[Order], cache: RouteCache, current_time: float, urgent_window: float
) -> None:
    """Avança cada entregador até o fim das entregas que ele já tem, na ordem de prioridade.

    Sem isso, um pedido novo seria previsto como se o entregador estivesse livre agora. Se alguma entrega já assumida
    não tem rota, não há previsão possível e o entregador sai do planejamento.
    """
    queued = [o for o in orders if o.status is OrderStatus.ASSIGNED]
    for o in sorted(queued, key=lambda o: rank_key(o, current_time, urgent_window)):
        st = states.get(o.assigned_to or "")
        if st is None:
            continue
        known = st.location in cache.graph and o.destination in cache.graph
        travel_time = cache.get(st.location, o.destination).total_time if known else None
        if travel_time is None:
            del states[o.assigned_to or ""]
            continue
        st.location, st.ready_at = o.destination, st.ready_at + travel_time


def assign_orders(
    orders: Iterable[Order],
    couriers: Iterable[Courier],
    graph: GraphLike,
    current_time: float,
    route_cache: RouteCache | None = None,
    urgent_window: float = DEFAULT_URGENT_WINDOW,
) -> AssignmentPlan:
    """Atribui pedidos elegíveis a entregadores ativos e disponíveis (``available_at <= current_time``).

    ``urgent_window`` (minutos) define o que é pedido urgente no ranking (padrão: ``DEFAULT_URGENT_WINDOW``).
    Complexidade: O(n log n) para ranquear + O(n * m) avaliações de rota (n pedidos, m entregadores),
    cada uma com Dijkstra memoizado por (origem, destino).
    """
    g = coerce_graph(graph)
    cache = route_cache or RouteCache(g)
    olist = list(orders)
    index_orders(olist)
    ranked = rank_orders(olist, current_time, urgent_window)
    blocked = find_blocked(olist)

    on_the_road = {o.assigned_to for o in olist if o.status is OrderStatus.IN_TRANSIT}
    committed: dict[str, float] = defaultdict(float)
    for o in olist:
        if o.status in COMMITTED_STATUSES and o.assigned_to:
            committed[o.assigned_to] += o.weight

    states: dict[str, _CourierState] = {}
    seen: set[str] = set()
    for c in couriers:
        if c.id in seen:
            raise ValidationError(f"ID de entregador duplicado: {c.id!r}")
        seen.add(c.id)
        if c.active and c.available_at <= current_time and c.id not in on_the_road:
            states[c.id] = _CourierState(c.location, current_time, committed[c.id], c.capacity)
    _follow_committed_routes(states, olist, cache, current_time, urgent_window)
    courier_ids = sorted(states)

    assignments: list[Assignment] = []
    unassigned: list[Unassigned] = []
    for order in ranked:
        if order.destination not in g:
            unassigned.append(Unassigned(order.id, f"destino {order.destination!r} não existe no mapa"))
            continue
        if not courier_ids:
            unassigned.append(Unassigned(order.id, "nenhum entregador ativo e disponível"))
            continue

        no_capacity = no_route = 0
        best: tuple[tuple, str, float, float, bool] | None = None
        candidates = 0
        for cid in courier_ids:
            st = states[cid]
            if not fits_capacity(st.load, order.weight, st.capacity):
                no_capacity += 1
                continue
            if st.location not in g:
                no_route += 1
                continue
            route = cache.get(st.location, order.destination)
            travel_time = route.total_time
            if travel_time is None:  # sem rota
                no_route += 1
                continue
            candidates += 1
            eta = st.ready_at + travel_time
            late = eta > order.deadline
            key = (1 if late else 0, eta if late else travel_time, cid)
            if best is None or key < best[0]:
                best = (key, cid, travel_time, eta, late)

        if best is None:
            partes = []
            if no_capacity:
                partes.append(f"{no_capacity} sem capacidade para peso {order.weight:g}")
            if no_route:
                partes.append(f"{no_route} sem rota até {order.destination!r}")
            unassigned.append(Unassigned(order.id, "nenhum entregador elegível: " + "; ".join(partes)))
            continue

        _, cid, travel, eta, late = best
        st = states[cid]
        if late:
            motivo = (
                f"RISCO: ETA {eta:g} > prazo {order.deadline:g} (+{eta - order.deadline:g} min); "
                f"era quem chegaria antes entre {candidates} candidato(s)"
            )
        else:
            motivo = (
                f"chega no prazo (ETA {eta:g} <= {order.deadline:g}); menor viagem ({travel:g} min) "
                f"entre {candidates} candidato(s) no prazo, desempate por ID"
            )
        assignments.append(Assignment(order.id, cid, st.ready_at, travel, eta, late, motivo))
        st.location, st.ready_at, st.load = order.destination, eta, st.load + order.weight
        if late:
            log_event(
                log,
                "order_at_risk",
                level=logging.WARNING,
                order_id=order.id,
                courier_id=cid,
                eta=eta,
                deadline=order.deadline,
            )

    log_event(log, "assignment_plan", assigned=len(assignments), unassigned=len(unassigned), blocked=len(blocked))
    return AssignmentPlan(tuple(assignments), tuple(unassigned), blocked)


def apply_plan(orders: Iterable[Order], plan: AssignmentPlan) -> list[Order]:
    """Devolve NOVOS pedidos com status ASSIGNED conforme o plano (as entradas não são alteradas)."""
    by_courier = {a.order_id: a.courier_id for a in plan.assignments}
    return [with_status(o, OrderStatus.ASSIGNED, by_courier[o.id]) if o.id in by_courier else o for o in orders]
