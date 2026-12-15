"""Modo experimental: calcula o ranking local e o da API, compara e registra as diferenças.

O ranking **devolvido é sempre o local**. A API só é consultada para comparação; se falhar, o Logistics segue
com o ranking local (fallback) e o erro é registrado.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass

from app.config import Settings
from app.domain.models import Order
from app.integrations.taskmind.client import ClientCredentials, TaskMindClient
from app.integrations.taskmind.exceptions import TaskMindApiError
from app.integrations.taskmind.mapper import build_rank_request
from app.services.prioritization import rank_orders

log = logging.getLogger("taskmind.integration")


@dataclass(frozen=True)
class RankComparison:
    local: tuple[str, ...]
    remote: tuple[str, ...]

    @property
    def equal(self) -> bool:
        return self.local == self.remote

    @property
    def only_local(self) -> tuple[str, ...]:
        remote = set(self.remote)  # construído uma vez: O(n) em vez de O(n²)
        return tuple(i for i in self.local if i not in remote)

    @property
    def only_remote(self) -> tuple[str, ...]:
        local = set(self.local)
        return tuple(i for i in self.remote if i not in local)

    @property
    def first_divergence(self) -> int | None:
        """Posição (a partir de 0) da primeira diferença, ou ``None`` se iguais."""
        for pos, (a, b) in enumerate(zip(self.local, self.remote, strict=False)):
            if a != b:
                return pos
        if len(self.local) != len(self.remote):
            return min(len(self.local), len(self.remote))
        return None

    def describe(self) -> str:
        if self.equal:
            return f"rankings idênticos ({len(self.local)} pedidos)"
        return (
            f"rankings divergem na posição {self.first_divergence}: local={list(self.local)} "
            f"api={list(self.remote)} só_local={list(self.only_local)} só_api={list(self.only_remote)}"
        )


def compare(local_ids: Sequence[str], remote_ids: Sequence[str]) -> RankComparison:
    return RankComparison(tuple(local_ids), tuple(remote_ids))


def experimental_rank(
    orders: Sequence[Order], current_time: float, settings: Settings, client: TaskMindClient | None = None
) -> tuple[list[Order], RankComparison | None]:
    """Devolve ``(ranking_local, comparação)``; a comparação é ``None`` se a integração está desligada ou falhou."""
    local = rank_orders(orders, current_time, settings.urgent_window_minutes)
    if not settings.taskmind_api_enabled:
        return local, None
    # é só uma comparação: sem repetir, a espera máxima é um tempo limite
    if client is None:
        credentials = None
        if settings.taskmind_api_auth_enabled:
            credentials = ClientCredentials(
                settings.taskmind_api_token_url,
                settings.taskmind_api_client_id,
                settings.taskmind_api_client_secret,
                timeout=settings.taskmind_api_timeout,
            )
        client = TaskMindClient(
            settings.taskmind_api_url, settings.taskmind_api_timeout, retries=0, credentials=credentials
        )
    try:
        request = build_rank_request(orders, current_time, settings.urgent_window_minutes, settings.taskmind_api_epoch)
        remote = client.rank(request)
    except TaskMindApiError as exc:
        log.warning("TaskMindAPI indisponível ou fora do contrato; usando só o ranking local: %s", exc)
        return local, None
    result = compare([o.id for o in local], remote.ranked)
    (log.info if result.equal else log.warning)("comparação de ranking: %s", result.describe())
    return local, result
