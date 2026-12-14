"""Структурированное состояние агента, бюджеты, taint-трекинг (Правило двух) и трассы."""

from __future__ import annotations

import time
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from .config import AgentConfig
from .llm import Usage


class BudgetState(BaseModel):
    """Учёт шагов, вызовов, токенов, времени и стоимости (в рублях) на один запуск."""

    model_config = ConfigDict(extra="forbid")

    steps: int = 0
    tool_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cost_rub: float = 0.0
    started_at: float = Field(default_factory=time.time)

    def add_usage(self, usage: Usage | None, cfg: AgentConfig, *, fallback_chars: int = 0) -> None:
        if usage is not None and (usage.prompt_tokens or usage.completion_tokens or usage.total_tokens):
            p = max(0, usage.prompt_tokens)
            c = max(0, usage.completion_tokens)
            t = max(p + c, usage.total_tokens)
        elif fallback_chars > 0:
            # Консервативная оценка (~4 символа на токен), если провайдер не прислал usage.
            p = max(1, fallback_chars // 4)
            c = 0
            t = p
        else:
            return
        self.prompt_tokens += p
        self.completion_tokens += c
        self.total_tokens += t
        delta_cost = (
            (p / 1_000_000.0) * cfg.price_input_rub_per_1m
            + (c / 1_000_000.0) * cfg.price_output_rub_per_1m
        )
        self.cost_rub = round(self.cost_rub + delta_cost, 6)

    def elapsed_s(self, now: float | None = None) -> float:
        return max(0.0, (now if now is not None else time.time()) - self.started_at)

    def check_limits(self, cfg: AgentConfig, *, now: float | None = None) -> str | None:
        """Возвращает код превышенного лимита или None, если всё в пределах бюджета."""
        if self.total_tokens > cfg.max_total_tokens:
            return "token_limit"
        if self.cost_rub > cfg.max_cost_rub:
            return "budget_limit"
        if self.elapsed_s(now) > cfg.max_run_duration_s:
            return "time_limit"
        return None


class TaintState(BaseModel):
    """Отслеживание Правила двух (Meta):
    (A) недоверенный внешний/пользовательский текст,
    (B) доступ к приватным данным клиента,
    (C) запись во внешний мир / долгосрочную память.
    """

    model_config = ConfigDict(extra="forbid")

    read_untrusted: bool = False
    read_private: bool = False
    untrusted_sources: list[str] = Field(default_factory=list)
    private_sources: list[str] = Field(default_factory=list)

    def mark_untrusted(self, source: str) -> None:
        self.read_untrusted = True
        if source not in self.untrusted_sources:
            self.untrusted_sources.append(source)

    def mark_private(self, source: str) -> None:
        self.read_private = True
        if source not in self.private_sources:
            self.private_sources.append(source)

    @property
    def rule_of_two_active(self) -> bool:
        """True, если в сессии уже есть (A) недоверенные данные и (B) приватные данные."""
        return self.read_untrusted and self.read_private


class TraceSpan(BaseModel):
    """Один структурированный шаг аудита (LLM, инструмент, MCP, субагент, guardrail, checkpoint)."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(default_factory=lambda: str(uuid4()))
    run_id: str
    client_id: str = "default"
    step: int = 0
    kind: Literal[
        "llm",
        "tool",
        "mcp",
        "subagent",
        "guardrail",
        "checkpoint",
        "memory",
        "workflow",
        "evaluator",
        "router",
    ]
    name: str
    status: Literal["ok", "error", "blocked", "skipped"] = "ok"
    duration_ms: float = 0.0
    tokens: int = 0
    cost_rub: float = 0.0
    details: dict[str, Any] = Field(default_factory=dict)
    created_at: float = Field(default_factory=time.time)


class AgentState(BaseModel):
    """Рабочая память агента (сохраняется в SQLite Checkpoints после каждого шага)."""

    model_config = ConfigDict(extra="forbid")

    run_id: str = Field(default_factory=lambda: str(uuid4()))
    client_id: str = "default"
    status: Literal["running", "waiting_approval", "completed", "failed", "interrupted"] = "running"
    orchestration_mode: Literal["agent", "workflow", "auto"] = "agent"
    role_profile: str = "bd_founder"
    route: str = ""
    phase: str = "init"
    step_counter: int = 0
    user_request: str = ""
    target: str = ""
    kind: Literal["company", "person", ""] = ""
    allow_action: bool = False
    messages: list[dict[str, Any]] = Field(default_factory=list)
    enriched_target: dict[str, Any] | None = None
    web_intel: dict[str, Any] | None = None
    web_sources: list[dict[str, Any]] = Field(default_factory=list)
    eligible_connectors: list[str] = Field(default_factory=list)
    search_summary: dict[str, Any] | None = None
    draft_candidate: dict[str, Any] | None = None
    eval_feedback: list[str] = Field(default_factory=list)
    memory_ids: list[str] = Field(default_factory=list)
    taint: TaintState = Field(default_factory=TaintState)
    budget: BudgetState = Field(default_factory=BudgetState)
    actions: list[dict[str, Any]] = Field(default_factory=list)
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    output_checks: list[str] = Field(default_factory=list)
    output_check_details: dict[str, Any] = Field(default_factory=dict)
    final_text: str = ""
    stop_reason: str = ""
    error: str = ""
    created_at: float = Field(default_factory=time.time)
    updated_at: float = Field(default_factory=time.time)

    def touch(self, phase: str | None = None) -> None:
        if phase is not None:
            self.phase = phase
        self.updated_at = time.time()
