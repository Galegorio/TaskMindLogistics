"""Cliente HTTP mínimo da TaskMindAPI (somente biblioteca padrão, sem dependência nova).

Retentativas: só em operações seguras de repetir. O ranking não grava nada na API, então é seguro; falhas de
conexão, timeout e respostas 5xx são repetidas até ``retries`` vezes. Erros 4xx nunca são repetidos.
"""

from __future__ import annotations

import http.client
import json
import logging
import time
import urllib.error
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


class TaskMindClient:
    def __init__(
        self,
        base_url: str,
        timeout: float = 5.0,
        retries: int = 2,
        backoff: float = 0.2,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.retries = max(0, retries)
        self.backoff = backoff
        self._sleep = sleep

    def health(self) -> bool:
        """``True`` se ``GET /api/health`` responde ``{"status":"ok"}``; nunca levanta."""
        try:
            return self._request("GET", "/api/health", None).get("status") == "ok"
        except (TaskMindApiUnavailableError, TaskMindApiResponseError):
            return False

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
        data = self._request("POST", "/api/prioritization/rank", request.to_json())
        try:
            response = RankResponse.from_json(data)
            response.check_against(request)
        except ValueError as exc:
            raise TaskMindApiResponseError(f"resposta fora do contrato: {exc}") from exc
        return response

    def _request(self, method: str, path: str, body: dict[str, Any] | None) -> dict[str, Any]:
        payload = None if body is None else json.dumps(body).encode("utf-8")
        last: Exception | None = None
        for attempt in range(self.retries + 1):
            if attempt:
                self._sleep(self.backoff * attempt)
                log.warning("tentativa %d de %d para %s %s", attempt + 1, self.retries + 1, method, path)
            req = urllib.request.Request(
                self.base_url + path,
                data=payload,
                method=method,
                headers={"Content-Type": "application/json", "Accept": "application/json"},
            )
            try:
                with _urlopen(req, timeout=self.timeout) as resp:
                    content = resp.read(MAX_RESPONSE_BYTES + 1)
            except urllib.error.HTTPError as exc:
                if exc.code >= 500:
                    exc.close()
                    last = TaskMindApiUnavailableError(f"{method} {path}: HTTP {exc.code}")
                    continue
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
