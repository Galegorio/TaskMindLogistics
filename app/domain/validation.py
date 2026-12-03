"""Validações numéricas compartilhadas (relógio da simulação, janela de urgência, horários de eventos)."""

from __future__ import annotations

import math
from typing import Any, Optional

from app.domain.exceptions import ValidationError


def ensure_finite_number(value: Any, name: str, minimum: Optional[float] = None) -> float:
    """Garante número finito (int/float, nunca bool/NaN/inf) e, opcionalmente, ``>= minimum``.

    Sem isso, ``NaN`` faz toda comparação ser falsa e a ordenação deixa de ser determinística, e ``None``/texto
    estouram ``TypeError`` no meio de um cálculo.
    """
    ok = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    if not ok or (minimum is not None and value < minimum):
        regra = "número finito" + (f" >= {minimum:g}" if minimum is not None else "")
        raise ValidationError(f"{name} deve ser {regra} (recebido {value!r})")
    return value
