"""Falhas de comunicação com a TaskMindAPI."""

from __future__ import annotations

from typing import Optional

from app.domain.exceptions import TaskMindError


class TaskMindApiError(TaskMindError):
    """Base das falhas da integração com a TaskMindAPI."""


class TaskMindApiUnavailableError(TaskMindApiError):
    """A API não respondeu (conexão recusada, timeout, DNS) ou respondeu 5xx, mesmo após as tentativas."""


class TaskMindApiRequestError(TaskMindApiError):
    """O pedido não cabe no contrato da API e nem chega a ser enviado.

    Exemplos: lote acima de ``MAX_RANK_TASKS``, id longo demais, instante fora do intervalo do ``datetime``.
    """


class TaskMindApiResponseError(TaskMindApiError):
    """A API respondeu, mas com erro do cliente (4xx) ou com um corpo fora do contrato."""

    def __init__(self, message: str, status: Optional[int] = None, body: Optional[str] = None):
        self.status = status
        self.body = body
        super().__init__(message)
