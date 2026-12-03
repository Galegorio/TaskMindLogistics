"""Missão 3 - Roteamento: Dijkstra com heapq."""

from __future__ import annotations

import heapq
import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Union

from app.domain.exceptions import UnknownLocationError, ValidationError
from app.domain.models import Graph

GraphLike = Union[Graph, Mapping]


@dataclass(frozen=True)
class Route:
    """Resultado de roteamento. Sem rota: ``found=False``, ``path=()`` e ``total_time=None``."""

    origin: str
    destination: str
    path: tuple[str, ...]
    total_time: float | None
    found: bool


def coerce_graph(graph: GraphLike) -> Graph:
    """Aceita um ``Graph`` ou o dicionário JSON do mapa."""
    if isinstance(graph, Graph):
        return graph
    if isinstance(graph, Mapping):
        return Graph.from_dict(graph)
    raise ValidationError(f"mapa inválido: esperado Graph ou dict, recebido {type(graph).__name__}")


def shortest_path(graph: GraphLike, origin: str, destination: str) -> Route:
    """Rota de menor tempo entre dois locais (Dijkstra com fila de prioridade).

    - Locais desconectados -> ``Route(found=False, ...)`` (não levanta exceção).
    - Local inexistente no mapa -> ``UnknownLocationError``.
    - Pesos negativos já são rejeitados na construção do ``Graph``.
    - Para assim que o destino é retirado do heap, sem varrer o mapa inteiro.
    Complexidade: O((V+E) log V) no pior caso, usando "lazy deletion" no heap.
    """
    g = coerce_graph(graph)
    for name in (origin, destination):
        if name not in g:
            raise UnknownLocationError(f"local {name!r} não existe no mapa")
    if origin == destination:
        return Route(origin, destination, (origin,), 0, True)

    dist: dict[str, float] = {origin: 0}
    previous: dict[str, str] = {}
    settled: set[str] = set()
    heap: list[tuple[float, str]] = [(0, origin)]
    while heap:
        d, u = heapq.heappop(heap)
        if u in settled:  # entrada obsoleta (já fechada com custo menor)
            continue
        if u == destination:
            return Route(origin, destination, _rebuild(previous, origin, destination), d, True)
        settled.add(u)
        for v, w in g.neighbors(u).items():
            if v in settled:
                continue
            nd = d + w
            if nd < dist.get(v, math.inf):
                dist[v] = nd
                previous[v] = u
                heapq.heappush(heap, (nd, v))
    return Route(origin, destination, (), None, False)


def _rebuild(previous: Mapping[str, str], origin: str, destination: str) -> tuple[str, ...]:
    path = [destination]
    while path[-1] != origin:
        path.append(previous[path[-1]])
    path.reverse()
    return tuple(path)


def _single_source(g: Graph, origin: str) -> tuple[dict[str, float], dict[str, str]]:
    """Dijkstra completo a partir de ``origin``: custos e predecessores para TODOS os locais alcançáveis.

    Usa a mesma ordem de processamento do ``shortest_path``, então o caminho até qualquer destino é idêntico ao
    do cálculo ponto a ponto (o que acontece depois de um nó ser fechado não altera o seu predecessor).
    """
    dist: dict[str, float] = {origin: 0}
    previous: dict[str, str] = {}
    settled: set[str] = set()
    heap: list[tuple[float, str]] = [(0, origin)]
    while heap:
        d, u = heapq.heappop(heap)
        if u in settled:
            continue
        settled.add(u)
        for v, w in g.neighbors(u).items():
            if v in settled:
                continue
            nd = d + w
            if nd < dist.get(v, math.inf):
                dist[v] = nd
                previous[v] = u
                heapq.heappush(heap, (nd, v))
    return dist, previous


class RouteCache:
    """Memoiza rotas durante um ciclo de planejamento: evita recalcular Dijkstra.

    Estratégia adaptativa: a 1ª consulta de uma origem usa o Dijkstra ponto a ponto (com parada antecipada). Quando
    a MESMA origem é consultada para um 2º destino diferente, roda-se um Dijkstra completo daquela origem, que passa
    a atender todos os destinos seguintes sem novo cálculo. Os resultados são idênticos nos dois modos.

    Premissa explícita: o mapa NÃO pode mudar durante a vida do cache (``Graph.neighbors`` é somente leitura, mas
    ``add_edge`` ainda altera o grafo). Para um mapa alterado, crie um novo ``RouteCache``.
    """

    def __init__(self, graph: GraphLike):
        self._graph = coerce_graph(graph)
        self._memo: dict[tuple[str, str], Route] = {}
        self._first_destination: dict[str, str] = {}
        self._trees: dict[str, tuple[dict[str, float], dict[str, str]]] = {}
        self.hits = 0
        self.misses = 0
        self.tree_runs = 0

    def get(self, origin: str, destination: str) -> Route:
        """Rota memoizada (``shortest_path`` com cache por par e por origem)."""
        key = (origin, destination)
        if key in self._memo:
            self.hits += 1
            return self._memo[key]
        self.misses += 1
        g = self._graph
        for name in (origin, destination):
            if name not in g:
                raise UnknownLocationError(f"local {name!r} não existe no mapa")
        if origin not in self._trees and origin in self._first_destination:
            self._trees[origin] = _single_source(g, origin)  # 2º destino diferente: vale o Dijkstra completo
            self.tree_runs += 1
        if origin in self._trees:
            dist, previous = self._trees[origin]
            route = (
                Route(origin, destination, _rebuild(previous, origin, destination), dist[destination], True)
                if destination in dist
                else Route(origin, destination, (), None, False)
            )
        else:
            self._first_destination[origin] = destination
            route = shortest_path(g, origin, destination)
        self._memo[key] = route
        return route

    @property
    def hit_rate(self) -> float:
        """Fração de consultas atendidas direto pelo cache (0 se ainda não houve consultas)."""
        total = self.hits + self.misses
        return self.hits / total if total else 0.0
