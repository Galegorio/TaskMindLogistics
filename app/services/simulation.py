"""Missão 6 - Simulação orientada a eventos com replanejamento.

Modelo (simplificações documentadas no README):
* Eventos são ordenados por (time, posição original): a simulação é determinística e reproduzível.
* Cada evento tem um ``id``. Um ``id`` já processado é ignorado (idempotência: efeitos não se duplicam).
* Após cada evento APLICADO, os pedidos pendentes são replanejados com ``assign_orders`` usando somente
  entregadores ativos e ociosos (sem pedidos atribuídos/em trânsito). O primeiro pedido da fila de um entregador
  sai imediatamente (``in_transit``); os seguintes ficam ``assigned`` até a conclusão do anterior, e os horários
  previstos são recalculados a cada evento.
* Pedidos que já chegam atribuídos ficam com o entregador que têm: não são replanejados nem saem sozinhos. A saída
  deles é o evento ``ORDER_DEPARTED`` e a conclusão, ``ORDER_DELIVERED``, com as regras da operação real
  (``app.domain.delivery``).
* ``COURIER_UNAVAILABLE`` libera os pedidos ``assigned`` (que ainda não saíram) para replanejamento;
  pedidos já ``in_transit`` continuam com o entregador.
* Eventos inválidos (pedido inexistente, transição proibida...) são REGISTRADOS como ``rejected`` e não
  interrompem a simulação; eventos malformados (campos faltando) falham logo no início.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any

from app.config import DEFAULT_URGENT_WINDOW
from app.domain.delivery import complete_delivery, released_by, start_delivery
from app.domain.exceptions import (
    CourierUnavailableError,
    DuplicateOrderError,
    TaskMindError,
    UnknownCourierError,
    UnknownDependencyError,
    UnknownOrderError,
    ValidationError,
)
from app.domain.models import Courier, Order, OrderStatus, with_status
from app.domain.validation import ensure_finite_number, is_valid_unicode
from app.logging_config import log_event
from app.services.assignment import Assignment, AssignmentPlan, assign_orders
from app.services.dependencies import unsatisfied_dependencies, validate_dependencies
from app.services.routing import GraphLike, RouteCache, coerce_graph

log = logging.getLogger(__name__)

#: Teto de eventos por requisição de simulação. Cada evento aplicado replaneja a fila inteira, então o custo cresce
#: com o quadrado do número de eventos: sem teto, um único corpo ocuparia o servidor por minutos e geraria uma
#: resposta de centenas de MB. Vale só para a entrada HTTP (``SimulationRequest``); ``simulate`` não tem limite.
MAX_SIMULATION_EVENTS = 2_000


class EventType(str, Enum):
    """Tipos de evento aceitos."""

    ORDER_CREATED = "ORDER_CREATED"
    ORDER_CANCELLED = "ORDER_CANCELLED"
    ORDER_DEPARTED = "ORDER_DEPARTED"
    ORDER_DELIVERED = "ORDER_DELIVERED"
    COURIER_UNAVAILABLE = "COURIER_UNAVAILABLE"
    COURIER_AVAILABLE = "COURIER_AVAILABLE"


@dataclass(frozen=True)
class Event:
    """Evento da simulação. ``order`` só em ORDER_CREATED; ``order_id``/``courier_id`` nos demais."""

    id: str
    time: float
    type: EventType
    order: Order | None = None
    order_id: str | None = None
    courier_id: str | None = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Event:
        """Valida e constrói um evento a partir de JSON."""
        if not isinstance(data, Mapping):
            raise ValidationError(f"evento deve ser um objeto JSON (recebido {type(data).__name__})")
        eid = data.get("id")
        if not isinstance(eid, str) or not eid.strip() or not is_valid_unicode(eid):
            raise ValidationError(f"evento sem 'id' válido: {dict(data)!r}")
        t = ensure_finite_number(data.get("time"), f"evento {eid!r}: 'time'")
        try:
            etype = EventType(data.get("type"))
        except ValueError:
            validos = ", ".join(e.value for e in EventType)
            raise ValidationError(f"evento {eid!r}: tipo inválido {data.get('type')!r} (válidos: {validos})") from None
        if etype is EventType.ORDER_CREATED:
            if "order" not in data:
                raise ValidationError(f"evento {eid!r}: ORDER_CREATED exige o campo 'order'")
            return cls(eid, t, etype, order=Order.from_dict(data["order"]))
        key = "courier_id" if etype in (EventType.COURIER_UNAVAILABLE, EventType.COURIER_AVAILABLE) else "order_id"
        if not isinstance(data.get(key), str):
            raise ValidationError(f"evento {eid!r}: {etype.value} exige o campo '{key}'")
        return cls(eid, t, etype, **{key: data[key]})


@dataclass
class SimulationResult:
    """Estado final, histórico completo e plano vigente."""

    orders: dict[str, Order]
    couriers: dict[str, Courier]
    history: list[dict[str, Any]]
    plan: dict[str, Assignment]
    unassigned: dict[str, str] = field(default_factory=dict)

    @property
    def at_risk(self) -> list[str]:
        """IDs de pedidos planejados com ETA depois do prazo."""
        return sorted(oid for oid, a in self.plan.items() if a.late)

    def fingerprint(self) -> str:
        """Hash do histórico: duas execuções idênticas produzem o mesmo valor (reprodutibilidade)."""
        return hashlib.sha256(json.dumps(self.history, sort_keys=True).encode()).hexdigest()


class _Simulator:
    def __init__(
        self,
        orders: list[Order],
        couriers: list[Courier],
        graph: GraphLike,
        start_time: float,
        urgent_window: float = DEFAULT_URGENT_WINDOW,
    ):
        self.orders = {o.id: o for o in orders}
        self.couriers = {c.id: c for c in couriers}
        self.graph = coerce_graph(graph)
        self.cache = RouteCache(self.graph)
        self.plan: dict[str, Assignment] = {}
        self.unassigned: dict[str, str] = {}
        self.processed: set[str] = set()
        self.history: list[dict[str, Any]] = []
        self.time = start_time
        self.urgent_window = urgent_window

    # ------------------------------------------------------------ utilidades
    def _record(
        self,
        event_id: str,
        time: float,
        etype: str,
        outcome: str,
        detail: str,
        released: Iterable[str] = (),
        assigned: Iterable[Assignment] = (),
    ) -> None:
        self.history.append(
            {
                "seq": len(self.history) + 1,
                "event_id": event_id,
                "time": time,
                "type": etype,
                "outcome": outcome,
                "detail": detail,
                "released": list(released),
                "assigned": [
                    {"order_id": a.order_id, "courier_id": a.courier_id, "eta": a.eta, "late": a.late} for a in assigned
                ],
                "unassigned": sorted(self.unassigned),
            }
        )

    def _check_new_order(self, new: Order) -> None:
        """Validação INCREMENTAL de ``ORDER_CREATED``: O(k) em vez de O(V+E).

        Correção: o grafo existente já foi validado (sem ciclos e sem dependências inexistentes) e nenhum pedido
        existente pode depender de um ID que ainda não existia; logo o pedido novo não tem arestas de entrada e não
        consegue fechar ciclo. Só restam ID duplicado e dependências inexistentes (autodependência o ``Order`` já
        barra). ``validate_dependencies`` continua sendo a referência nos testes de equivalência.
        """
        if new.id in self.orders:
            raise DuplicateOrderError(f"ID de pedido duplicado: {new.id!r}")
        missing = [(new.id, d) for d in new.dependencies if d not in self.orders]
        if missing:
            raise UnknownDependencyError(missing)

    def _order(self, oid: str | None) -> Order:
        if oid not in self.orders:
            raise UnknownOrderError(f"pedido {oid!r} não existe")
        return self.orders[oid]

    def _courier(self, cid: str | None) -> Courier:
        if cid not in self.couriers:
            raise UnknownCourierError(f"entregador {cid!r} não existe")
        return self.couriers[cid]

    def _start(self, o: Order) -> None:
        in_transit = (x.id for x in self.orders.values() if x.status is OrderStatus.IN_TRANSIT)
        self.orders[o.id] = start_delivery(
            o,
            self.couriers.get(o.assigned_to or ""),
            self.time,
            pending_dependencies=unsatisfied_dependencies(o, self.orders),
            current_delivery=next((i for i in in_transit if self.orders[i].assigned_to == o.assigned_to), None),
        )

    def _reschedule(self, t: float) -> None:
        """Recalcula saída e ETA das filas a partir do que já aconteceu (atrasos, adiantamentos, cancelamentos)."""
        position: dict[str, tuple[str, float]] = {}
        for oid, a in self.plan.items():
            if self.orders[oid].status is OrderStatus.IN_TRANSIT:
                if t > a.eta:  # já devia ter chegado: a previsão passa a ser agora, e o prazo pode ter sido perdido
                    late = t > self.orders[oid].deadline
                    self.plan[oid] = a = replace(a, eta=t, late=late, reason=f"ainda em trânsito em t={t:g}")
                position[a.courier_id] = (self.orders[oid].destination, a.eta)
        for oid, a in self.plan.items():  # o plano guarda a sequência de cada entregador
            o = self.orders[oid]
            if o.status is not OrderStatus.ASSIGNED:
                continue
            location, ready = position.get(a.courier_id, (self.couriers[a.courier_id].location, t))
            travel = self.cache.get(location, o.destination).total_time
            if travel is None:
                continue
            eta = ready + travel
            if (a.departure, a.travel_time) != (ready, travel):
                reason = f"horário recalculado em t={t:g}: ETA {eta:g}, prazo {o.deadline:g}"
                late = eta > o.deadline
                self.plan[oid] = replace(a, departure=ready, travel_time=travel, eta=eta, late=late, reason=reason)
            position[a.courier_id] = (o.destination, eta)

    def _dispatch(self, t: float) -> None:
        """O próximo pedido da fila sai quando o entregador está de fato livre, não quando a previsão dizia."""
        self._reschedule(t)
        on_the_road = {o.assigned_to for o in self.orders.values() if o.status is OrderStatus.IN_TRANSIT}
        for oid, a in self.plan.items():
            if self.orders[oid].status is OrderStatus.ASSIGNED and a.courier_id not in on_the_road:
                self._start(self.orders[oid])
                on_the_road.add(a.courier_id)

    def replan(self, t: float) -> AssignmentPlan:
        """Reatribui pedidos pendentes a entregadores ativos e ociosos."""
        busy = {
            o.assigned_to
            for o in self.orders.values()
            if o.status in (OrderStatus.ASSIGNED, OrderStatus.IN_TRANSIT) and o.assigned_to
        }
        idle = [c for c in self.couriers.values() if c.active and c.id not in busy]
        plan = assign_orders(list(self.orders.values()), idle, self.graph, t, self.cache, self.urgent_window)
        for a in plan.assignments:
            self.orders[a.order_id] = with_status(self.orders[a.order_id], OrderStatus.ASSIGNED, a.courier_id)
            self.plan[a.order_id] = a
        self.unassigned = {u.order_id: u.reason for u in plan.unassigned}
        self._dispatch(t)
        return plan

    # ------------------------------------------------------------ eventos
    def handle(self, ev: Event) -> None:
        if ev.id in self.processed:
            self._record(
                ev.id, ev.time, ev.type.value, "duplicate_ignored", "evento já processado; nenhum efeito aplicado"
            )
            return
        self.processed.add(ev.id)
        self.time = max(self.time, ev.time)
        self._dispatch(self.time)
        try:
            detail, released = self._apply(ev)
        except TaskMindError as exc:
            log_event(log, "event_rejected", level=logging.WARNING, event_id=ev.id, error=type(exc).__name__)
            self._record(ev.id, ev.time, ev.type.value, "rejected", str(exc))
            return
        plan = self.replan(self.time)
        self._record(ev.id, ev.time, ev.type.value, "applied", detail, released, plan.assignments)

    def _apply(self, ev: Event) -> tuple[str, list[str]]:
        t = self.time
        if ev.type is EventType.ORDER_CREATED:
            new = ev.order
            assert new is not None
            if new.status is not OrderStatus.PENDING:
                raise ValidationError(f"pedido novo {new.id!r} deve nascer 'pending' (recebido {new.status.value})")
            self._check_new_order(new)
            self.orders[new.id] = new
            return f"pedido {new.id} criado", []

        if ev.type is EventType.ORDER_CANCELLED:
            o = self._order(ev.order_id)
            self.orders[o.id] = with_status(o, OrderStatus.CANCELLED)
            self.plan.pop(o.id, None)
            return f"pedido {o.id} cancelado", []

        if ev.type is EventType.ORDER_DEPARTED:
            o = self._order(ev.order_id)
            self._start(o)
            return f"pedido {o.id} saiu para entrega", []

        if ev.type is EventType.ORDER_DELIVERED:
            o = self._order(ev.order_id)
            delivered, courier = complete_delivery(o, self.couriers.get(o.assigned_to or ""), t)
            if courier is not None:
                self.couriers[courier.id] = courier
            self.orders[o.id] = delivered
            done = {oid for oid, other in self.orders.items() if other.status is OrderStatus.DELIVERED}
            unblocked = {r.id: r for r in released_by(o.id, self.orders.values(), done)}
            self.orders.update(unblocked)
            self.plan.pop(o.id, None)
            return f"pedido {o.id} entregue; {len(unblocked)} pedido(s) desbloqueado(s)", sorted(unblocked)

        c = self._courier(ev.courier_id)
        if ev.type is EventType.COURIER_UNAVAILABLE:
            if not c.active:
                raise CourierUnavailableError(f"entregador {c.id!r} já está indisponível")
            self.couriers[c.id] = replace(c, active=False)
            released: list[str] = []
            for oid in sorted(self.orders):
                o = self.orders[oid]
                if o.status is OrderStatus.ASSIGNED and o.assigned_to == c.id:
                    self.orders[oid] = with_status(o, OrderStatus.PENDING)
                    self.plan.pop(oid, None)
                    released.append(oid)
            return f"entregador {c.id} indisponível; {len(released)} pedido(s) liberado(s)", released

        if c.active:  # COURIER_AVAILABLE
            raise ValidationError(f"entregador {c.id!r} já está ativo")
        self.couriers[c.id] = replace(c, active=True, available_at=t)
        return f"entregador {c.id} disponível", []

    def result(self) -> SimulationResult:
        return SimulationResult(
            dict(self.orders), dict(self.couriers), self.history, dict(self.plan), dict(self.unassigned)
        )


def simulate(
    orders: Iterable[Order],
    couriers: Iterable[Courier],
    graph: GraphLike,
    events: Iterable[Mapping[str, Any] | Event],
    start_time: float = 0,
    urgent_window: float = DEFAULT_URGENT_WINDOW,
) -> SimulationResult:
    """Executa a simulação e devolve estado final + histórico.

    ``urgent_window`` é propagada a todos os replanejamentos. A configuração inicial é validada (ciclos/IDs inexistentes levantam erro). Mesmos dados + mesma ordem de
    eventos => mesmo histórico (veja ``SimulationResult.fingerprint``). As entradas não são alteradas.
    """
    ensure_finite_number(start_time, "start_time")
    ensure_finite_number(urgent_window, "urgent_window", minimum=0)
    olist, clist = list(orders), list(couriers)
    validate_dependencies(olist)
    ids = [c.id for c in clist]
    if len(ids) != len(set(ids)):
        raise ValidationError("IDs de entregador duplicados")
    parsed = [e if isinstance(e, Event) else Event.from_dict(e) for e in events]
    ordered = [ev for _, ev in sorted(enumerate(parsed), key=lambda p: (p[1].time, p[0]))]

    sim = _Simulator(olist, clist, graph, start_time, urgent_window)
    plan = sim.replan(start_time)
    sim._record("START", start_time, "START", "applied", "planejamento inicial", (), plan.assignments)
    for ev in ordered:
        sim.handle(ev)
    return sim.result()


@dataclass(frozen=True)
class SimulationRequest:
    """Corpo validado de uma requisição de simulação: ``{"events": [...], "start_time": 0}``."""

    events: tuple[Event, ...]
    start_time: float = 0

    @classmethod
    def from_dict(cls, data: Any) -> SimulationRequest:
        """Valida a estrutura inteira ANTES de qualquer simulação (campos desconhecidos, tipos e cada evento)."""
        if not isinstance(data, Mapping):
            raise ValidationError(f"requisição de simulação deve ser um objeto JSON (recebido {type(data).__name__})")
        desconhecidos = sorted(set(data) - {"events", "start_time"})
        if desconhecidos:
            raise ValidationError(
                f"simulação: campo(s) desconhecido(s): {', '.join(map(repr, desconhecidos))}; "
                "válidos: 'events', 'start_time'"
            )
        events = data.get("events", [])
        if not isinstance(events, list):
            raise ValidationError(f"simulação: 'events' deve ser uma lista (recebido {type(events).__name__})")
        if len(events) > MAX_SIMULATION_EVENTS:
            raise ValidationError(
                f"simulação: no máximo {MAX_SIMULATION_EVENTS} eventos por requisição (recebido {len(events)}); "
                "divida o cenário"
            )
        start = ensure_finite_number(data.get("start_time", 0), "simulação: 'start_time'")
        parsed: list[Event] = []
        for i, item in enumerate(events):
            try:
                parsed.append(Event.from_dict(item))
            except ValidationError as exc:
                raise ValidationError(f"evento #{i}: {exc}") from None
        return cls(tuple(parsed), start)
