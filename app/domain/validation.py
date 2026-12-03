"""Validações numéricas compartilhadas (relógio da simulação, janela de urgência, horários de eventos)."""

from __future__ import annotations

import math
from typing import Any

from app.domain.exceptions import ValidationError


def is_finite_number(value: Any) -> bool:
    """int/float finito (nunca bool). Inteiro grande demais para virar float conta como não finito."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def is_valid_unicode(text: str) -> bool:
    """Falso se houver substitutos soltos (ex.: ``"\\ud800"`` em JSON), que não podem ser gravados nem respondidos."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def ensure_finite_number(value: Any, name: str, minimum: float | None = None) -> float:
    """Garante número finito (int/float, nunca bool/NaN/inf) e, opcionalmente, ``>= minimum``.

    Sem isso, ``NaN`` faz toda comparação ser falsa e a ordenação deixa de ser determinística, e ``None``/texto
    estouram ``TypeError`` no meio de um cálculo.
    """
    if not is_finite_number(value) or (minimum is not None and value < minimum):
        regra = "número finito" + (f" >= {minimum:g}" if minimum is not None else "")
        raise ValidationError(f"{name} deve ser {regra} (recebido {value!r})")
    return value
