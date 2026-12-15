"""Configuração carregada de variáveis de ambiente (nada de constantes espalhadas pelo código)."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from app.domain.exceptions import ConfigurationError, ValidationError
from app.domain.validation import ensure_finite_number

DEFAULT_URGENT_WINDOW = 30.0  # minutos até o prazo para um pedido ser "urgente"
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}
DEFAULT_RETENTION_DAYS = 90  # chaves de idempotência e tentativas repetidas/recusadas
DEFAULT_TASKMIND_API_URL = "http://localhost:8080"
DEFAULT_TASKMIND_API_TIMEOUT = 5.0  # segundos
DEFAULT_TASKMIND_API_EPOCH = "2026-01-01T00:00:00Z"  # instante que corresponde ao minuto 0 do Logistics
DEFAULT_AUTH_AUDIENCE = "taskmind-logistics"  # "aud" exigido nos tokens da API REST
DEFAULT_AUTH_WRITE_ROLE = "logistics-operator"  # papel de realm exigido para alterar dados
DEFAULT_RATE_LIMIT_CAPACITY = 120  # requisições em rajada por cliente (0 desliga o limite)
DEFAULT_RATE_LIMIT_REFILL = 20.0  # requisições por segundo, em regime, por cliente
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


def _parse_days(name: str, raw: object) -> int:
    text = str(raw).strip()
    if isinstance(raw, bool) or not (text.isascii() and text.isdigit()) or len(text) > 5:
        raise ConfigurationError(f"{name} inválida: {raw!r} (esperado número inteiro de dias, de 0 a 99999)")
    return int(text)


def _parse_path(name: str, raw: str | Path) -> Path:
    if not str(raw).strip():
        raise ConfigurationError(f"{name} inválida: caminho vazio (remova a variável para usar o padrão)")
    return Path(raw)


def _parse_url(name: str, raw: object) -> str:
    value = str(raw).strip().rstrip("/")
    try:
        url = urlsplit(value)
        valid = url.scheme in ("http", "https") and bool(url.hostname) and url.port != 0 and not re.search(r"\s", value)
    except ValueError:  # porta que não é número, IPv6 incompleto
        valid = False
    if not valid:
        raise ConfigurationError(f"{name} inválida: {raw!r} (esperado http://host:porta ou https://...)")
    return value


def _parse_timeout(name: str, raw: object) -> float:
    if isinstance(raw, bool):
        raise ConfigurationError(f"{name} inválida: {raw!r} (esperado número finito > 0, em segundos)")
    try:
        value = float(raw)  # type: ignore[arg-type]
        ensure_finite_number(value, name)
    except (TypeError, ValueError, ValidationError) as exc:
        raise ConfigurationError(f"{name} inválida: {raw!r} (esperado número finito > 0, em segundos)") from exc
    if value <= 0:
        raise ConfigurationError(f"{name} inválida: {raw!r} (esperado número finito > 0, em segundos)")
    return value


def _parse_capacity(name: str, raw: object) -> int:
    try:
        value = int(str(raw).strip())
    except ValueError as exc:
        raise ConfigurationError(f"{name} inválida: {raw!r} (esperado inteiro >= 0; 0 desliga)") from exc
    if value < 0:
        raise ConfigurationError(f"{name} inválida: {raw!r} (esperado inteiro >= 0; 0 desliga)")
    return value


def _parse_refill(name: str, raw: object) -> float:
    try:
        value = float(str(raw).strip())
    except ValueError as exc:
        raise ConfigurationError(f"{name} inválida: {raw!r} (esperado número > 0)") from exc
    if not value > 0 or value == float("inf"):
        raise ConfigurationError(f"{name} inválida: {raw!r} (esperado número > 0)")
    return value


def _parse_epoch(name: str, raw: object) -> str:
    text = str(raw).strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ConfigurationError(
            f"{name} inválida: {raw!r} (esperado instante ISO-8601 com fuso, ex.: {DEFAULT_TASKMIND_API_EPOCH})"
        ) from exc
    if parsed.tzinfo is None:
        raise ConfigurationError(f"{name} inválida: {raw!r} (informe o fuso, ex.: Z ou -03:00)")
    try:
        return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except OverflowError as exc:
        raise ConfigurationError(f"{name} inválida: {raw!r} (fora do intervalo de datas)") from exc


@dataclass(frozen=True)
class Settings:
    """Configurações da aplicação (validadas na criação).

    Variáveis de ambiente: TASKMIND_DB_PATH, TASKMIND_DATA_DIR, TASKMIND_LOG_LEVEL,
    TASKMIND_LOG_JSON (0/1), TASKMIND_URGENT_WINDOW (minutos), TASKMIND_RETENTION_DAYS e TASKMIND_DOCS_ENABLED
    (0/1, documentação interativa da API; padrão desligada). Integração opcional com a TaskMindAPI:
    TASKMIND_API_ENABLED (padrão desligada), TASKMIND_API_URL, TASKMIND_API_TIMEOUT (segundos) e
    TASKMIND_API_EPOCH (instante do minuto 0); com TASKMIND_API_TOKEN_URL, TASKMIND_API_CLIENT_ID e
    TASKMIND_API_CLIENT_SECRET, a chamada vai ao /api/v1 com token (client credentials).

    Segurança da API REST: TASKMIND_AUTH_ISSUER e TASKMIND_AUTH_JWKS_URL ligam a exigência de token (JWT);
    TASKMIND_AUTH_AUDIENCE e TASKMIND_AUTH_WRITE_ROLE ajustam audiência e papel de escrita. TASKMIND_SERVER_CLOCK=1
    faz as operações reais usarem o relógio do servidor (minutos desde TASKMIND_API_EPOCH) em vez do enviado.
    TASKMIND_RATE_LIMIT_CAPACITY (rajada; 0 desliga) e TASKMIND_RATE_LIMIT_REFILL (por segundo) limitam as requisições
    de cada cliente.
    Valores inválidos levantam ``ConfigurationError`` citando a variável.
    """

    db_path: Path
    data_dir: Path
    log_level: str
    log_json: bool
    urgent_window_minutes: float
    taskmind_api_enabled: bool = False
    taskmind_api_url: str = DEFAULT_TASKMIND_API_URL
    taskmind_api_timeout: float = DEFAULT_TASKMIND_API_TIMEOUT
    taskmind_api_epoch: str = DEFAULT_TASKMIND_API_EPOCH
    retention_days: int = DEFAULT_RETENTION_DAYS
    docs_enabled: bool = False
    server_clock: bool = False
    auth_issuer: str = ""
    auth_jwks_url: str = ""
    auth_audience: str = DEFAULT_AUTH_AUDIENCE
    auth_write_role: str = DEFAULT_AUTH_WRITE_ROLE
    taskmind_api_token_url: str = ""
    taskmind_api_client_id: str = ""
    taskmind_api_client_secret: str = field(default="", repr=False)  # nunca em log nem em repr
    rate_limit_capacity: int = DEFAULT_RATE_LIMIT_CAPACITY
    rate_limit_refill: float = DEFAULT_RATE_LIMIT_REFILL

    @property
    def auth_enabled(self) -> bool:
        """A API REST exige token (JWT) em toda rota, menos ``/health`` e ``/ready``."""
        return bool(self.auth_issuer)

    @property
    def taskmind_api_auth_enabled(self) -> bool:
        """A integração pede token ao provedor (client credentials) e chama o ``/api/v1``."""
        return bool(self.taskmind_api_token_url)

    def __post_init__(self) -> None:
        object.__setattr__(self, "log_level", _parse_log_level("log_level", str(self.log_level)))
        object.__setattr__(
            self, "urgent_window_minutes", _parse_window("urgent_window_minutes", self.urgent_window_minutes)
        )
        object.__setattr__(self, "retention_days", _parse_days("retention_days", self.retention_days))
        if not isinstance(self.log_json, bool):
            raise ConfigurationError(f"log_json deve ser booleano (recebido {self.log_json!r})")
        if not isinstance(self.docs_enabled, bool):
            raise ConfigurationError(f"docs_enabled deve ser booleano (recebido {self.docs_enabled!r})")
        if not isinstance(self.taskmind_api_enabled, bool):
            raise ConfigurationError(f"taskmind_api_enabled deve ser booleano (recebido {self.taskmind_api_enabled!r})")
        object.__setattr__(self, "taskmind_api_url", _parse_url("taskmind_api_url", self.taskmind_api_url))
        object.__setattr__(
            self, "taskmind_api_timeout", _parse_timeout("taskmind_api_timeout", self.taskmind_api_timeout)
        )
        object.__setattr__(self, "taskmind_api_epoch", _parse_epoch("taskmind_api_epoch", self.taskmind_api_epoch))
        if not isinstance(self.server_clock, bool):
            raise ConfigurationError(f"server_clock deve ser booleano (recebido {self.server_clock!r})")
        if self.auth_issuer or self.auth_jwks_url:
            object.__setattr__(self, "auth_issuer", _parse_url("TASKMIND_AUTH_ISSUER", self.auth_issuer))
            object.__setattr__(self, "auth_jwks_url", _parse_url("TASKMIND_AUTH_JWKS_URL", self.auth_jwks_url))
        for name in ("auth_audience", "auth_write_role"):
            if not str(getattr(self, name)).strip():
                raise ConfigurationError(f"{name} não pode ser vazio")
        capacity = self.rate_limit_capacity
        if isinstance(capacity, bool) or not isinstance(capacity, int) or capacity < 0:
            raise ConfigurationError(f"TASKMIND_RATE_LIMIT_CAPACITY deve ser inteiro >= 0 (recebido {capacity!r})")
        try:
            refill = ensure_finite_number(self.rate_limit_refill, "TASKMIND_RATE_LIMIT_REFILL", minimum=0)
        except ValidationError as exc:
            raise ConfigurationError(str(exc)) from exc
        if capacity and not refill > 0:
            raise ConfigurationError("TASKMIND_RATE_LIMIT_REFILL deve ser maior que zero com o limite ligado")
        object.__setattr__(self, "rate_limit_refill", float(refill))
        if self.taskmind_api_token_url or self.taskmind_api_client_id or self.taskmind_api_client_secret:
            object.__setattr__(
                self, "taskmind_api_token_url", _parse_url("TASKMIND_API_TOKEN_URL", self.taskmind_api_token_url)
            )
            if not self.taskmind_api_client_id.strip() or not self.taskmind_api_client_secret:
                raise ConfigurationError(
                    "TASKMIND_API_CLIENT_ID e TASKMIND_API_CLIENT_SECRET são obrigatórias com TASKMIND_API_TOKEN_URL"
                )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        """Lê as configurações do ambiente (ou de um mapeamento passado, útil em testes)."""
        env = os.environ if env is None else env
        return cls(
            db_path=_parse_path("TASKMIND_DB_PATH", env.get("TASKMIND_DB_PATH", _ROOT / "taskmind.db")),
            data_dir=_parse_path("TASKMIND_DATA_DIR", env.get("TASKMIND_DATA_DIR", _ROOT / "data")),
            log_level=_parse_log_level("TASKMIND_LOG_LEVEL", env.get("TASKMIND_LOG_LEVEL", "INFO")),
            retention_days=_parse_days(
                "TASKMIND_RETENTION_DAYS", env.get("TASKMIND_RETENTION_DAYS", DEFAULT_RETENTION_DAYS)
            ),
            log_json=_parse_bool("TASKMIND_LOG_JSON", env.get("TASKMIND_LOG_JSON", "1")),
            urgent_window_minutes=_parse_window(
                "TASKMIND_URGENT_WINDOW", env.get("TASKMIND_URGENT_WINDOW", DEFAULT_URGENT_WINDOW)
            ),
            docs_enabled=_parse_bool("TASKMIND_DOCS_ENABLED", env.get("TASKMIND_DOCS_ENABLED", "0")),
            taskmind_api_enabled=_parse_bool("TASKMIND_API_ENABLED", env.get("TASKMIND_API_ENABLED", "0")),
            taskmind_api_url=_parse_url("TASKMIND_API_URL", env.get("TASKMIND_API_URL", DEFAULT_TASKMIND_API_URL)),
            taskmind_api_timeout=_parse_timeout(
                "TASKMIND_API_TIMEOUT", env.get("TASKMIND_API_TIMEOUT", DEFAULT_TASKMIND_API_TIMEOUT)
            ),
            taskmind_api_epoch=_parse_epoch(
                "TASKMIND_API_EPOCH", env.get("TASKMIND_API_EPOCH", DEFAULT_TASKMIND_API_EPOCH)
            ),
            server_clock=_parse_bool("TASKMIND_SERVER_CLOCK", env.get("TASKMIND_SERVER_CLOCK", "0")),
            auth_issuer=env.get("TASKMIND_AUTH_ISSUER", "").strip(),
            auth_jwks_url=env.get("TASKMIND_AUTH_JWKS_URL", "").strip(),
            auth_audience=env.get("TASKMIND_AUTH_AUDIENCE", DEFAULT_AUTH_AUDIENCE).strip(),
            auth_write_role=env.get("TASKMIND_AUTH_WRITE_ROLE", DEFAULT_AUTH_WRITE_ROLE).strip(),
            taskmind_api_token_url=env.get("TASKMIND_API_TOKEN_URL", "").strip(),
            taskmind_api_client_id=env.get("TASKMIND_API_CLIENT_ID", "").strip(),
            taskmind_api_client_secret=env.get("TASKMIND_API_CLIENT_SECRET", ""),
            rate_limit_capacity=_parse_capacity(
                "TASKMIND_RATE_LIMIT_CAPACITY", env.get("TASKMIND_RATE_LIMIT_CAPACITY", DEFAULT_RATE_LIMIT_CAPACITY)
            ),
            rate_limit_refill=_parse_refill(
                "TASKMIND_RATE_LIMIT_REFILL", env.get("TASKMIND_RATE_LIMIT_REFILL", DEFAULT_RATE_LIMIT_REFILL)
            ),
        )
