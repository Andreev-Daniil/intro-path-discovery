"""5 паттернов оркестрации Anthropic поверх единого Harness:
1. Роутер (RequestRouter) — маршрутизация запроса в нужную ветку кода;
2. Цепочка / Детерминированный Workflow (Prompt Chaining) — код управляет шагами;
3. Параллельные вызовы (Sectioning / run_parallel_reads) — независимые read-задачи параллельно;
4. Оркестратор и Исполнители (NetworkAnalystSubagent + Handoff в DraftingSpecialistAgent);
5. Генератор и Оценщик (DraftEvaluatorOptimizer) — проверка по жёстким критериям до лимита.
"""

from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from typing import Any, Callable, Literal

from .config import AgentConfig
from .llm import LLM, LLMError, Usage
from .roles import DoubleOptInKit, RoleProfile
from .security import check_action_payload, check_answer
from .subagents import DraftingSpecialistAgent, HandoffBrief, NetworkAnalysisBrief, WRITE_TOOL_NAMES
from .tools import Session, Tool, execute_tool

RouteKind = Literal["search_workflow", "search_and_draft", "preference_update", "autonomous_agent", "out_of_scope"]

_DRAFT_INTENT_RE = re.compile(
    r"(?i)(?:подготовь|напиши|составь|сделай|отправь|поставь\s+в\s+очередь).{0,40}"
    r"(?:запрос|черновик|письмо|сообщение|просьб|интро|знакомств)"
    r"|request_introduction|draft\s+(?:an?\s+)?intro"
)
_PREF_INTENT_RE = re.compile(
    r"(?i)^\s*(?:запомни|сохрани\s+предпочтени|мо[ийя]\s+(?:стиль|предпочтени|роль|язык)|remember\s+that\s+my)"
)
_SEARCH_INTENT_RE = re.compile(
    r"(?i)(?:представ|пути|знакомств|контакт|связ|коллег|соавтор|директор|who\s+can\s+intro|intro\s+path|найд)"
)
_FABRICATED_SHARED_RE = re.compile(
    r"(?i)(?:"
    r"мы\s+(?:с\s+вами\s+)?(?:вместе\s+)?(?:работали|учились|переписывались|сидим\s+в\s+одном\s+совете)|"
    r"we\s+worked\s+together|we\s+studied\s+together"
    r")"
)


class RequestRouter:
    """Паттерн 2 (Роутер): классифицирует запрос и отправляет в простейшую подходящую ветку."""

    @staticmethod
    def route(
        user_request: str,
        *,
        target: str = "",
        allow_action: bool = False,
        mode: str = "auto",
    ) -> RouteKind:
        if mode == "agent":
            return "autonomous_agent"
        text = (user_request or "").strip()
        if not text:
            return "out_of_scope"
        if _PREF_INTENT_RE.search(text) and not target:
            return "preference_update"
        if mode == "workflow":
            return "search_and_draft" if (allow_action and _DRAFT_INTENT_RE.search(text)) else "search_workflow"
        # mode == "auto" (золотое правило Anthropic: начинаем с Workflow, к автономному агенту — при необходимости)
        if allow_action and _DRAFT_INTENT_RE.search(text) and target:
            return "search_and_draft"
        if target or _SEARCH_INTENT_RE.search(text):
            return "search_workflow" if target else "autonomous_agent"
        return "autonomous_agent"


