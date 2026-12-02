"""Configuração carregada de variáveis de ambiente (nada de constantes espalhadas pelo código)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional

from app.domain.exceptions import ConfigurationError, ValidationError
from app.domain.validation import ensure_finite_number

DEFAULT_URGENT_WINDOW = 30.0  # minutos até o prazo para um pedido ser "urgente"
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}
_ROOT = Path(__file__).resolve().parent.parent


def _parse_bool(name: str, raw: str) -> bool:
    value = raw.strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise ConfigurationError(f"{name} inválida: {raw!r} (use 1/0, true/false, yes/no ou on/off)")


def _parse_log_level(name: str, raw: str) -> str:
    level = raw.strip().upper()
    if level not in LOG_LEVELS:
        raise ConfigurationError(f"{name} inválida: {raw!r} (válidos: {', '.join(LOG_LEVELS)})")
    return level


def _parse_window(name: str, raw: object) -> float:
    if isinstance(raw, bool):
        raise ConfigurationError(f"{name} inválida: {raw!r} (esperado número finito >= 0, em minutos)")
    try:
        return float(ensure_finite_number(float(raw), name, minimum=0))  # type: ignore[arg-type]
    except (TypeError, ValueError, ValidationError) as exc:
        raise ConfigurationError(f"{name} inválida: {raw!r} (esperado número finito >= 0, em minutos)") from exc


@dataclass(frozen=True)
class Settings:
    """Configurações da aplicação (validadas na criação).

    Variáveis de ambiente: TASKMIND_DB_PATH, TASKMIND_DATA_DIR, TASKMIND_LOG_LEVEL,
    TASKMIND_LOG_JSON (0/1) e TASKMIND_URGENT_WINDOW (minutos). Valores inválidos levantam
    ``ConfigurationError`` citando a variável.
    """

    db_path: Path
    data_dir: Path
    log_level: str
    log_json: bool
    urgent_window_minutes: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "log_level", _parse_log_level("log_level", str(self.log_level)))
        object.__setattr__(self, "urgent_window_minutes", _parse_window("urgent_window_minutes", self.urgent_window_minutes))
        if not isinstance(self.log_json, bool):
            raise ConfigurationError(f"log_json deve ser booleano (recebido {self.log_json!r})")

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "Settings":
        """Lê as configurações do ambiente (ou de um mapeamento passado, útil em testes)."""
        env = os.environ if env is None else env
        return cls(
            db_path=Path(env.get("TASKMIND_DB_PATH", _ROOT / "taskmind.db")),
            data_dir=Path(env.get("TASKMIND_DATA_DIR", _ROOT / "data")),
            log_level=_parse_log_level("TASKMIND_LOG_LEVEL", env.get("TASKMIND_LOG_LEVEL", "INFO")),
            log_json=_parse_bool("TASKMIND_LOG_JSON", env.get("TASKMIND_LOG_JSON", "1")),
            urgent_window_minutes=_parse_window("TASKMIND_URGENT_WINDOW", env.get("TASKMIND_URGENT_WINDOW", DEFAULT_URGENT_WINDOW)),
        )
