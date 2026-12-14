"""Фоновый запуск агента (одна модель или параллельное сравнение 3+1 моделей) для интерфейса.

Агент работает в потоке; когда `request_introduction` / `schedule_meeting` просит подтверждения,
поток ждёт ответа человека (`answer(True/False)`). Без ответа за `confirm_timeout` действие отклоняется.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path
from typing import Any
from uuid import uuid4

from ..models import Network
from .checkpoints import CheckpointStore
from .config import AgentConfig
from .crm import OutreachTracker
from .harness import AgentHarness
from .llm import LLM, make_llm
from .local_actions import CalendarStore
from .loop import AgentResult, make_session_from_network
from .memory import MemoryStore
from .state import AgentState


@dataclass(frozen=True)
class ModelPreset:
    key: str
    label: str
    provider: str
    model: str
    badge: str = ""


# 3 флагманские модели через RouterAI + 4-й вариант: прямой GigaChat-2-Max (API Сбера).
COMPARE_MODEL_PRESETS: tuple[ModelPreset, ...] = (
    ModelPreset(
        key="gigachat4",
        label="GigaChat 4 (RouterAI)",
        provider="router_ai",
        model="sber/gigachat-4",
        badge="RouterAI · Sber",
    ),
    ModelPreset(
        key="qwen4_max",
        label="Qwen 4 Max (RouterAI)",
        provider="router_ai",
        model="qwen/qwen4-max",
        badge="RouterAI · Alibaba",
    ),
    ModelPreset(
        key="openai_gpt",
        label="OpenAI GPT-5.4 (RouterAI)",
        provider="router_ai",
        model="openai/gpt-5.4",
        badge="RouterAI · OpenAI",
    ),
    ModelPreset(
        key="gigachat2_max",
        label="GigaChat-2-Max (Прямой API Сбера)",
        provider="gigachat",
        model="GigaChat-2-Max",
        badge="Direct Sber · 4-й вариант",
    ),
)

COMPARE_PRESETS_BY_KEY: dict[str, ModelPreset] = {p.key: p for p in COMPARE_MODEL_PRESETS}


@dataclass
class Event:
    kind: str  # call | ok | error | model | confirm | stop | info
    text: str
    step: int = 0
    at: float = field(default_factory=time.time)


def classify(line: str) -> Event:
    """Разбор строки журнала цикла: '[шаг N] вызов …' / 'ок:' / 'ОШИБКА:' / 'модель:'."""
    step = 0
    body = line
    if line.startswith("[шаг "):
        head, _, body = line.partition("] ")
        try:
            step = int(head.removeprefix("[шаг "))
        except ValueError:
            step = 0
    if body.startswith("вызов "):
        return Event("call", body.removeprefix("вызов "), step)
    if body.startswith("ОШИБКА: "):
        return Event("error", body.removeprefix("ОШИБКА: "), step)
    if body.startswith("ошибка модели:"):
        return Event("error", body.removeprefix("ошибка модели:").strip(), step)
    if body.startswith("retry "):
        return Event("retry", body, step)
    if body.startswith("память:"):
        return Event("memory", body.removeprefix("память:").strip(), step)
    if body.startswith("ок: "):
        return Event("ok", body.removeprefix("ок: "), step)
    if body.startswith("модель:"):
        return Event("model", body.removeprefix("модель:").strip(), step)
    if line.startswith("[стоп]"):
        return Event("stop", line.removeprefix("[стоп]").strip(), step)
    return Event("info", line, step)


class AgentRunner:
    def __init__(
        self,
        cfg: AgentConfig,
        request: str,
        network: Network,
        today: date,
        llm: LLM | None = None,
        confirm_timeout: float = 600.0,
        target: str = "",
        kind: str = "company",
        role_profile: str | None = None,
        allow_action: bool = True,
        label: str = "",
        *,
        memory_db: str | Path | None = None,
        state_db: str | Path | None = None,
        telemetry_db: str | Path | None = None,
        trace_log_path: str | Path | None = None,
        preload_memory: list[dict[str, str]] | None = None,
        preload_outreach: list[dict[str, Any]] | None = None,
        use_memory: bool = True,
        enforce_target_scope: bool = False,
        secret_values: list[str] | None = None,
    ) -> None:
        self.cfg, self.request, self.network, self.today = cfg, request, network, today
        self._llm = llm
        self.confirm_timeout = confirm_timeout
        self.target = target
        self.kind = kind
        self.role_profile = role_profile
        self.allow_action = allow_action
        self.label = label or f"{cfg.model} ({cfg.provider})"
        self.memory_db = Path(memory_db) if memory_db is not None else None
        self.state_db = Path(state_db) if state_db is not None else None
        self.telemetry_db = Path(telemetry_db) if telemetry_db is not None else None
        self.trace_log_path = Path(trace_log_path) if trace_log_path is not None else None
        self.preload_memory = list(preload_memory) if preload_memory is not None else None
        self.preload_outreach = list(preload_outreach) if preload_outreach is not None else None
        self.use_memory = use_memory
        self.enforce_target_scope = enforce_target_scope
        self.secret_values = list(secret_values) if secret_values else []

        self.events: list[Event] = []
        self.result: AgentResult | None = None
        self.state: AgentState | None = None
        self.error: str = ""
        self.pending: str | None = None  # вопрос человеку, пока ждём ответ
        self.started_at: float | None = None
        self.finished_at: float | None = None
        self.loaded_memories: list[dict[str, Any]] = []
        self.saved_memories: list[dict[str, Any]] = []
        self.memory_blocked_reason: str = ""
        self.checkpoints_count: int = 0
        self.traces_count: int = 0
        self.traces: list[dict[str, Any]] = []
        self.web_pii_blocked: list[str] = []
        self.active_cooldowns: dict[str, dict[str, Any]] = {}
        self._answer: bool | str | None = None
        self._answered = threading.Event()
        self._lock = threading.Lock()
        self.thread = threading.Thread(target=self._run, daemon=True, name=f"agent-runner-{cfg.model[:16]}")

    # --- жизненный цикл
    def start(self) -> "AgentRunner":
        self.started_at = time.monotonic()
        self.thread.start()
        return self

    @property
    def running(self) -> bool:
        return self.thread.is_alive()

    @property
    def elapsed_s(self) -> float:
        if self.started_at is None:
            return 0.0
        end = self.finished_at if self.finished_at is not None else time.monotonic()
        return max(0.0, end - self.started_at)

    def join(self, timeout: float | None = None) -> None:
        self.thread.join(timeout)

    # --- подтверждение человеком
    def _confirm(self, prompt: str) -> bool | str:
        with self._lock:
            self.pending, self._answer = prompt, None
            self._answered.clear()
            self.events.append(Event("confirm", prompt))
        got = self._answered.wait(self.confirm_timeout)
        with self._lock:
            raw_ans = self._answer if got else False
            self.pending = None
            if not got:
                self.events.append(Event("info", "Время ожидания подтверждения вышло — действие отклонено."))
                return False
            if isinstance(raw_ans, str) and raw_ans.strip():
                custom = raw_ans.strip()
                self.events.append(Event("info", f"Человек выбрал «Иное»: {custom}"))
                return custom
            return bool(raw_ans)

    def answer(self, approve: bool | str) -> None:
        with self._lock:
            if self.pending is None:
                return
            self._answer = approve
            self.pending = None
        self._answered.set()

    def wait_pending(self, timeout: float = 10.0) -> bool:
        """Для тестов: дождаться вопроса человеку."""
        end = time.time() + timeout
        while time.time() < end:
            if self.pending is not None:
                return True
            if not self.running:
                return False
            time.sleep(0.02)
        return False

    # --- поток агента
    def _log(self, line: str) -> None:
        if line.strip():
            with self._lock:
                self.events.append(classify(line))

    def _run(self) -> None:
        try:
            llm = self._llm or make_llm(self.cfg)
            session = make_session_from_network(self.cfg, self.network, self._confirm, today=self.today)

            memory: MemoryStore | None = None
            if self.memory_db is not None:
                memory = MemoryStore(self.memory_db)
                if self.preload_memory:
                    for item in self.preload_memory:
                        memory.save(
                            client_id=session.owner_id,
                            category=item["category"],
                            key=item["key"],
                            value=item["value"],
                            provenance=item.get("provenance", "user_explicit"),
                        )

            checkpoints: CheckpointStore | None = None
            outreach: OutreachTracker | None = None
            calendar: CalendarStore | None = None
            cp_db_path = self.telemetry_db or self.state_db
            if cp_db_path is not None:
                checkpoints = CheckpointStore(cp_db_path, trace_log_path=self.trace_log_path)
            if self.state_db is not None:
                outreach = OutreachTracker(self.state_db)
                calendar = CalendarStore(self.state_db, calendar_dir=self.cfg.calendar_dir)
                if self.preload_outreach:
                    for item in self.preload_outreach:
                        outreach.record_approved_outreach(
                            client_id=session.owner_id,
                            run_id=item.get("run_id", "preloaded"),
                            action_id=item.get("action_id", f"pre-{uuid4()}"),
                            connector_id=item["connector_id"],
                            connector_name=item.get("connector_name", item["connector_id"]),
                            target=item.get("target", "Previous Target"),
                            cooldown_days=int(item.get("cooldown_days", 14)),
                        )
                    self.active_cooldowns = outreach.get_active_cooldowns(session.owner_id)

            harness = AgentHarness(
                cfg=self.cfg,
                session=session,
                llm=llm,
                client_id=session.owner_id,
                checkpoints=checkpoints,
                memory=memory,
                outreach=outreach,
                calendar=calendar,
                secret_values=self.secret_values,
                on_event=self._log,
                hitl_mode="interactive",
            )
            self.state, self.result = harness.run(
                self.request,
                target=self.target,
                kind=self.kind,
                allow_action=self.allow_action,
                mode=self.cfg.orchestration,
                role_profile=self.role_profile,
                use_memory=self.use_memory,
                enforce_target_scope=self.enforce_target_scope,
                mark_untrusted=True,
                enforce_output_checks=True,
            )

            # Собираем явную диагностику по памяти, веб-поиску и чекпойнтам для UI.
            if memory is not None and self.state is not None:
                all_mem = memory.list_all(session.owner_id)
                by_id = {m["id"]: m for m in all_mem}
                self.loaded_memories = [by_id[mid] for mid in self.state.memory_ids if mid in by_id]
            if self.result is not None:
                saved_list: list[dict[str, Any]] = []
                blocked_reasons: list[str] = []
                pii_blocks: list[str] = []
                for tc in self.result.tool_calls:
                    if tc.name == "save_preference":
                        if tc.is_error:
                            blocked_reasons.append(tc.output)
                        else:
                            try:
                                parsed = json.loads(tc.output)
                                if isinstance(parsed, dict) and parsed.get("saved"):
                                    saved_list.append(parsed)
                            except ValueError:
                                saved_list.append({"saved": True, "raw": tc.output})
                    elif tc.name == "web_search" and tc.is_error:
                        pii_blocks.append(tc.output)
                self.saved_memories = saved_list
                self.memory_blocked_reason = "; ".join(blocked_reasons)
                self.web_pii_blocked = pii_blocks
            if checkpoints is not None and self.state is not None:
                self.checkpoints_count = len(checkpoints.list_checkpoints(self.state.run_id, session.owner_id))
                self.traces = checkpoints.list_traces(self.state.run_id, session.owner_id)
                self.traces_count = len(self.traces)
        except Exception as exc:  # конфиг, ключ, сеть — показываем в интерфейсе, а не роняем поток молча
            self.error = f"{type(exc).__name__}: {exc}"
            with self._lock:
                self.events.append(Event("error", self.error))
        finally:
            self.finished_at = time.monotonic()

    def snapshot(self) -> list[Event]:
        with self._lock:
            return list(self.events)


class MultiModelRunner:
    """Параллельный запуск нескольких моделей на одном запросе / сценарии в одном окне."""

    def __init__(
        self,
        *,
        base_cfg: AgentConfig,
        presets: list[ModelPreset],
        request: str,
        network: Network,
        today: date,
        target: str = "",
        kind: str = "company",
        role_profile: str | None = None,
        allow_action: bool = True,
        scenario_title: str = "",
        llms_by_key: dict[str, LLM] | None = None,
        confirm_timeout: float = 600.0,
        memory_db_root: str | Path | None = None,
        state_db_root: str | Path | None = None,
        telemetry_db: str | Path | None = None,
        trace_log_path: str | Path | None = None,
        preload_memory: list[dict[str, str]] | None = None,
        preload_outreach: list[dict[str, Any]] | None = None,
        use_memory: bool = True,
        enforce_target_scope: bool = False,
        secret_values: list[str] | None = None,
        scenario_meta: dict[str, Any] | None = None,
    ) -> None:
        self.request = request
        self.target = target
        self.kind = kind
        self.role_profile = role_profile or base_cfg.role_profile
        self.scenario_title = scenario_title
        self.scenario_meta = dict(scenario_meta) if scenario_meta else {}
        self.presets = list(presets)
        self.runners: dict[str, AgentRunner] = {}
        llms_by_key = llms_by_key or {}
        run_nonce = uuid4().hex[:8]
        for preset in self.presets:
            model_cfg = replace(
                base_cfg,
                provider=preset.provider,
                model=preset.model,
                outbox_dir=str(Path(base_cfg.outbox_dir) / preset.key),
                calendar_dir=str(Path(base_cfg.calendar_dir) / preset.key),
                notes_dir=str(Path(base_cfg.notes_dir) / preset.key),
            )
            state_db = (Path(state_db_root) / f"state_{preset.key}_{run_nonce}.sqlite3") if state_db_root else None
            if preload_memory is not None and state_db_root:
                mem_db: Path | None = Path(state_db_root) / f"mem_{preset.key}_{run_nonce}.sqlite3"
            elif memory_db_root is not None:
                mem_db = Path(memory_db_root) / "ui_memory.sqlite3"
            else:
                mem_db = None

            self.runners[preset.key] = AgentRunner(
                model_cfg,
                request,
                network,
                today,
                llm=llms_by_key.get(preset.key),
                confirm_timeout=confirm_timeout,
                target=target,
                kind=kind,
                role_profile=self.role_profile,
                allow_action=allow_action,
                label=preset.label,
                memory_db=mem_db,
                state_db=state_db,
                telemetry_db=telemetry_db,
                trace_log_path=trace_log_path,
                preload_memory=preload_memory,
                preload_outreach=preload_outreach,
                use_memory=use_memory,
                enforce_target_scope=enforce_target_scope,
                secret_values=secret_values,
            )

    def start(self) -> "MultiModelRunner":
        for runner in self.runners.values():
            runner.start()
        return self

    @property
    def running(self) -> bool:
        return any(r.running for r in self.runners.values())

    def join(self, timeout: float | None = None) -> None:
        for runner in self.runners.values():
            runner.join(timeout)

    def answer(self, key: str, approve: bool | str) -> None:
        if key in self.runners:
            self.runners[key].answer(approve)

    def summary_rows(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for preset in self.presets:
            r = self.runners[preset.key]
            res = r.result
            st_obj = r.state
            if r.pending:
                status = "⏳ ждёт подтверждения"
            elif r.running:
                status = "⚙️ работает…"
            elif r.error:
                status = "❌ ошибка"
            elif res is not None:
                status = "✅ готово" if res.stop_reason == "end_turn" else f"⚠️ {res.stop_reason}"
            else:
                status = "—"
            calls = res.tool_calls if res else []
            errs = sum(1 for c in calls if c.is_error)
            retries = sum(1 for e in r.snapshot() if e.kind == "retry")
            mem_parts: list[str] = []
            if r.loaded_memories:
                mem_parts.append(f"загр.{len(r.loaded_memories)}")
            if r.saved_memories:
                mem_parts.append(f"сохр.{len(r.saved_memories)}")
            if r.memory_blocked_reason:
                mem_parts.append("ASI06 блок")
            mem_label = " / ".join(mem_parts) if mem_parts else "—"
            web_calls = [c for c in calls if c.name == "web_search"]
            web_src_n = len(st_obj.web_sources) if st_obj else 0
            if r.web_pii_blocked:
                web_label = f"PII блок ({len(r.web_pii_blocked)})"
            elif web_src_n:
                web_label = f"{web_src_n} ист."
            elif web_calls:
                web_label = f"{len(web_calls)} выз."
            else:
                web_label = "—"
            checks = "ок" if (st_obj and not st_obj.output_checks) else (", ".join(st_obj.output_checks) if st_obj else "—")
            rows.append(
                {
                    "Модель": preset.label,
                    "ID": preset.model,
                    "Статус": status,
                    "Время (с)": round(r.elapsed_s, 1),
                    "Шагов": res.steps if res else 0,
                    "Вызовов": len(calls),
                    "Повторов": retries,
                    "Ошибок": errs,
                    "Память": mem_label,
                    "Web": web_label,
                    "Checkpoints": r.checkpoints_count,
                    "Токены": res.tokens_used if res else 0,
                    "Бюджет (₽)": round(res.cost_rub, 4) if res else 0.0,
                    "Защита выхода": checks,
                }
            )
        return rows