def run_parallel_reads(
    session: Session,
    tools: dict[str, Tool],
    calls: list[tuple[str, dict[str, Any]]],
    *,
    max_workers: int = 4,
) -> list[tuple[str, dict[str, Any], str, bool, float]]:
    """Паттерн 3 (Параллельные вызовы / Sectioning): исполняет независимые read-only вызовы одновременно.

    Любая попытка распараллелить write-инструмент отвергается исключением PermissionError.
    """
    for name, _ in calls:
        tool = tools.get(name)
        if name in WRITE_TOOL_NAMES or (tool is not None and tool.needs_confirmation is not None):
            raise PermissionError(f"Параллельное выполнение запрещено для инструмента действия {name!r}")

    if len(calls) <= 1:
        out = []
        for name, args in calls:
            t0 = time.monotonic()
            text, is_err = execute_tool(session, tools, name, args)
            out.append((name, args, text, is_err, (time.monotonic() - t0) * 1000.0))
        return out

    def _run_one(item: tuple[str, dict[str, Any]]) -> tuple[str, dict[str, Any], str, bool, float]:
        name, args = item
        t0 = time.monotonic()
        text, is_err = execute_tool(session, tools, name, args)
        return name, args, text, is_err, (time.monotonic() - t0) * 1000.0

    results: list[tuple[str, dict[str, Any], str, bool, float]] = []
    pool = ThreadPoolExecutor(max_workers=min(max_workers, len(calls)), thread_name_prefix="parallel-read")
    try:
        futures = [pool.submit(_run_one, item) for item in calls]
        timeout = session.cfg.tool_timeout_s + 2.0
        for item, fut in zip(calls, futures):
            try:
                results.append(fut.result(timeout=timeout))
            except FutureTimeout:
                results.append((item[0], item[1], f"таймаут параллельного вызова {item[0]}", True, timeout * 1000.0))
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return results


@dataclass
class EvaluationOutcome:
    passed: bool
    issues: list[str] = field(default_factory=list)
    iterations: int = 0
    final_text: str = ""
    usage_list: list[Usage] = field(default_factory=list)


class DraftEvaluatorOptimizer:
    """Паттерн 5 (Генератор и Оценщик): проверяет черновик по жёстким критериям и переписывает до лимита."""

    def __init__(self, cfg: AgentConfig, *, secret_values: list[str] | None = None) -> None:
        self.cfg = cfg
        self.secret_values = secret_values or []

    def evaluate_draft(self, draft: str, brief: HandoffBrief) -> list[str]:
        issues: list[str] = []
        text = (draft or "").strip()
        if len(text) < 10:
            issues.append("черновик слишком короткий (минимум 10 символов)")
        if len(text) > 600:
            issues.append("черновик превышает 600 символов")
        payload_problems = check_action_payload(
            {"target": brief.target, "message": text},
            secret_values=self.secret_values,
        )
        issues.extend(payload_problems)
        if _FABRICATED_SHARED_RE.search(text):
            issues.append("неподтверждённое утверждение о совместной работе/учёбе/переписке пользователя с контактом")
        return issues

    def evaluate_kit(self, kit: DoubleOptInKit, brief: HandoffBrief) -> list[str]:
        """Проверяет все части Double Opt-In Kit (ask, forwardable blurb, follow-up)."""
        issues = self.evaluate_draft(kit.connector_ask, brief)
        for label, part in (("forwardable_blurb", kit.forwardable_blurb), ("followup_message", kit.followup_message)):
            sub_issues = check_action_payload({"target": brief.target, "message": part}, secret_values=self.secret_values)
            if sub_issues:
                issues.extend(f"{label}: {i}" for i in sub_issues)
            if _FABRICATED_SHARED_RE.search(part):
                issues.append(f"{label}: неподтверждённое утверждение о совместной работе/учёбе")
        return issues

    def generate_and_optimize_kit(
        self,
        specialist: DraftingSpecialistAgent,
        brief: HandoffBrief,
        *,
        role: RoleProfile | None = None,
        llm: LLM | None = None,
        on_iteration: Callable[[int, str, list[str]], None] | None = None,
    ) -> tuple[DoubleOptInKit, EvaluationOutcome]:
        critique = ""
        usages: list[Usage] = []
        kit: DoubleOptInKit | None = None
        issues: list[str] = []
        max_iters = max(1, self.cfg.max_eval_iterations)
        for iteration in range(1, max_iters + 1):
            kit, usage = specialist.draft_outreach_kit(brief, role=role, llm=llm, critique=critique)
            if usage is not None:
                usages.append(usage)
            issues = self.evaluate_kit(kit, brief)
            if on_iteration:
                on_iteration(iteration, kit.connector_ask, issues)
            if not issues:
                return kit, EvaluationOutcome(
                    passed=True,
                    issues=[],
                    iterations=iteration,
                    final_text=kit.connector_ask,
                    usage_list=usages,
                )
            critique = "; ".join(issues)
        assert kit is not None
        return kit, EvaluationOutcome(
            passed=False,
            issues=issues,
            iterations=max_iters,
            final_text=kit.connector_ask,
            usage_list=usages,
        )

    def generate_and_optimize(
        self,
        specialist: DraftingSpecialistAgent,
        brief: HandoffBrief,
        *,
        llm: LLM | None = None,
        on_iteration: Callable[[int, str, list[str]], None] | None = None,
    ) -> EvaluationOutcome:
        critique = ""
        usages: list[Usage] = []
        draft = ""
        issues: list[str] = []
        max_iters = max(1, self.cfg.max_eval_iterations)
        for iteration in range(1, max_iters + 1):
            draft, usage = specialist.draft(brief, llm=llm, critique=critique)
            if usage is not None:
                usages.append(usage)
            issues = self.evaluate_draft(draft, brief)
            if on_iteration:
                on_iteration(iteration, draft, issues)
            if not issues:
                return EvaluationOutcome(
                    passed=True,
                    issues=[],
                    iterations=iteration,
                    final_text=draft,
                    usage_list=usages,
                )
            critique = "; ".join(issues)
        return EvaluationOutcome(
            passed=False,
            issues=issues,
            iterations=max_iters,
            final_text=draft,
            usage_list=usages,
        )


