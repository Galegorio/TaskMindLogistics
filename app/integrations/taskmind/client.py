"""Cliente HTTP mínimo da TaskMindAPI (somente biblioteca padrão, sem dependência nova).

Retentativas: só em operações seguras de repetir. O ranking não grava nada na API, então é seguro; falhas de
conexão, timeout e respostas 5xx são repetidas até ``retries`` vezes. Erros 4xx nunca são repetidos.

Autenticação: com ``credentials`` (client credentials OAuth2), o ranking vai para ``/api/v1/prioritization/rank``
com ``Authorization: Bearer``; o token fica em cache até pouco antes de expirar. Sem credenciais, usa a rota
antiga ``/api/prioritization/rank`` (descontinuada na API).
"""

from __future__ import annotations

import http.client
import json
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

from app.integrations.taskmind.exceptions import (
    TaskMindApiRequestError,
    TaskMindApiResponseError,
    TaskMindApiUnavailableError,
)
from app.integrations.taskmind.models import RankRequest, RankResponse

log = logging.getLogger("taskmind.integration")

#: Maior resposta aceita, em bytes. Um ranking no teto do contrato (``MAX_RANK_TASKS`` ids de até 100 caracteres)
#: ocupa ~1 MB; acima disto a resposta está errada, e lê-la inteira só consumiria memória.
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
#: Do corpo de uma resposta de erro (4xx) só se guarda o começo: serve para o log, não para processamento.
MAX_ERROR_BODY_BYTES = 64 * 1024


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Não segue redirecionamentos: a API não redireciona, e segui-los levaria o pedido a um destino não configurado.

    O 3xx vira ``HTTPError`` e é tratado como resposta fora do contrato.
    """

    def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _urlopen(req: urllib.request.Request, timeout: float) -> Any:
    return _OPENER.open(req, timeout=timeout)


#: Renova o token este tanto antes de ``expires_in`` acabar, para não enviá-lo já vencido.
TOKEN_EXPIRY_MARGIN_SECONDS = 30.0
MAX_TOKEN_RESPONSE_BYTES = 64 * 1024


class ClientCredentials:
    """Token de serviço (OAuth2 client credentials) com cache; seguro entre threads."""

    def __init__(
        self,
        token_url: str,
        client_id: str,
        client_secret: str,
        timeout: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.token_url = token_url
        self.client_id = client_id
        self._secret = client_secret
        self.timeout = timeout
        self._clock = clock
        self._lock = threading.Lock()
        self._token: str | None = None
        self._expires_at = 0.0

    def __repr__(self) -> str:  # o segredo nunca vai para logs
        return f"ClientCredentials(token_url={self.token_url!r}, client_id={self.client_id!r})"

    def token(self) -> str:
        """Token válido (do cache, ou pedido ao provedor).

        :raises TaskMindApiUnavailableError: o provedor não respondeu
        :raises TaskMindApiResponseError: credenciais recusadas, ou resposta sem ``access_token``
        """
        with self._lock:
            if self._token is None or self._clock() >= self._expires_at:
                self._token, lifetime = self._fetch()
                self._expires_at = self._clock() + max(0.0, lifetime - TOKEN_EXPIRY_MARGIN_SECONDS)
            return self._token

    def invalidate(self) -> None:
        """Descarta o token em cache (a API o recusou): o próximo pedido busca outro."""
        with self._lock:
            self._token = None

    def _fetch(self) -> tuple[str, float]:
        form = urllib.parse.urlencode(
            {"grant_type": "client_credentials", "client_id": self.client_id, "client_secret": self._secret}
        ).encode("ascii")
        req = urllib.request.Request(
            self.token_url,
            data=form,
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        )
        try:
            with _urlopen(req, timeout=self.timeout) as resp:
                content = resp.read(MAX_TOKEN_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code >= 500:
                raise TaskMindApiUnavailableError(f"token: HTTP {exc.code}") from exc
            # o corpo de erro do provedor não é registrado: pode ecoar o pedido
            raise TaskMindApiResponseError(f"token recusado: HTTP {exc.code}", exc.code, "") from exc
        except (OSError, http.client.HTTPException) as exc:
            raise TaskMindApiUnavailableError(f"token: {exc}") from exc
        try:
            data = json.loads(content[:MAX_TOKEN_RESPONSE_BYTES].decode("utf-8"))
            token = data["access_token"]
            lifetime = float(data.get("expires_in", 60))
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise TaskMindApiResponseError("token: resposta fora do padrão OAuth2", None, "") from exc
        if not isinstance(token, str) or not token or lifetime != lifetime:  # NaN
            raise TaskMindApiResponseError("token: resposta fora do padrão OAuth2", None, "")
        return token, lifetime


class TaskMindClient:
    def __init__(
        self,
        base_url: str,
        timeout: float = 5.0,
        retries: int = 2,
        backoff: float = 0.2,
        sleep: Callable[[float], None] = time.sleep,
        credentials: ClientCredentials | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.retries = max(0, retries)
        self.backoff = backoff
        self._sleep = sleep
        self.credentials = credentials

    @property
    def rank_path(self) -> str:
        return "/api/v1/prioritization/rank" if self.credentials else "/api/prioritization/rank"

    def health(self) -> bool:
        """``True`` se ``GET /api/health`` responde ``{"status":"ok"}``; nunca levanta."""
        try:
            return self._request("GET", "/api/health", None).get("status") == "ok"
        except (TaskMindApiUnavailableError, TaskMindApiResponseError):
            return False

    def organization_role(self, organization_id: str, bearer: str) -> str | None:
        """Papel do dono de ``bearer`` na organização (``GET /api/v1/organizations/{id}``, com o token dele).

        :return: o papel, ou ``None`` para administrador da plataforma que não é membro
        :raises TaskMindApiResponseError: 401 (token recusado), 404 (não existe ou não é membro), resposta inválida
        :raises TaskMindApiUnavailableError: sem resposta ou 5xx
        """
        data = self._request("GET", f"/api/v1/organizations/{organization_id}", None, bearer=bearer)
        role = data.get("role")
        if role is not None and not isinstance(role, str):
            raise TaskMindApiResponseError("organização: campo 'role' inválido", None, "")
        return role

    def rank(self, request: RankRequest) -> RankResponse:
        """Ranking remoto de ``request``.

        Lotes acima de ``MAX_RANK_TASKS`` não são divididos: rankear partes separadas não preserva a ordem global
        (uma tarefa urgente do segundo lote deveria vir antes de todo o primeiro). Em vez disso, levanta
        ``TaskMindApiRequestError`` sem chamar a API, e quem chama segue com o ranking local.

        :raises TaskMindApiRequestError: o pedido não cabe no contrato (não é enviado)
        :raises TaskMindApiResponseError: 4xx, ou resposta que não corresponde ao pedido
        :raises TaskMindApiUnavailableError: sem resposta ou 5xx após as tentativas
        """
        try:
            request.validate()
        except ValueError as exc:
            raise TaskMindApiRequestError(f"pedido fora do contrato, não enviado: {exc}") from exc
        data = self._request("POST", self.rank_path, request.to_json(), authenticated=True)
        try:
            response = RankResponse.from_json(data)
            response.check_against(request)
        except ValueError as exc:
            raise TaskMindApiResponseError(f"resposta fora do contrato: {exc}") from exc
        return response

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None,
        authenticated: bool = False,
        bearer: str | None = None,
    ) -> dict[str, Any]:
        payload = None if body is None else json.dumps(body).encode("utf-8")
        last: Exception | None = None
        for attempt in range(self.retries + 1):
            if attempt:
                self._sleep(self.backoff * attempt)
                log.warning("tentativa %d de %d para %s %s", attempt + 1, self.retries + 1, method, path)
            headers = {"Content-Type": "application/json", "Accept": "application/json"}
            if bearer is not None:  # token de outra pessoa, repassado: nunca o da conta de serviço
                headers["Authorization"] = "Bearer " + bearer
            elif authenticated and self.credentials is not None:
                headers["Authorization"] = "Bearer " + self.credentials.token()
            req = urllib.request.Request(self.base_url + path, data=payload, method=method, headers=headers)
            try:
                with _urlopen(req, timeout=self.timeout) as resp:
                    content = resp.read(MAX_RESPONSE_BYTES + 1)
            except urllib.error.HTTPError as exc:
                if exc.code >= 500:
                    exc.close()
                    last = TaskMindApiUnavailableError(f"{method} {path}: HTTP {exc.code}")
                    continue
                if exc.code == 401 and authenticated and self.credentials is not None:
                    self.credentials.invalidate()  # vencido ou revogado: o próximo pedido busca outro
                try:
                    text = exc.read(MAX_ERROR_BODY_BYTES).decode("utf-8", "replace")
                except (OSError, http.client.HTTPException):  # corpo cortado: o status já diz o que importa
                    text = ""
                raise TaskMindApiResponseError(f"{method} {path}: HTTP {exc.code}", exc.code, text) from exc
            except (OSError, http.client.HTTPException) as exc:  # URLError e timeouts são OSError
                last = TaskMindApiUnavailableError(f"{method} {path}: {exc}")
                last.__cause__ = exc
                continue
            if len(content) > MAX_RESPONSE_BYTES:
                raise TaskMindApiResponseError(
                    f"{method} {path}: resposta maior que {MAX_RESPONSE_BYTES} bytes", None, ""
                )
            try:
                raw = content.decode("utf-8")
            except UnicodeDecodeError as exc:
                # a API sempre responde UTF-8; outra codificação é quebra de contrato, não falha transitória
                raise TaskMindApiResponseError(
                    f"{method} {path}: resposta não é UTF-8 válido", None, content[:200].decode("utf-8", "replace")
                ) from exc
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise TaskMindApiResponseError(f"{method} {path}: resposta não é JSON válido", None, raw) from exc
            if not isinstance(parsed, dict):
                raise TaskMindApiResponseError(f"{method} {path}: esperado objeto JSON", None, raw)
            return parsed
        assert last is not None
        raise last
