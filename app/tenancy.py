"""Organizações no Logistics: dados separados por organização e papéis vindos da TaskMind API.

As rotas ``/organizations/{uuid}/...`` (só com a autenticação ligada) repetem as rotas da API REST dentro de uma
organização. Cada organização tem o próprio arquivo SQLite (``<pasta do banco>/tenants/<uuid>.db``): pedidos,
entregadores, chaves de idempotência e auditoria de uma não aparecem para a outra, nem por um erro de consulta.

Quem participa de cada organização, e com que papel, é a TaskMind API quem diz (``GET /api/v1/organizations/{id}``
com o token do próprio usuário). A resposta fica em cache por ``MEMBERSHIP_CACHE_SECONDS``: um membro removido
ainda opera por até esse tempo.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable
from contextvars import ContextVar
from enum import Enum
from pathlib import Path

from app.domain.exceptions import (
    ForbiddenError,
    MembershipUnavailableError,
    UnauthorizedError,
    UnknownOrganizationError,
)
from app.integrations.taskmind.client import TaskMindClient
from app.integrations.taskmind.exceptions import TaskMindApiResponseError, TaskMindApiUnavailableError
from app.repositories.orders import OrderRepository

MEMBERSHIP_CACHE_SECONDS = 30.0
MAX_CACHED_MEMBERSHIPS = 10_000


class Permission(Enum):
    READ = "ler pedidos, entregadores, auditoria e simulações"
    ORDER_WRITE = "cadastrar, cancelar e devolver pedidos"
    DISPATCH = "gerir entregadores, atribuir e confirmar planos"
    DELIVERY = "registrar saída e entrega"


_ALL = frozenset(Permission)
#: Papéis da TaskMind API (OrganizationRole) e o que cada um pode no Logistics. ``PLATFORM_ADMIN``: administrador da
#: plataforma que não é membro (a API responde sem papel).
ROLE_PERMISSIONS: dict[str, frozenset[Permission]] = {
    "OWNER": _ALL,
    "ADMIN": _ALL,
    "MANAGER": _ALL,
    "PLATFORM_ADMIN": _ALL,
    "MEMBER": frozenset({Permission.READ, Permission.ORDER_WRITE}),
    "COURIER": frozenset({Permission.READ, Permission.DELIVERY}),
    "VIEWER": frozenset({Permission.READ}),
}

#: Papel na organização da requisição; ``None`` nas rotas sem organização.
current_role: ContextVar[str | None] = ContextVar("current_role", default=None)
#: Banco da organização da requisição; ``None`` nas rotas sem organização (banco padrão).
current_repository: ContextVar[OrderRepository | None] = ContextVar("current_repository", default=None)


def parse_organization(raw: str) -> uuid.UUID:
    """UUID da organização; texto inválido é tratado como organização inexistente (404)."""
    try:
        return uuid.UUID(raw)
    except ValueError as exc:
        raise UnknownOrganizationError(f"organização {raw!r} não encontrada") from exc


def check(permission: Permission) -> None:
    """Confere a permissão na organização da requisição; nas rotas sem organização não faz nada.

    :raises ForbiddenError: o papel não permite
    """
    role = current_role.get()
    if role is not None and permission not in ROLE_PERMISSIONS[role]:
        raise ForbiddenError(f"o papel {role} não permite {permission.value}")


class TenantRepositories:
    """Um ``OrderRepository`` por organização, criado no primeiro acesso."""

    def __init__(self, default_db: Path, retention_days: int) -> None:
        self.directory = default_db.parent / "tenants"
        self._retention = retention_days
        self._lock = threading.Lock()
        self._repos: dict[uuid.UUID, OrderRepository] = {}

    def get(self, organization: uuid.UUID) -> OrderRepository:
        with self._lock:
            repo = self._repos.get(organization)
            if repo is None:
                self.directory.mkdir(parents=True, exist_ok=True)
                # o nome vem do UUID já validado: não há como escapar da pasta
                repo = OrderRepository(self.directory / f"{organization}.db", self._retention)
                self._repos[organization] = repo
            return repo


class Memberships:
    """Papel de um usuário numa organização, segundo a TaskMind API, com cache curto."""

    def __init__(
        self,
        client: TaskMindClient,
        ttl: float = MEMBERSHIP_CACHE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client
        self._ttl = ttl
        self._clock = clock
        self._lock = threading.Lock()
        self._cache: dict[tuple[str, uuid.UUID], tuple[str, float]] = {}

    def role(self, subject: str, token: str, organization: uuid.UUID) -> str:
        """Papel do usuário (``OWNER``, ``MEMBER``... ou ``PLATFORM_ADMIN``).

        :raises UnknownOrganizationError: a organização não existe ou o usuário não participa dela (404)
        :raises UnauthorizedError: a TaskMind API recusou o token (falta a audiência ``taskmind-api``?)
        :raises MembershipUnavailableError: a TaskMind API não respondeu (503)
        """
        key = (subject, organization)
        now = self._clock()
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None and cached[1] > now:
                return cached[0]
        try:
            role = self._client.organization_role(str(organization), token) or "PLATFORM_ADMIN"
        except TaskMindApiResponseError as exc:
            if exc.status in (403, 404):
                raise UnknownOrganizationError(f"organização {organization} não encontrada") from exc
            if exc.status == 401:
                raise UnauthorizedError(
                    "a TaskMind API recusou o token (ele precisa da audiência taskmind-api)"
                ) from exc
            raise MembershipUnavailableError("não foi possível conferir a organização agora; tente de novo") from exc
        except TaskMindApiUnavailableError as exc:
            raise MembershipUnavailableError("não foi possível conferir a organização agora; tente de novo") from exc
        if role not in ROLE_PERMISSIONS:
            raise ForbiddenError(f"papel {role!r} desconhecido no Logistics")
        with self._lock:
            if len(self._cache) >= MAX_CACHED_MEMBERSHIPS:
                self._cache = {k: v for k, v in self._cache.items() if v[1] > now}
                if len(self._cache) >= MAX_CACHED_MEMBERSHIPS:
                    self._cache.clear()
            self._cache[key] = (role, now + self._ttl)
        return role