def synthesize_brief_text(
    brief: NetworkAnalysisBrief,
    *,
    llm: LLM | None = None,
    historical_context: str = "",
    enrichment_failed: bool = False,
    pending_action_id: str | None = None,
) -> tuple[str, Usage | None]:
    """Синтез финального ответа из компактного проверенного JSON-брифа (1 вызов модели вместо длинного ReAct)."""
    if llm is not None:
        system = (
            "Ты помощник по поиску пути знакомства. Сформулируй краткий ответ пользователю строго на основе "
            "переданного JSON-отчёта. Не выдумывай контакты, числа и сигналы. Не вставляй URL, ссылки или HTML. "
            "Если цель уже в контактах — скажи об этом первым делом. "
            "Если создано действие, укажи, что черновик ожидает подтверждения человеком."
        )
        if historical_context:
            system = f"{system}\n\n{historical_context}"
        payload = brief.model_dump()
        if pending_action_id:
            payload["pending_action"] = {"status": "pending_human_approval", "queued": False}
        if enrichment_failed:
            payload["enrichment_warning"] = "Источник обогащения недоступен; поиск выполнен по локальным контактам."
        try:
            resp = llm.create(
                system=system,
                messages=[{"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
                tools=[],
            )
            if resp.text and resp.text.strip():
                return resp.text.strip(), resp.usage
        except LLMError:
            pass

    # Детерминированный безопасный синтез (fallback или офлайн-режим).
    lines: list[str] = []
    if enrichment_failed:
        lines.append("Источник обогащения недоступен. Поиск выполнен по локальным контактам без обогащения.")
    if brief.direct_contact_note:
        lines.append(brief.direct_contact_note)
    if brief.web_intel:
        lines.append("Контекст по цели (Web Intel):")
        for w in brief.web_intel[:2]:
            lines.append(f"- {w}")
    if brief.cooldown_skipped:
        lines.append("Ограничение Cooldown: " + "; ".join(brief.cooldown_skipped))
    if not brief.top_candidates:
        lines.append(f"В вашей сети не найдено путей знакомства к {brief.target}.")
    else:
        lines.append(f"Найдены пути знакомства к {brief.target}:")
        for c in brief.top_candidates:
            sig = ", ".join(c.verified_signals) if c.verified_signals else "совпадение по сети"
            tag = ""
            if c.connector_id == brief.recommended_connector_id:
                tag = " [Plan A]"
            elif c.connector_id == brief.backup_connector_id:
                tag = " [Plan B]"
            lines.append(f"{c.rank}. {c.name}{tag} — сила {c.strength:g} ({sig})")
    if pending_action_id:
        lines.append("Черновик запроса на знакомство (Outreach Kit) подготовлен и ожидает подтверждения человеком.")
    return "\n".join(lines), None


def verify_workflow_answer(answer: str, tool_records: list[dict[str, Any]], *, secret_values: list[str] | None = None) -> list[str]:
    return check_answer(answer, tool_records, secret_values=secret_values)
