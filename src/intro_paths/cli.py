"""Командная строка: импорт экспорта LinkedIn и поиск путей знакомства."""

from __future__ import annotations

import argparse
import json
import sys
import tomllib
from pathlib import Path

from .config import build_services, load_env
from .models import Target
from .network import build_network
from .paths import IntroPath, find_intro_paths
from .sources.http import HttpError
from .store import load_network, load_target, save_network, save_target
from .synthetic import generate
from .target_enrich import confirm_candidates, enrich_company, enrich_person


def _cmd_import(args: argparse.Namespace) -> int:
    network = build_network(args.export_dir, args.enrichment)
    save_network(network, args.out)
    with_affiliations = sum(1 for p in network.contacts.values() if p.affiliations)
    print(f"Контактов: {len(network.contacts)}, с известными аффилиациями: {with_affiliations}")
    print(f"Сеть сохранена: {args.out}")
    return 0


def _path_to_dict(rank: int, path: IntroPath) -> dict:
    c = path.connector
    return {
        "rank": rank,
        "connector": {"id": c.id, "full_name": c.full_name, "profile_url": c.profile_url},
        "strength": path.strength,
        "signals": [
            {"code": s.code, "detail": s.detail, "weight": s.weight, "evidence_url": s.evidence_url}
            for s in path.signals
        ],
    }


def _ask_human(prompt: str) -> bool:
    """Подтверждение действия человеком; без интерактивного ввода — отказ."""
    print(f"\n>>> ТРЕБУЕТСЯ ПОДТВЕРЖДЕНИЕ\n{prompt}")
    try:
        return input("Выполнить? [y/N] ").strip().lower() in ("y", "yes", "д", "да")
    except EOFError:
        print("(нет интерактивного ввода — отказ)")
        return False


def _cmd_agent(args: argparse.Namespace) -> int:
    from dataclasses import replace

    from .agent.checkpoints import CheckpointStore
    from .agent.config import load_config
    from .agent.harness import AgentHarness
    from .agent.llm import make_llm
    from .agent.loop import make_session
    from .agent.memory import MemoryStore

    load_env()
    cfg = load_config(args.config)
    if args.mode:
        cfg = replace(cfg, orchestration=args.mode)
    if args.mcp:
        cfg = replace(cfg, mcp_mode=args.mcp)
    if args.role:
        cfg = replace(cfg, role_profile=args.role)
    if args.web_search:
        cfg = replace(cfg, web_search_mode=args.web_search)
    base = Path.cwd()
    if cfg.provider == "scripted" and not Path(cfg.script).is_absolute():
        cfg = replace(cfg, script=str(base / cfg.script))
    checkpoints = CheckpointStore(args.db) if args.db else None
    memory = MemoryStore(args.db) if args.db else None
    from .agent.crm import OutreachTracker
    from .agent.local_actions import CalendarStore
    outreach = OutreachTracker(args.db) if args.db else None
    calendar = CalendarStore(args.db, calendar_dir=base / cfg.calendar_dir) if args.db else None
    session = make_session(cfg, _ask_human, root=base)
    harness = AgentHarness(
        cfg=cfg,
        session=session,
        llm=make_llm(cfg),
        client_id=session.owner_id,
        checkpoints=checkpoints,
        memory=memory,
        outreach=outreach,
        calendar=calendar,
        root=base,
        on_event=print,
        hitl_mode="interactive",
    )
    state, result = harness.run(
        args.request,
        target=args.target or "",
        kind=args.kind,
        allow_action=True,
        mode=cfg.orchestration,
        role_profile=cfg.role_profile,
        mark_untrusted=True,
        enforce_output_checks=True,
    )
    print(
        f"\n=== Итог ({result.stop_reason}, маршрут: {result.route}, шагов: {result.steps}, "
        f"вызовов: {len(result.tool_calls)}, токенов: {result.tokens_used}, ~{result.cost_rub:.4f} ₽) ==="
    )
    print(result.final_text)
    return 0 if result.stop_reason in ("end_turn",) else 1


