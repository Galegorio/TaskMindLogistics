"""Integração opcional com a TaskMindAPI (ranking genérico). Desligada por padrão: ``TASKMIND_API_ENABLED=0``."""
from app.integrations.taskmind.client import TaskMindClient
from app.integrations.taskmind.comparison import RankComparison, compare, experimental_rank
from app.integrations.taskmind.exceptions import (
                                                  TaskMindApiError,
                                                  TaskMindApiRequestError,
                                                  TaskMindApiResponseError,
                                                  TaskMindApiUnavailableError,
)

__all__ = ["TaskMindClient", "RankComparison", "compare", "experimental_rank", "TaskMindApiError",
           "TaskMindApiRequestError", "TaskMindApiResponseError", "TaskMindApiUnavailableError"]
