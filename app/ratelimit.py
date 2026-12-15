"""Limite de requisições por cliente: um balde de fichas por usuário (``sub`` do token) ou, sem token, por IP.

Cada requisição gasta uma ficha; o balde enche ``refill_per_second`` fichas por segundo até ``capacity``. O estado é
do processo: o Logistics roda num processo só (SQLite). Atrás de um proxy, o IP é o do proxy, a menos que o Uvicorn
rode com ``--proxy-headers`` e ``--forwarded-allow-ips`` apontando para ele.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable

#: Acima disto, baldes cheios (clientes inativos) são descartados, para a memória não crescer sem limite.
MAX_TRACKED_CLIENTS = 100_000


class RateLimiter:
    def __init__(self, capacity: int, refill_per_second: float, clock: Callable[[], float] = time.monotonic) -> None:
        if capacity < 1 or not refill_per_second > 0:
            raise ValueError("capacity >= 1 e refill_per_second > 0")
        self.capacity = float(capacity)
        self.refill = refill_per_second
        self._clock = clock
        self._lock = threading.Lock()
        self._buckets: dict[str, tuple[float, float]] = {}  # cliente -> (fichas, atualizado em)

    def take(self, key: str) -> float:
        """Gasta uma ficha. :return: 0 se havia; senão, quantos segundos até a próxima"""
        now = self._clock()
        with self._lock:
            if len(self._buckets) >= MAX_TRACKED_CLIENTS:
                self._buckets = {k: v for k, v in self._buckets.items() if self._level(v, now) < self.capacity}
            tokens = self._level(self._buckets.get(key, (self.capacity, now)), now)
            if tokens >= 1:
                self._buckets[key] = (tokens - 1, now)
                return 0.0
            self._buckets[key] = (tokens, now)
            return (1 - tokens) / self.refill

    def _level(self, bucket: tuple[float, float], now: float) -> float:
        tokens, updated = bucket
        return min(self.capacity, tokens + max(0.0, now - updated) * self.refill)

    def tracked_clients(self) -> int:
        return len(self._buckets)


def retry_after(wait_seconds: float) -> int:
    """Segundos inteiros para o cabeçalho ``Retry-After`` (no mínimo 1)."""
    return max(1, math.ceil(wait_seconds))
