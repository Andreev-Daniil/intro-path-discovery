"""Запуск регрессионных YAML-evals (Уровень 1 инварианты + Уровень 2 LLM-судья).

Примеры:
  python run_evals.py
  python run_evals.py --repeat 2
  python run_evals.py mcp_stdio_secret_isolation --trace
  python run_evals.py --live-judge
"""

from __future__ import annotations

import argparse
from pathlib import Path

from intro_paths.agent.evals import run_eval_cli

ROOT = Path(__file__).resolve().parent


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", nargs="?", default="all")
    parser.add_argument("--scenarios", type=Path, default=ROOT / "evals/scenarios.yaml")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--live-judge", action="store_true")
    parser.add_argument("--judge-config", type=Path, default=ROOT / "config/agent.toml")
    parser.add_argument("--trace", action="store_true")
    parser.add_argument("--report", type=Path, default=None, help="Путь для сохранения Markdown-отчёта")
    args = parser.parse_args()
    return run_eval_cli(
        scenarios_path=args.scenarios,
        scenario_filter=args.scenario,
        repeat=args.repeat,
        live_judge=args.live_judge,
        judge_config=args.judge_config,
        trace=args.trace,
        report_path=args.report,
        root=ROOT,
    )


if __name__ == "__main__":
    raise SystemExit(main())
