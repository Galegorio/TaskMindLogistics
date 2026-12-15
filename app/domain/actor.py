"""Quem faz a operação em andamento (o ``sub`` do token), para a trilha de auditoria.

Um ``ContextVar``: a autenticação o define no contexto da requisição, e o FastAPI copia esse contexto para a thread
que executa a rota. Fora de uma requisição autenticada (CLI, testes, API sem autenticação), vale ``None``.
"""

from __future__ import annotations

from contextvars import ContextVar

current_actor: ContextVar[str | None] = ContextVar("current_actor", default=None)
