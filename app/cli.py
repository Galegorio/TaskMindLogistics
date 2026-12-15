"""CLI de demonstração: ``python -m app.cli [--time 100] [--urgent-window 30]`` roda o pipeline sobre ``data/``."""

from __future__ import annotations

import argparse
import io
import sys
from collections.abc import Sequence
from dataclasses import replace

from app.config import Settings
from app.domain.exceptions import TaskMindError
from app.domain.validation import ensure_finite_number
from app.integrations.taskmind import experimental_rank
from app.logging_config import configure_logging
from app.repositories.files import load_couriers, load_graph, load_orders
from app.services.assignment import assign_orders
from app.services.dependencies import validate_dependencies
from app.services.prioritization import explain_rank


def run(time: float, urgent_window: float, settings: Settings) -> None:
    """Valida dependências, ranqueia e atribui os pedidos de ``settings.data_dir``, explicando cada decisão."""
    orders = load_orders(settings.data_dir / "orders.json")
    couriers = load_couriers(settings.data_dir / "couriers.json")
    graph = load_graph(settings.data_dir / "map.json")

    report = validate_dependencies(orders)
    print("Ordem topológica:", " -> ".join(report.execution_order))
    print("Bloqueados:", {k: list(v) for k, v in report.blocked.items()} or "nenhum")
    print(f"\nFila de prioridade em t={time:g} (janela de urgência {urgent_window:g} min):")
    ranked, comparison = experimental_rank(orders, time, replace(settings, urgent_window_minutes=urgent_window))
    for pos, o in enumerate(ranked, 1):
        print(f"  {pos}. {explain_rank(o, time, urgent_window)}")
    if comparison is not None:
        print(f"  [TaskMindAPI] {comparison.describe()}")
    plan = assign_orders(orders, couriers, graph, time, urgent_window=urgent_window)
    print("\nAtribuições:")
    for a in plan.assignments:
        print(f"  {a.order_id} -> {a.courier_id} | ETA {a.eta:g} | {a.reason}")
    for u in plan.unassigned:
        print(f"  {u.order_id} sem atribuição: {u.reason}")


def main(argv: Sequence[str] | None = None) -> int:
    """Ponto de entrada. Devolve 0 em sucesso e 2 em erro de configuração/dados (mensagem em stderr, sem traceback)."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--time", type=float, default=100, help="instante atual da simulação (minutos)")
    parser.add_argument(
        "--urgent-window",
        type=float,
        default=None,
        help="janela de urgência em minutos (padrão: TASKMIND_URGENT_WINDOW ou 30)",
    )
    args = parser.parse_args(argv)
    if isinstance(sys.stdout, io.TextIOWrapper):  # no Windows, a saída redirecionada não aceita qualquer caractere
        sys.stdout.reconfigure(errors="backslashreplace")
    try:
        settings = Settings.from_env()
        configure_logging("WARNING", settings.log_json)
        window = settings.urgent_window_minutes if args.urgent_window is None else args.urgent_window
        ensure_finite_number(args.time, "--time")
        ensure_finite_number(window, "--urgent-window", minimum=0)
        run(args.time, window, settings)
    except TaskMindError as exc:
        print(f"erro: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