def _cmd_mcp_server(args: argparse.Namespace) -> int:
    from .agent.mcp_server import run_mcp_stdio_server

    return run_mcp_stdio_server(
        network=str(args.network),
        targets_dir=str(args.targets_dir),
        enrichment=args.enrichment,
        fallback_to_snapshot=not args.no_fallback,
        simulate_enrichment_failures=args.simulate_failures,
        tool_timeout_s=args.tool_timeout,
        result_max_chars=args.result_max_chars,
        web_search_mode=args.web_search_mode,
        web_snapshots_dir=str(args.web_snapshots_dir),
    )


def _cmd_eval(args: argparse.Namespace) -> int:
    from .agent.evals import run_eval_cli

    return run_eval_cli(
        scenarios_path=args.scenarios,
        scenario_filter=args.scenario,
        repeat=args.repeat,
        live_judge=args.live_judge,
        judge_config=args.judge_config,
        trace=args.trace,
    )


def _cmd_serve(args: argparse.Namespace) -> int:
    import importlib.util
    import subprocess

    if importlib.util.find_spec("uvicorn") is None:
        print("Ошибка: не установлен uvicorn. Установите: python -m pip install -e \".[service]\"", file=sys.stderr)
        return 2
    cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "intro_paths.service:create_app",
        "--factory",
        "--host",
        args.host,
        "--port",
        str(args.port),
        "--workers",
        "1",
    ]
    return subprocess.call(cmd)


def _cmd_ui(args: argparse.Namespace) -> int:
    """Запуск интерфейса тем же интерпретатором, из которого вызвана команда (нужное окружение)."""
    import importlib.util
    import subprocess

    if importlib.util.find_spec("streamlit") is None:
        print("Ошибка: не установлен streamlit. Установите: python -m pip install -e \".[app]\"", file=sys.stderr)
        return 2
    app = Path(__file__).with_name("app.py")
    cmd = [sys.executable, "-m", "streamlit", "run", str(app), "--server.port", str(args.port)]
    if args.no_browser:
        cmd += ["--server.headless", "true"]
    print(f"Интерфейс: http://localhost:{args.port}  (остановить: Ctrl+C)")
    return subprocess.call(cmd)


def _cmd_synth(args: argparse.Namespace) -> int:
    out_dir = args.out_dir
    if out_dir is None:
        out_dir = Path("data/ru") if args.profile == "ru" else Path("data/demo")
    report = generate(out_dir, seed=args.seed, snapshots_dir=args.snapshots_dir,
                      profile=args.profile, contacts=args.contacts)
    print(f"Синтетический набор ({args.profile}): {out_dir} (контактов {report['contacts']}, "
          f"сообщений {report['messages']}, приглашений {report['invitations']})")
    print("ВСЕ связи вымышлены; см. DISCLAIMER.md")
    return 0


def _cmd_enrich_target(args: argparse.Namespace) -> int:
    load_env()
    if bool(args.target_company) == bool(args.target_person):
        raise ValueError("укажите ровно одно: --target-company или --target-person")
    is_company = bool(args.target_company)
    name = args.target_company or args.target_person
    services = build_services(
        use_edgar=is_company and not args.no_edgar,
        use_openalex=not is_company and not args.no_openalex,
        use_crossref=not is_company and not args.no_crossref,
    )
    target = load_target(args.base_target) if args.base_target else Target(name=name)
    target.name = name

    if is_company:
        if services.edgar is None:
            raise ValueError("для цели-компании нужен EDGAR (уберите --no-edgar)")
        report = enrich_company(target, services.edgar, query=args.ticker or name, progress=print)
        print(f"Инсайдеров найдено: {report['insiders']}")
    else:
        if not services.publications:
            raise ValueError("нет источников публикаций (--no-openalex и --no-crossref)")
        report = enrich_person(target, services.publications, progress=print)
        print(f"Работ найдено: {report['works']}")

    if args.deep:
        if not (args.network and args.out_network):
            raise ValueError("--deep требует --network и --out-network")
        if not services.publications:
            services = build_services(use_edgar=False)
        network = load_network(args.network)
        confirmed = confirm_candidates(
            network, target, services.publications, top=args.top, progress=print
        )
        save_network(network, args.out_network)
        print(f"Проверено контактов: {confirmed}; сеть сохранена: {args.out_network}")

    save_target(target, args.out_target)
    print(f"Цель сохранена: {args.out_target}")
    return 0


