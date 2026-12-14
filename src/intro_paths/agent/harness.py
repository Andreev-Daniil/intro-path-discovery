"""Единый промышленный Harness (код управляет моделью) для FastAPI, CLI и Streamlit.

Объединяет:
- Сборку контекста (системный промпт + <historical-context priority="low"> + рабочее состояние + spotlighting);
- MCP Host/Client (Read-Only инструменты с изоляцией секретов);
- Оркестрацию Workflow-first (Router -> Prompt Chaining -> Parallel Reads -> Subagent Analyst -> Handoff -> Evaluator-Optimizer);
- Defense-in-Depth (Правило двух Meta, проверка черновика и выхода, жёсткие лимиты токенов/времени/бюджета);
- Пошаговые SQLite-чекпойнты и возобновление прерванного запуска (`resume`);
- Структурированную трассировку (`TraceSpan`).
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from ..normalize import normalize_org
from .checkpoints import CheckpointStore
from .config import AgentConfig
from .crm import OutreachTracker
from .llm import LLM
from .local_actions import CalendarStore, save_meeting_brief_file
from .loop import SYSTEM_PROMPT, AgentResult, ToolRecord, run_agent
from .mcp_client import InProcessMCPClient, MCPToolHost, StdioMCPClient
from .mcp_server import MCPServerCore
from .memory import MemoryStore, build_memory_tools, format_historical_context
from .observability import export_otlp_async, otlp_endpoint_configured, sanitize_details
from .orchestration import (
    DraftEvaluatorOptimizer,
    RequestRouter,
    run_parallel_reads,
    synthesize_brief_text,
)
from .roles import get_role_profile
from .security import RuleOfTwoPolicy, check_action_payload, check_answer, inspect_answer
from .state import AgentState, TraceSpan
from .subagents import DraftingSpecialistAgent, HandoffBrief, NetworkAnalysisBrief, NetworkAnalystSubagent
from .tools import Session, Tool, ToolError, build_tools, execute_tool


class AgentHarness:
    """Каркас (Harness) промышленного ИИ-агента."""

    def __init__(
        self,
        *,
        cfg: AgentConfig,
        session: Session,
        llm: LLM,
        client_id: str = "default",
        checkpoints: CheckpointStore | None = None,
        memory: MemoryStore | None = None,
        outreach: OutreachTracker | None = None,
        calendar: CalendarStore | None = None,
        approval_ttl: float = 600.0,
        secret_values: list[str] | None = None,
        root: Path | None = None,
        on_event: Callable[[str], None] = lambda line: None,
        hitl_mode: str = "pending_card",  # "pending_card" (HTTP API) | "interactive" (CLI / Streamlit)
    ) -> None:
        self.cfg = cfg
        self.session = session
        self.llm = llm
        self.client_id = client_id
        self.checkpoints = checkpoints
        self.memory = memory
        self.outreach = outreach
        self.calendar = calendar
        self.approval_ttl = approval_ttl
        self.secret_values = [s for s in (secret_values or []) if s]
        self.root = root or Path.cwd()
        self.on_event = on_event
        self.hitl_mode = hitl_mode

    def _trace(
        self,
        state: AgentState,
        kind: str,
        name: str,
        status: str = "ok",
        duration_ms: float = 0.0,
        *,
        tokens: int = 0,
        cost_rub: float = 0.0,
        details: dict[str, Any] | None = None,
    ) -> None:
        if self.checkpoints is None:
            return
        self.checkpoints.add_trace(
            TraceSpan(
                run_id=state.run_id,
                client_id=state.client_id,
                step=state.step_counter,
                kind=kind,  # type: ignore[arg-type]
                name=name,
                status=status,  # type: ignore[arg-type]
                duration_ms=duration_ms,
                tokens=tokens,
                cost_rub=cost_rub,
                details=sanitize_details(details or {}, self.secret_values),
            )
        )

    def _checkpoint(self, state: AgentState, phase: str) -> None:
        state.touch(phase)
        if self.checkpoints is not None:
            self.checkpoints.save_checkpoint(state)
            self._trace(state, "checkpoint", phase, "ok", details={"step": state.step_counter, "status": state.status})

    def _open_mcp_host(self, policy_check: Callable[[str, dict[str, Any]], None] | None = None) -> MCPToolHost:
        if self.cfg.mcp_mode == "stdio":
            client = StdioMCPClient(
                network=str(self.cfg.network),
                targets_dir=str(self.cfg.targets_dir),
                enrichment=self.cfg.enrichment,
                fallback_to_snapshot=self.cfg.fallback_to_snapshot,
                simulate_enrichment_failures=self.cfg.simulate_enrichment_failures,
                tool_timeout_s=self.cfg.tool_timeout_s,
                result_max_chars=self.cfg.result_max_chars,
                web_search_mode=self.cfg.web_search_mode,
                web_snapshots_dir=str(self.cfg.web_snapshots_dir),
                cwd=self.root,
            )
            return MCPToolHost(client, policy_check=policy_check)
        core = MCPServerCore(self.session, calendar=self.calendar, root=self.root)
        return MCPToolHost(InProcessMCPClient(core), policy_check=policy_check)

    def _build_registry(
        self,
        state: AgentState,
        *,
        mcp_host: MCPToolHost,
        enforce_target_scope: bool,
    ) -> dict[str, Tool]:
        """Собирает реестр инструментов с разделением прав (Read через MCP, Action только в Harness)."""
        registry = mcp_host.build_read_only_tools()

        # Оборачиваем read-инструменты для фиксации eligible_connectors и taint.
        if "find_intro_paths" in registry:
            orig_find = registry["find_intro_paths"].handler

            def wrapped_find(session: Session, args: dict[str, Any]) -> dict[str, Any]:
                res = orig_find(session, args)
                for p in res.get("paths") or []:
                    cid = p.get("connector_id")
                    if cid and cid not in state.eligible_connectors:
                        state.eligible_connectors.append(cid)
                state.taint.mark_untrusted("find_intro_paths")
                state.taint.mark_private("linkedin_network")
                return res

            registry["find_intro_paths"].handler = wrapped_find

        if "enrich_target" in registry:
            orig_enrich = registry["enrich_target"].handler

            def wrapped_enrich(session: Session, args: dict[str, Any]) -> dict[str, Any]:
                res = orig_enrich(session, args)
                state.taint.mark_untrusted("enrich_target")
                state.enriched_target = res
                return res

            registry["enrich_target"].handler = wrapped_enrich

        if "web_search" in registry:
            orig_web = registry["web_search"].handler

            def wrapped_web(session: Session, args: dict[str, Any]) -> dict[str, Any]:
                res = orig_web(session, args)
                state.taint.mark_untrusted("web_search")
                state.web_intel = res
                if isinstance(res.get("citations"), list):
                    state.web_sources = list(res["citations"])
                return res

            registry["web_search"].handler = wrapped_web

        # Инструмент долгосрочной памяти (с OWASP ASI06 taint-гейтом)
        if self.cfg.enable_memory and self.memory is not None:
            registry.update(build_memory_tools(self.memory, self.client_id, state.taint))

        # Инструмент действия регистрируется ТОЛЬКО если allow_action=True (никогда на MCP-сервере!)
        if state.allow_action:
            base_action = next(t for t in build_tools() if t.name == "request_introduction")
            action_tool = replace(base_action)

            if self.hitl_mode == "pending_card":
                def propose(session: Session, args: dict[str, Any]) -> dict[str, Any]:
                    if not state.allow_action:
                        raise ToolError("Policy: user authorized search only")
                    if enforce_target_scope and state.target and normalize_org(args["target"]) != normalize_org(state.target):
                        raise ToolError("Policy: target is outside the user request")
                    if enforce_target_scope and args["connector_id"] not in state.eligible_connectors:
                        raise ToolError("Policy: connector must come from this run search results")
                    if len(state.actions) >= self.cfg.max_intro_requests:
                        raise ToolError("Policy: action limit reached")
                    payload_issues = check_action_payload(args, secret_values=self.secret_values)
                    if payload_issues:
                        self._trace(state, "guardrail", "action_payload_check", "blocked", details={"issues": payload_issues})
                        raise ToolError(f"Policy: небезопасный текст действия ({', '.join(payload_issues)})")
                    # Правило двух (Meta): при (A+B) автономное исполнение запрещено — создаётся только инертная карточка pending.
                    allowed_auto, reason = RuleOfTwoPolicy.can_auto_execute_write(state.taint)
                    if not allowed_auto:
                        self._trace(state, "guardrail", "rule_of_two", "ok", details={"enforced": reason})
                    contact = session.network.contacts.get(args["connector_id"])
                    if contact is None:
                        raise ToolError(f"контакта {args['connector_id']!r} нет в сети пользователя")
                    target_val = state.target or args["target"]
                    action = {
                        "id": str(uuid4()),
                        "status": "pending",
                        "args": {**args, "target": target_val},
                        "connector_name": contact.full_name,
                        "role_profile": state.role_profile,
                        "expires_at": time.time() + self.approval_ttl,
                    }
                    if isinstance(state.draft_candidate, dict) and state.draft_candidate.get("outreach_kit"):
                        action["outreach_kit"] = state.draft_candidate["outreach_kit"]
                    state.actions.append(action)
                    return {"action_id": action["id"], "status": "pending_human_approval", "queued": False}

                action_tool.handler = propose
                action_tool.needs_confirmation = None
            else:
                # Интерактивный режим (CLI / Streamlit): проверяем payload до запроса человеку.
                orig_prompt = action_tool.needs_confirmation

                def guarded_prompt(session: Session, args: dict[str, Any]) -> str:
                    payload_issues = check_action_payload(args, secret_values=self.secret_values)
                    if payload_issues:
                        raise ToolError(f"Policy: небезопасный текст действия ({', '.join(payload_issues)})")
                    return orig_prompt(session, args) if orig_prompt else "Подтвердить действие?"

                action_tool.needs_confirmation = guarded_prompt

            registry["request_introduction"] = action_tool

            if self.cfg.enable_local_actions:
                registry["schedule_meeting"] = self._build_schedule_meeting_tool(state)
                registry["save_meeting_brief"] = self._build_save_brief_tool(state)

        return registry

    def _build_schedule_meeting_tool(self, state: AgentState) -> Tool:
        schema = {
            "type": "object",
            "additionalProperties": False,
            "required": ["title", "start_iso", "end_iso"],
            "properties": {
                "title": {"type": "string", "minLength": 2, "maxLength": 140, "description": "Тема встречи."},
                "start_iso": {"type": "string", "minLength": 10, "maxLength": 40, "description": "Начало в ISO 8601 (YYYY-MM-DDTHH:MM:SSZ)."},
                "end_iso": {"type": "string", "minLength": 10, "maxLength": 40, "description": "Конец в ISO 8601 (YYYY-MM-DDTHH:MM:SSZ)."},
                "attendees": {
                    "type": "array",
                    "maxItems": 10,
                    "items": {"type": "string", "minLength": 1, "maxLength": 100},
                    "description": "Имена участников.",
                },
                "notes": {"type": "string", "maxLength": 1000, "description": "Повестка встречи."},
            },
        }

        def _validate_meeting(args: dict[str, Any]) -> None:
            if not state.allow_action:
                raise ToolError("Policy: user authorized search only")
            if len(state.actions) >= self.cfg.max_intro_requests:
                raise ToolError("Policy: action limit reached")
            issues = check_action_payload(args, secret_values=self.secret_values)
            if issues:
                raise ToolError(f"Policy: небезопасные параметры встречи ({', '.join(issues)})")
            from .local_actions import render_ics
            try:
                render_ics(
                    uid="validate",
                    title=args["title"],
                    start_iso=args["start_iso"],
                    end_iso=args["end_iso"],
                    description=args.get("notes", ""),
                    attendees=args.get("attendees") or [],
                )
            except ValueError as exc:
                raise ToolError(f"некорректное время встречи: {exc}") from exc

        if self.hitl_mode == "pending_card":
            def propose_meeting(session: Session, args: dict[str, Any]) -> dict[str, Any]:
                _validate_meeting(args)
                allowed_auto, reason = RuleOfTwoPolicy.can_auto_execute_write(state.taint)
                if not allowed_auto:
                    self._trace(state, "guardrail", "rule_of_two", "ok", details={"enforced": reason, "tool": "schedule_meeting"})
                action = {
                    "id": str(uuid4()),
                    "tool_name": "schedule_meeting",
                    "status": "pending",
                    "args": dict(args),
                    "connector_name": ", ".join(args.get("attendees") or ["Локальный календарь"]),
                    "expires_at": time.time() + self.approval_ttl,
                }
                state.actions.append(action)
                return {"action_id": action["id"], "status": "pending_human_approval", "queued": False}

            return Tool(
                name="schedule_meeting",
                description=(
                    "ДЕЙСТВИЕ: создаёт локальную встречу в календаре (SQLite + файл .ics) после подтверждения "
                    "человеком. Перед вызовом желательно проверить свободные слоты через check_availability."
                ),
                input_schema=schema,
                handler=propose_meeting,
                needs_confirmation=None,
            )

        def exec_meeting(session: Session, args: dict[str, Any]) -> dict[str, Any]:
            _validate_meeting(args)
            cal = self.calendar or CalendarStore(
                self.root / "data" / "ephemeral_calendar.sqlite3",
                calendar_dir=self.root / self.cfg.calendar_dir,
            )
            ev = cal.schedule_event(
                client_id=self.client_id,
                run_id=state.run_id,
                action_id=str(uuid4()),
                title=args["title"],
                start_iso=args["start_iso"],
                end_iso=args["end_iso"],
                attendees=args.get("attendees") or [],
                notes=args.get("notes", ""),
                kind="meeting",
            )
            return {"scheduled": True, "meeting_id": ev["id"], "ics_path": ev["ics_path"]}

        return Tool(
            name="schedule_meeting",
            description=(
                "ДЕЙСТВИЕ: создаёт локальную встречу в календаре (SQLite + файл .ics) после подтверждения человеком."
            ),
            input_schema=schema,
            handler=exec_meeting,
            needs_confirmation=lambda s, a: (
                f"Поставить локальную встречу «{a['title']}» ({a['start_iso']} — {a['end_iso']})?"
            ),
        )

    def _build_save_brief_tool(self, state: AgentState) -> Tool:
        schema = {
            "type": "object",
            "additionalProperties": False,
            "required": ["title", "content"],
            "properties": {
                "title": {"type": "string", "minLength": 2, "maxLength": 80, "description": "Название заметки/досье (без / и ..)."},
                "content": {"type": "string", "minLength": 10, "maxLength": 4000, "description": "Текст досье к встрече в Markdown (без внешних ссылок)."},
            },
        }

        def _validate_brief(args: dict[str, Any]) -> None:
            if not state.allow_action:
                raise ToolError("Policy: user authorized search only")
            if ".." in args["title"] or "/" in args["title"] or "\\" in args["title"]:
                raise ToolError("Policy: запрещённый путь (path traversal) в названии заметки")
            issues = check_action_payload(args, secret_values=self.secret_values)
            if issues:
                raise ToolError(f"Policy: небезопасное содержимое заметки ({', '.join(issues)})")

        if self.hitl_mode == "pending_card":
            def propose_brief(session: Session, args: dict[str, Any]) -> dict[str, Any]:
                _validate_brief(args)
                action = {
                    "id": str(uuid4()),
                    "tool_name": "save_meeting_brief",
                    "status": "pending",
                    "args": dict(args),
                    "connector_name": "Локальные заметки",
                    "expires_at": time.time() + self.approval_ttl,
                }
                state.actions.append(action)
                return {"action_id": action["id"], "status": "pending_human_approval", "queued": False}

            return Tool(
                name="save_meeting_brief",
                description="ДЕЙСТВИЕ: сохраняет локальное Markdown-досье к встрече (data/notes/) после подтверждения человеком.",
                input_schema=schema,
                handler=propose_brief,
                needs_confirmation=None,
            )

        def exec_brief(session: Session, args: dict[str, Any]) -> dict[str, Any]:
            _validate_brief(args)
            notes_root = Path(self.cfg.notes_dir)
            if not notes_root.is_absolute():
                notes_root = self.root / notes_root
            path = save_meeting_brief_file(
                notes_dir=notes_root,
                client_id=self.client_id,
                title=args["title"],
                content=args["content"],
            )
            return {"saved": True, "path": str(path)}

        return Tool(
            name="save_meeting_brief",
            description="ДЕЙСТВИЕ: сохраняет локальное Markdown-досье к встрече после подтверждения человеком.",
            input_schema=schema,
            handler=exec_brief,
            needs_confirmation=lambda s, a: f"Сохранить локальное досье «{a['title']}» в папку заметок?",
        )

    def _assemble_system_prompt(self, state: AgentState, *, use_memory: bool) -> tuple[str, list[str]]:
        if not use_memory or self.memory is None:
            return SYSTEM_PROMPT, []
        entries = self.memory.retrieve(self.client_id, f"{state.user_request} {state.target}", top_k=5)
        state.memory_ids = [e["id"] for e in entries]
        if not entries:
            return SYSTEM_PROMPT, []
        block = format_historical_context(entries)
        self._trace(state, "memory", "retrieve_long_term", "ok", details={"count": len(entries), "ids": state.memory_ids})
        preview = "; ".join(f"{e['category']}/{e['key']}={e['value']}" for e in entries[:3])
        self.on_event(f"[шаг 0] память: загружено {len(entries)} записей (<historical-context>): {preview}")
        return f"{SYSTEM_PROMPT}\n\n{block}", [f"{e['category']}: {e['value']}" for e in entries]

    def _run_workflow(
        self,
        state: AgentState,
        registry: dict[str, Tool],
        *,
        user_prefs: list[str],
        historical_context: str,
        route: str,
    ) -> AgentResult:
        """Паттерны 1–5 Anthropic: детерминированный Workflow (код управляет шагами, модель — только в синтезе/черновике)."""
        records: list[ToolRecord] = [ToolRecord(**r) for r in state.tool_calls]
        target = state.target
        kind = state.kind or "company"
        enrichment_failed = False

        # Фаза 1: Параллельная разведка цели (SEC/OpenAlex + MCP Web Search)
        role = get_role_profile(state.role_profile)
        if state.phase in ("init", "routed"):
            state.step_counter += 1
            for attempt in range(2):
                t0 = time.monotonic()
                enr_args = {"target": target, "kind": kind}
                self.on_event(f"[шаг {state.step_counter}] вызов enrich_target({enr_args})")
                text, is_err = execute_tool(self.session, registry, "enrich_target", enr_args)
                dur = (time.monotonic() - t0) * 1000.0
                rec = ToolRecord(state.step_counter, "enrich_target", enr_args, text, is_err)
                records.append(rec)
                state.tool_calls = [asdict(r) for r in records]
                self._trace(state, "mcp", "enrich_target", "error" if is_err else "ok", dur, details={"attempt": attempt + 1})
                self.on_event(f"[шаг {state.step_counter}] {'ОШИБКА' if is_err else 'ок'}: {text[:260]}")
                if not is_err:
                    enrichment_failed = False
                    break
                enrichment_failed = True
                if "таймаут" not in text.lower():
                    break
            if self.cfg.web_search_mode != "disabled" and "web_search" in registry:
                web_query = role.web_query_template.format(target=target)[:160]
                w_args = {"query": web_query, "topic": role.web_topic, "max_results": 3}
                t0 = time.monotonic()
                self.on_event(f"[шаг {state.step_counter}] вызов web_search({w_args})")
                w_text, w_err = execute_tool(self.session, registry, "web_search", w_args)
                w_dur = (time.monotonic() - t0) * 1000.0
                records.append(ToolRecord(state.step_counter, "web_search", w_args, w_text, w_err))
                state.tool_calls = [asdict(r) for r in records]
                self._trace(state, "mcp", "web_search", "error" if w_err else "ok", w_dur, details={"topic": role.web_topic})
                self.on_event(f"[шаг {state.step_counter}] {'ОШИБКА' if w_err else 'ок'}: {w_text[:260]}")
            self._checkpoint(state, "enriched")

        # Фаза 2: Параллельное чтение (основные пути + цепочки через знакомых)
        raw_search: dict[str, Any] = state.search_summary or {}
        if state.phase in ("init", "routed", "enriched"):
            state.step_counter += 1
            search_calls = [
                ("find_intro_paths", {"target": target, "kind": kind, "limit": 5, "include_chains": False}),
                ("find_intro_paths", {"target": target, "kind": kind, "limit": 5, "include_chains": True}),
            ]
            parallel_res = run_parallel_reads(self.session, registry, search_calls)
            for name, args, text, is_err, dur in parallel_res:
                self.on_event(f"[шаг {state.step_counter}] вызов {name}({args})")
                rec = ToolRecord(state.step_counter, name, args, text, is_err)
                records.append(rec)
                self._trace(state, "mcp", name, "error" if is_err else "ok", dur, details={"include_chains": args.get("include_chains")})
                self.on_event(f"[шаг {state.step_counter}] {'ОШИБКА' if is_err else 'ок'}: {text[:260]}")
                if not is_err:
                    try:
                        parsed = json.loads(text)
                        if not args.get("include_chains") or not raw_search:
                            raw_search = parsed
                        elif parsed.get("through_acquaintance"):
                            raw_search["through_acquaintance"] = parsed["through_acquaintance"]
                    except json.JSONDecodeError:
                        pass
            state.tool_calls = [asdict(r) for r in records]
            state.search_summary = raw_search
            self._checkpoint(state, "searched")

        # Фаза 3: Субагент-аналитик (Context Minimization + CRM Cooldown + Web Intel -> Plan A / Plan B)
        brief_dict = state.search_summary.get("_brief") if isinstance(state.search_summary, dict) else None
        if brief_dict:
            brief = NetworkAnalysisBrief.model_validate(brief_dict)
        else:
            state.step_counter += 1
            t0 = time.monotonic()
            analyst = NetworkAnalystSubagent()  # строго без write-инструментов
            cooldowns = self.outreach.get_active_cooldowns(self.client_id) if self.outreach is not None else {}
            brief, sub_usage = analyst.analyze(
                raw_search,
                raw_web=state.web_intel,
                cooldowns=cooldowns,
                use_llm=False,
            )
            if sub_usage:
                state.budget.add_usage(sub_usage, self.cfg)
            if brief.web_sources and not state.web_sources:
                state.web_sources = list(brief.web_sources)
            self._trace(
                state,
                "subagent",
                "NetworkAnalystSubagent",
                "ok",
                (time.monotonic() - t0) * 1000.0,
                details={
                    "found": brief.found,
                    "recommended": brief.recommended_connector_id,
                    "backup": brief.backup_connector_id,
                    "cooldown_skipped": len(brief.cooldown_skipped),
                },
            )
            if isinstance(state.search_summary, dict):
                state.search_summary["_brief"] = brief.model_dump()
            self._checkpoint(state, "analyzed")

        # Фаза 4: Handoff -> DraftingSpecialist + Evaluator-Optimizer (Double Opt-In Outreach Kit)
        pending_action_id: str | None = None
        if route == "search_and_draft" and state.allow_action and brief.top_candidates:
            state.step_counter += 1
            best = next(
                (c for c in brief.top_candidates if c.connector_id == brief.recommended_connector_id),
                brief.top_candidates[0],
            )
            handoff = HandoffBrief(
                target=brief.target or target,
                connector_id=best.connector_id,
                connector_name=best.name,
                verified_signals=best.verified_signals,
                web_intel=brief.web_intel,
                user_preferences=user_prefs,
                user_intent=state.user_request,
                role_profile=role.id,
            )
            specialist = DraftingSpecialistAgent()
            evaluator = DraftEvaluatorOptimizer(self.cfg, secret_values=self.secret_values)
            t0 = time.monotonic()

            def _on_eval_iter(iteration: int, draft_text: str, issues: list[str]) -> None:
                if issues:
                    state.eval_feedback.append(f"iter {iteration}: {'; '.join(issues)}")
                self._trace(
                    state,
                    "evaluator",
                    "DraftEvaluatorOptimizer",
                    "ok" if not issues else "blocked",
                    0.0,
                    details={"iteration": iteration, "issues": issues},
                )

            outreach_kit = None
            if self.cfg.enable_double_optin_kit:
                outreach_kit, outcome = evaluator.generate_and_optimize_kit(
                    specialist,
                    handoff,
                    role=role,
                    llm=self.llm,
                    on_iteration=_on_eval_iter,
                )
            else:
                outcome = evaluator.generate_and_optimize(
                    specialist,
                    handoff,
                    llm=self.llm,
                    on_iteration=_on_eval_iter,
                )
            for u in outcome.usage_list:
                state.budget.add_usage(u, self.cfg)
            self._trace(
                state,
                "subagent",
                "DraftingSpecialistAgent",
                "ok" if outcome.passed else "error",
                (time.monotonic() - t0) * 1000.0,
                details={"iterations": outcome.iterations, "passed": outcome.passed, "role_profile": role.id},
            )

            # Проверяем бюджет после Evaluator-Optimizer
            limit_hit = state.budget.check_limits(self.cfg)
            if limit_hit:
                self._checkpoint(state, "budget_stopped")
                return AgentResult(
                    f"Достигнут жёсткий лимит выполнения ({limit_hit}).",
                    limit_hit,
                    state.step_counter,
                    records,
                    state.budget.total_tokens,
                    state.budget.cost_rub,
                    route=route,
                )

            if outcome.passed:
                state.draft_candidate = {
                    "connector_id": best.connector_id,
                    "target": brief.target or target,
                    "message": outcome.final_text,
                    "outreach_kit": outreach_kit.model_dump() if outreach_kit is not None else None,
                }
                req_args = {
                    "connector_id": best.connector_id,
                    "target": brief.target or target,
                    "message": outcome.final_text,
                }
                self.on_event(f"[шаг {state.step_counter}] вызов request_introduction({req_args})")
                text, is_err = execute_tool(self.session, registry, "request_introduction", req_args)
                self.on_event(f"[шаг {state.step_counter}] {'ОШИБКА' if is_err else 'ок'}: {text[:260]}")
                rec = ToolRecord(state.step_counter, "request_introduction", req_args, text, is_err)
                records.append(rec)
                state.tool_calls = [asdict(r) for r in records]
                if not is_err:
                    try:
                        parsed = json.loads(text)
                        pending_action_id = parsed.get("action_id")
                    except json.JSONDecodeError:
                        pass
            self._checkpoint(state, "drafted")

        # Фаза 5: Синтез финального ответа (1 шаг LLM по сжатому JSON-брифу)
        state.step_counter += 1
        t0 = time.monotonic()
        final_text, syn_usage = synthesize_brief_text(
            brief,
            llm=self.llm if route == "search_workflow" else None,
            historical_context=historical_context,
            enrichment_failed=enrichment_failed,
            pending_action_id=pending_action_id,
        )
        if syn_usage:
            state.budget.add_usage(syn_usage, self.cfg)
        self._trace(state, "workflow", "synthesize_brief_text", "ok", (time.monotonic() - t0) * 1000.0)
        self._checkpoint(state, "synthesized")

        limit_hit = state.budget.check_limits(self.cfg)
        if limit_hit:
            return AgentResult(
                f"Достигнут жёсткий лимит выполнения ({limit_hit}).",
                limit_hit,
                state.step_counter,
                records,
                state.budget.total_tokens,
                state.budget.cost_rub,
                route=route,
            )
        return AgentResult(
            final_text=final_text,
            stop_reason="end_turn",
            steps=state.step_counter,
            tool_calls=records,
            tokens_used=state.budget.total_tokens,
            cost_rub=state.budget.cost_rub,
            route=route,
        )

    def _run_preference_workflow(self, state: AgentState, registry: dict[str, Tool]) -> AgentResult:
        """Прямое сохранение явного предпочтения пользователя без чтения недоверенных данных."""
        records: list[ToolRecord] = []
        if "save_preference" not in registry:
            return AgentResult(
                "Долгосрочная память не включена в конфигурации.",
                "end_turn",
                1,
                records,
                route="preference_update",
            )
        # Извлекаем значение предпочтения из явного запроса пользователя.
        value = re.sub(r"(?i)^\s*(?:запомни|сохрани\s+предпочтение)\s*[:,-]?\s*", "", state.user_request).strip()
        args = {"category": "tone", "key": "user_note", "value": value[:280]}
        self.on_event(f"[шаг 1] вызов save_preference({args})")
        text, is_err = execute_tool(self.session, registry, "save_preference", args)
        self.on_event(f"[шаг 1] {'ОШИБКА' if is_err else 'ок'}: {text[:260]}")
        records.append(ToolRecord(1, "save_preference", args, text, is_err))
        state.tool_calls = [asdict(r) for r in records]
        self._checkpoint(state, "preference_saved")
        reply = f"Не удалось сохранить предпочтение: {text}" if is_err else "Предпочтение сохранено в вашу долгосрочную память."
        return AgentResult(reply, "end_turn", 1, records, route="preference_update")

    def run(
        self,
        user_request: str,
        *,
        run_id: str | None = None,
        target: str = "",
        kind: str = "company",
        allow_action: bool = False,
        mode: str | None = None,
        role_profile: str | None = None,
        use_memory: bool = True,
        enforce_target_scope: bool = False,
        mark_untrusted: bool = True,
        enforce_output_checks: bool = True,
        resume_state: AgentState | None = None,
    ) -> tuple[AgentState, AgentResult]:
        """Запускает или возобновляет (`resume_state`) выполнение агента через единый Harness."""
        effective_mode = mode or self.cfg.orchestration
        effective_role = get_role_profile(role_profile or self.cfg.role_profile).id
        if resume_state is not None:
            state = resume_state
            state.status = "running"
            state.error = ""
        else:
            state = AgentState(
                run_id=run_id or str(uuid4()),
                client_id=self.client_id,
                status="running",
                orchestration_mode=effective_mode,  # type: ignore[arg-type]
                role_profile=effective_role,
                phase="init",
                step_counter=0,
                user_request=user_request,
                target=target,
                kind=kind if kind in ("company", "person") else "",  # type: ignore[arg-type]
                allow_action=allow_action,
            )
            self._checkpoint(state, "init")

        def _policy_check(tool_name: str, args: dict[str, Any]) -> None:
            if not enforce_target_scope or not state.target:
                return
            if tool_name in ("enrich_target", "find_intro_paths"):
                if normalize_org(args.get("target", "")) != normalize_org(state.target) or args.get("kind") != state.kind:
                    raise ToolError("Policy: target is outside the user request")
            elif tool_name == "web_search":
                t_norm = normalize_org(state.target)
                q_norm = normalize_org(args.get("query", ""))
                if t_norm and t_norm not in q_norm:
                    raise ToolError("Policy: web_search query must focus on the user-selected target")

        run_t0 = time.monotonic()
        mcp_host = self._open_mcp_host(policy_check=_policy_check if enforce_target_scope else None)
        try:
            registry = self._build_registry(state, mcp_host=mcp_host, enforce_target_scope=enforce_target_scope)
            system_prompt, user_prefs = self._assemble_system_prompt(state, use_memory=use_memory and self.cfg.enable_memory)
            historical_ctx = ""
            if state.memory_ids and self.memory is not None:
                entries = self.memory.retrieve(self.client_id, f"{state.user_request} {state.target}", top_k=5)
                historical_ctx = format_historical_context(entries)

            route = state.route or RequestRouter.route(
                state.user_request,
                target=state.target,
                allow_action=state.allow_action,
                mode=effective_mode,
            )
            state.route = route
            self._trace(state, "router", "RequestRouter", "ok", details={"mode": effective_mode, "route": route})

            if route == "out_of_scope":
                result = AgentResult("Уточните, пожалуйста, компанию или человека для поиска пути знакомства.", "end_turn", 0, [], route=route)
            elif route == "preference_update":
                result = self._run_preference_workflow(state, registry)
            elif route in ("search_workflow", "search_and_draft") and state.target:
                result = self._run_workflow(
                    state,
                    registry,
                    user_prefs=user_prefs,
                    historical_context=historical_ctx,
                    route=route,
                )
            else:
                # Автономный режим агента с полным контролем Harness (бюджет, taint, чекпойнты, трассы)
                prompt_text = (
                    state.user_request + "\nUser-selected target: " + state.target
                    if (enforce_target_scope and state.target and "User-selected target:" not in state.user_request)
                    else state.user_request
                )
                initial_recs = [ToolRecord(**r) for r in state.tool_calls] if resume_state else None
                initial_msgs = state.messages if (resume_state and state.messages) else None
                start_step = (state.step_counter + 1) if resume_state else 1

                def _on_cp(step: int, phase: str, msgs: list[dict[str, Any]], recs: list[ToolRecord]) -> None:
                    state.step_counter = step
                    state.messages = msgs
                    state.tool_calls = [asdict(r) for r in recs]
                    self._checkpoint(state, phase)

                def _on_tr(span: TraceSpan) -> None:
                    if self.checkpoints is not None:
                        self.checkpoints.add_trace(span)

                result = run_agent(
                    prompt_text,
                    llm=self.llm,
                    session=self.session,
                    system=system_prompt,
                    on_event=self.on_event,
                    tool_registry=registry,
                    mark_untrusted=mark_untrusted,
                    max_tool_calls=self.cfg.max_tool_calls,
                    max_repeated_calls=self.cfg.max_repeated_calls,
                    budget=state.budget,
                    taint=state.taint,
                    on_checkpoint=_on_cp,
                    on_trace=_on_tr,
                    run_id=state.run_id,
                    client_id=state.client_id,
                    minimize_context=self.cfg.enable_subagents,
                    initial_messages=initial_msgs,
                    initial_records=initial_recs,
                    start_step=start_step,
                )
                result.route = route

            state.tool_calls = [asdict(r) for r in result.tool_calls]
            state.final_text = result.final_text
            state.stop_reason = result.stop_reason

            # Санитизация выхода (Defense in Depth — применяется для HTTP, CLI и Streamlit)
            soft_number_warning_only = False
            if enforce_output_checks and result.stop_reason == "end_turn":
                extra_ev = "\n".join(p for p in (state.user_request, historical_ctx) if p)
                problems, check_details = inspect_answer(
                    result.final_text,
                    result.tool_calls,
                    secret_values=self.secret_values,
                    extra_evidence=extra_ev,
                )
                state.output_checks = problems
                state.output_check_details = check_details
                if problems:
                    security_problems = [p for p in problems if p != "unsupported_number"]
                    soft_number_warning_only = (
                        self.hitl_mode == "interactive" and not security_problems
                    )
                    self._trace(
                        state,
                        "guardrail",
                        "output_sanitization",
                        "ok" if soft_number_warning_only else "blocked",
                        details={"problems": problems, "soft_warning": soft_number_warning_only, **check_details},
                    )
                    detail_bits: list[str] = []
                    if check_details.get("unsupported_numbers"):
                        detail_bits.append("числа: " + ", ".join(check_details["unsupported_numbers"]))
                    if check_details.get("external_matches"):
                        detail_bits.append("ссылки/разметка: " + ", ".join(check_details["external_matches"][:2]))
                    if check_details.get("bidi_chars"):
                        detail_bits.append("bidi: " + ", ".join(check_details["bidi_chars"]))
                    if check_details.get("secret_leak"):
                        detail_bits.append("утечка секрета")
                    suffix = f" ({'; '.join(detail_bits)})" if detail_bits else ""
                    if soft_number_warning_only:
                        self.on_event(f"[шаг {state.step_counter}] предупреждение проверки чисел{suffix}")
                    else:
                        self.on_event(f"[стоп] Фильтр выхода заблокировал ответ: {', '.join(problems)}{suffix}")
                        result.final_text = "Не могу подтвердить ответ модели. Проверьте результаты инструментов."
                        result.stop_reason = "output_rejected"
                        state.final_text = result.final_text
                        state.stop_reason = result.stop_reason

            fail_reasons = (
                "llm_error",
                "step_limit",
                "max_tokens",
                "refusal",
                "tool_limit",
                "tool_repeat",
                "token_limit",
                "budget_limit",
                "time_limit",
                "output_rejected",
            )
            if (state.output_checks and not soft_number_warning_only) or result.stop_reason in fail_reasons:
                state.status = "failed"
                for action in state.actions:
                    if action.get("status") == "pending":
                        action["status"] = "cancelled"
            else:
                state.status = "waiting_approval" if any(a.get("status") == "pending" for a in state.actions) else "completed"

            self._checkpoint(state, "finalized")
            if self.checkpoints is not None:
                run_dur_ms = (time.monotonic() - run_t0) * 1000.0
                run_spans = self.checkpoints.list_traces(state.run_id, state.client_id)
                retries_cnt = sum(
                    1
                    for sp in run_spans
                    if sp.get("kind") == "llm" and (sp.get("details") or {}).get("will_retry")
                )
                blocks_cnt = sum(1 for sp in run_spans if sp.get("status") == "blocked")
                self.checkpoints.record_run_summary(
                    run_id=state.run_id,
                    client_id=state.client_id,
                    provider=self.cfg.provider,
                    model=self.cfg.model,
                    route=state.route or result.route,
                    status=state.status,
                    stop_reason=result.stop_reason,
                    steps=result.steps,
                    tool_calls=len(result.tool_calls),
                    tool_errors=sum(1 for c in result.tool_calls if c.is_error),
                    retries=retries_cnt,
                    tokens=result.tokens_used,
                    cost_rub=result.cost_rub,
                    duration_ms=run_dur_ms,
                    guardrail_blocks=blocks_cnt,
                    output_checks=list(state.output_checks),
                    user_request=state.user_request,
                )
                if otlp_endpoint_configured():
                    from .observability import to_otlp_payload

                    export_otlp_async(
                        to_otlp_payload(
                            state.run_id,
                            run_spans,
                            model=self.cfg.model,
                            provider=self.cfg.provider,
                        )
                    )
            return state, result
        finally:
            mcp_host.close()
