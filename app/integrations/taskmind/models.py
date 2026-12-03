"""Contratos da TaskMindAPI usados pelo Logistics (``POST /api/prioritization/rank``).

Os limites abaixo espelham os da API (``RankRequest.MAX_TASKS`` e ``RankItem.MAX_ID_LENGTH`` no Java): o cliente
os confere antes de enviar, para não gastar uma chamada que a API recusaria.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

MAX_RANK_TASKS = 10_000
"""Máximo de tarefas por chamada ao ranking (o mesmo da API)."""

MAX_ID_LENGTH = 100
"""Tamanho máximo do id de uma tarefa enviada ao ranking (o mesmo da API)."""

STRATEGIES = ("BASIC", "DEADLINE", "CONTEXTUAL")

_CLOSED = ("COMPLETED", "CANCELLED", "BLOCKED")


def parse_instant(text: str) -> datetime:
    """Instante ISO-8601 com fuso (``Z`` ou ``+hh:mm``); ``ValueError`` se inválido ou sem fuso."""
    if not isinstance(text, str):
        raise ValueError("instante deve ser texto ISO-8601")
    moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        raise ValueError(f"instante sem fuso: {text!r}")
    return moment


@dataclass(frozen=True)
class RankTask:
    """Uma tarefa enviada ao ranking. ``id`` é o ID do pedido (texto)."""

    id: str
    priority: int
    created_at: str
    due_at: Optional[str] = None
    status: str = "PENDING"
    blocked: bool = False

    @property
    def eligible(self) -> bool:
        """A API só devolve tarefas abertas e desbloqueadas."""
        return self.status not in _CLOSED and not self.blocked

    def to_json(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "id": self.id,
            "priority": self.priority,
            "createdAt": self.created_at,
            "status": self.status,
            "blocked": self.blocked,
        }
        if self.due_at is not None:
            body["dueAt"] = self.due_at
        return body


@dataclass(frozen=True)
class RankRequest:
    strategy: str
    now: str
    urgent_window_minutes: float
    tasks: tuple[RankTask, ...]

    def validate(self) -> None:
        """Confere os limites do contrato antes do envio; ``ValueError`` com o motivo."""
        if self.strategy not in STRATEGIES:
            raise ValueError(f"estratégia desconhecida: {self.strategy!r}")
        if len(self.tasks) > MAX_RANK_TASKS:
            raise ValueError(f"{len(self.tasks)} tarefas excedem o limite de {MAX_RANK_TASKS} por chamada")
        for task in self.tasks:
            if not task.id or len(task.id) > MAX_ID_LENGTH:
                raise ValueError(f"id vazio ou com mais de {MAX_ID_LENGTH} caracteres: {task.id[:20]!r}...")

    def to_json(self) -> dict[str, Any]:
        return {
            "strategy": self.strategy,
            "now": self.now,
            "urgentWindowMinutes": self.urgent_window_minutes,
            "tasks": [t.to_json() for t in self.tasks],
        }


@dataclass(frozen=True)
class RankResponse:
    strategy: str
    now: str
    ranked: tuple[str, ...]

    @classmethod
    def from_json(cls, data: Any) -> "RankResponse":
        """Valida a forma do corpo recebido; ``ValueError`` se estiver fora do contrato."""
        if not isinstance(data, dict):
            raise ValueError("corpo deve ser um objeto JSON")
        strategy = data.get("strategy")
        if strategy not in STRATEGIES:
            raise ValueError(f"campo 'strategy' inválido: {strategy!r}")
        now = data.get("now")
        if not isinstance(now, str):
            raise ValueError(f"campo 'now' deve ser texto ISO-8601: {now!r}")
        try:
            parse_instant(now)
        except ValueError as exc:
            raise ValueError(f"campo 'now' não é um instante ISO-8601 com fuso: {now!r}") from exc
        ranked = data.get("ranked")
        if not isinstance(ranked, list) or not all(isinstance(x, str) for x in ranked):
            raise ValueError("campo 'ranked' deve ser uma lista de textos")
        if len(set(ranked)) != len(ranked):
            raise ValueError("campo 'ranked' tem ids repetidos")
        return cls(strategy=strategy, now=now, ranked=tuple(ranked))

    def check_against(self, request: RankRequest) -> None:
        """Confere a resposta contra o pedido; ``ValueError`` se não for a resposta *deste* pedido.

        A API ecoa a estratégia e o instante usados e devolve exatamente as tarefas elegíveis enviadas (abertas e
        desbloqueadas), só que ordenadas. Qualquer outra coisa é quebra de contrato.
        """
        if self.strategy != request.strategy:
            raise ValueError(f"estratégia {self.strategy!r} difere da pedida ({request.strategy!r})")
        if parse_instant(self.now) != parse_instant(request.now):
            raise ValueError(f"instante {self.now!r} difere do enviado ({request.now!r})")
        expected = {t.id for t in request.tasks if t.eligible}
        got = set(self.ranked)
        if got != expected:
            unknown = sorted(got - expected)[:5]
            missing = sorted(expected - got)[:5]
            raise ValueError(
                f"ids devolvidos não batem com os elegíveis enviados: inesperados={unknown} ausentes={missing}"
            )