def _cmd_paths(args: argparse.Namespace) -> int:
    network = load_network(args.network)
    target = load_target(args.target)
    paths = find_intro_paths(
        network, target, min_strength=args.min_strength, limit=args.limit
    )

    if args.json:
        payload = [_path_to_dict(i, p) for i, p in enumerate(paths, start=1)]
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    print(f"Цель: {target.name}")
    if not paths:
        print("Путей не найдено.")
        return 0
    for i, path in enumerate(paths, start=1):
        c = path.connector
        print(f"\n{i}. {c.full_name} — сила {path.strength:.2f}")
        if c.profile_url:
            print(f"   профиль: {c.profile_url}")
        for s in path.signals:
            print(f"   - {s.detail} (вес {s.weight:.2f})")
            if s.evidence_url:
                print(f"     источник: {s.evidence_url}")
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    parser = argparse.ArgumentParser(
        prog="intro-paths",
        description="Пути знакомства по экспорту LinkedIn (только данные, которые вы загрузили).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_import = sub.add_parser("import", help="разобрать экспорт и сохранить сеть в JSON")
    p_import.add_argument("--export-dir", required=True, type=Path,
                          help="папка с распакованным экспортом LinkedIn")
    p_import.add_argument("--enrichment", type=Path,
                          help="CSV с дополнительными аффилиациями контактов")
    p_import.add_argument("--out", required=True, type=Path, help="файл network.json")
    p_import.set_defaults(func=_cmd_import)

    p_paths = sub.add_parser("paths", help="найти пути знакомства к цели")
    p_paths.add_argument("--network", required=True, type=Path, help="network.json из import")
    p_paths.add_argument("--target", required=True, type=Path, help="JSON-описание цели")
    p_paths.add_argument("--limit", type=int, default=10)
    p_paths.add_argument("--min-strength", type=float, default=0.0)
    p_paths.add_argument("--json", action="store_true", help="вывод в JSON")
    p_paths.set_defaults(func=_cmd_paths)

    p_ui = sub.add_parser("ui", help="запустить веб-интерфейс (граф, картинки, пути, агент)")
    p_ui.add_argument("--port", type=int, default=8501)
    p_ui.add_argument("--no-browser", action="store_true", help="не открывать браузер автоматически")
    p_ui.set_defaults(func=_cmd_ui)

    p_agent = sub.add_parser("agent", help="LLM-агент через единый Harness (MCP, лимиты, guardrails, подтверждение)")
    p_agent.add_argument("--config", type=Path, default=Path("config/agent.toml"),
                         help="TOML с провайдером, моделью и лимитами (демо: config/agent.demo.toml)")
    p_agent.add_argument("--request", required=True, help="запрос пользователя на естественном языке")
    p_agent.add_argument("--target", default="", help="цель (компания или человек) для Workflow-режима")
    p_agent.add_argument("--kind", choices=["company", "person"], default="company")
    p_agent.add_argument("--mode", choices=["auto", "workflow", "agent"], default=None,
                         help="режим оркестрации (по умолчанию из конфига)")
    p_agent.add_argument("--mcp", choices=["inprocess", "stdio"], default=None,
                         help="транспорт Read-Only MCP-сервера")
    p_agent.add_argument("--role", choices=["bd_founder", "recruiter", "job_seeker"], default=None,
                         help="типовая роль агента (по умолчанию bd_founder)")
    p_agent.add_argument("--web-search", choices=["live", "snapshot", "disabled"], default=None,
                         help="режим веб-поиска в Read-Only MCP-сервере")
    p_agent.add_argument("--db", type=Path, default=None,
                         help="путь к SQLite для пошаговых чекпойнтов, трасс и памяти")
    p_agent.set_defaults(func=_cmd_agent)

    p_mcp = sub.add_parser("mcp-server", help="запустить Read-Only MCP JSON-RPC 2.0 сервер по stdio")
    p_mcp.add_argument("--network", type=Path, default=Path("data/ru/network.json"))
    p_mcp.add_argument("--targets-dir", type=Path, default=Path("data/ru/targets"))
    p_mcp.add_argument("--enrichment", choices=["snapshot", "live"], default="snapshot")
    p_mcp.add_argument("--no-fallback", action="store_true")
    p_mcp.add_argument("--simulate-failures", type=int, default=0)
    p_mcp.add_argument("--tool-timeout", type=float, default=20.0)
    p_mcp.add_argument("--result-max-chars", type=int, default=6000)
    p_mcp.add_argument("--web-search-mode", choices=["live", "snapshot", "disabled"], default="live")
    p_mcp.add_argument("--web-snapshots-dir", type=Path, default=Path("data/demo/web_snapshots"))
    p_mcp.set_defaults(func=_cmd_mcp_server)

    p_eval = sub.add_parser("eval", help="прогнать регрессионные YAML-сценарии (Уровень 1 + LLM-судья)")
    p_eval.add_argument("scenario", nargs="?", default="all")
    p_eval.add_argument("--scenarios", type=Path, default=Path("evals/scenarios.yaml"))
    p_eval.add_argument("--repeat", type=int, default=1)
    p_eval.add_argument("--live-judge", action="store_true", help="использовать живую LLM как судью Уровня 2")
    p_eval.add_argument("--judge-config", type=Path, default=Path("config/agent.toml"))
    p_eval.add_argument("--trace", action="store_true")
    p_eval.set_defaults(func=_cmd_eval)

    p_serve = sub.add_parser("serve", help="запустить FastAPI HTTP-сервис агента")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8000)
    p_serve.set_defaults(func=_cmd_serve)

    p_synth = sub.add_parser(
        "synth", help="сгенерировать синтетический экспорт LinkedIn (demo: EDGAR/OpenAlex; ru: русскоязычный набор)"
    )
    p_synth.add_argument("--out-dir", type=Path, default=None,
                         help="по умолчанию data/demo для demo и data/ru для ru")
    p_synth.add_argument("--snapshots-dir", type=Path, help="по умолчанию <out-dir>/snapshots (только demo)")
    p_synth.add_argument("--profile", choices=["demo", "ru"], default="demo",
                         help="demo: Apple/Hinton под снимки EDGAR/OpenAlex; ru: русскоязычный набор (дефолт проекта)")
    p_synth.add_argument("--contacts", type=int, default=None,
                         help="число контактов для ru-профиля (по умолчанию 1500; до 30000 для нагрузки)")
    p_synth.add_argument("--seed", type=int, default=7)
    p_synth.set_defaults(func=_cmd_synth)

    p_enrich = sub.add_parser(
        "enrich-target",
        help="обогатить цель из SEC EDGAR (компания) или OpenAlex/Crossref (человек)",
    )
    p_enrich.add_argument("--target-company", help="название или тикер компании (EDGAR, только США)")
    p_enrich.add_argument("--target-person", help="имя человека (OpenAlex, затем Crossref)")
    p_enrich.add_argument("--ticker", help="тикер для точного поиска компании")
    p_enrich.add_argument("--base-target", type=Path, help="JSON цели с уже известными аффилиациями")
    p_enrich.add_argument("--out-target", required=True, type=Path, help="куда сохранить цель")
    p_enrich.add_argument("--network", type=Path, help="network.json (для --deep)")
    p_enrich.add_argument("--out-network", type=Path, help="куда сохранить сеть после --deep")
    p_enrich.add_argument("--deep", action="store_true",
                          help="проверить топ-N контактов во внешних сервисах (имена уходят наружу)")
    p_enrich.add_argument("--top", type=int, default=20)
    p_enrich.add_argument("--no-edgar", action="store_true")
    p_enrich.add_argument("--no-openalex", action="store_true")
    p_enrich.add_argument("--no-crossref", action="store_true")
    p_enrich.set_defaults(func=_cmd_enrich_target)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (FileNotFoundError, ValueError, KeyError, HttpError, tomllib.TOMLDecodeError) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 2
