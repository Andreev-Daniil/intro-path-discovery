"""Конфиг агента (TOML). Провайдер и модель меняются здесь, код не трогаем.

Секретов в конфиге нет: ключ Anthropic берётся из окружения (`ANTHROPIC_API_KEY`) или из
профиля `ant auth login`; SEC_USER_AGENT — из `.env`.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, fields
from pathlib import Path

PROVIDERS = ("router_ai", "openai_compatible", "anthropic", "gigachat", "scripted")
ENRICHMENT = ("snapshot", "live")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
ORCHESTRATION_MODES = ("agent", "workflow", "auto")
MCP_MODES = ("inprocess", "stdio")
ROLE_PROFILES = ("bd_founder", "recruiter", "job_seeker")
WEB_SEARCH_MODES = ("live", "snapshot", "disabled")


@dataclass(frozen=True)
class AgentConfig:
    provider: str = "openai_compatible"
    model: str = "sber/gigachat-4"
    api_key_env: str = "API_KEY"  # ИМЯ переменной окружения с ключом (сам ключ в конфиг не пишем)
    base_url_env: str = "API_LINK"  # имя переменной с адресом API, например https://routerai.ru/api/v1
    credentials_env: str = "GIGACHAT_CREDENTIALS"  # имя переменной с Basic-ключом GigaChat
    scope_env: str = "GIGACHAT_SCOPE"  # имя переменной со scope (GIGACHAT_API_PERS и т.п.)
    gigachat_scope: str = "GIGACHAT_API_PERS"
    oauth_url: str = "https://ngw.devices.sberbank.ru:9443/api/v2/oauth"
    gigachat_api_url: str = "https://gigachat.devices.sberbank.ru/api/v1"
    effort: str = "medium"
    fallbacks: bool = True  # серверный запасной маршрут при отказе классификатора безопасности
    max_tokens: int = 16000
    request_timeout_s: float = 120.0
    max_steps: int = 8  # лимит шагов цикла «модель → инструменты»
    max_tool_calls: int = 10  # общий лимит вызовов инструментов за запуск
    max_repeated_calls: int = 2  # максимум одинаковых вызовов подряд
    max_total_tokens: int = 64000  # жёсткий лимит токенов на один запуск
    max_run_duration_s: float = 180.0  # общий wall-clock лимит выполнения запуска (сек)
    max_cost_rub: float = 50.0  # жёсткий денежный бюджет на один запуск (руб)
    price_input_rub_per_1m: float = 150.0  # тариф за 1M входных токенов (руб)
    price_output_rub_per_1m: float = 450.0  # тариф за 1M выходных токенов (руб)
    llm_max_retries: int = 0  # технические повторы при 429/5xx/таймауте в GigaChat
    tool_timeout_s: float = 20.0  # таймаут одного вызова инструмента
    result_max_chars: int = 6000  # ограничение размера результата инструмента
    context_max_chars: int = 24000  # порог сжатия краткосрочного контекста
    max_intro_requests: int = 3  # сколько запросов на знакомство можно поставить за сессию
    max_eval_iterations: int = 2  # лимит итераций цикла Evaluator-Optimizer
    orchestration: str = "agent"  # agent | workflow | auto (Workflow-first)
    mcp_mode: str = "inprocess"  # inprocess | stdio
    role_profile: str = "bd_founder"  # bd_founder | recruiter | job_seeker
    web_search_mode: str = "live"  # live | snapshot | disabled
    web_snapshots_dir: str = "data/demo/web_snapshots"
    connector_cooldown_days: int = 14  # защита контактов от «выгорания» (дней)
    enable_double_optin_kit: bool = True  # генерация ask + forwardable blurb + follow-up + talking points
    enable_memory: bool = False  # долгосрочная память (SQLite + OWASP ASI06)
    enable_subagents: bool = False  # Read-Only субагент-аналитик + Handoff
    enable_evaluator: bool = False  # цикл Generator-Evaluator для черновиков/ответов
    network: str = "data/demo/network.json"
    targets_dir: str = "data/demo/targets"
    outbox_dir: str = "data/outbox"
    calendar_dir: str = "data/calendar"
    notes_dir: str = "data/notes"
    enable_local_actions: bool = True  # локальный календарь (.ics), follow-up и заметки (с HITL)
    enrichment: str = "live"  # live — онлайн (SEC EDGAR/OpenAlex/Crossref); snapshot — только офлайн-снимки
    fallback_to_snapshot: bool = True  # при сбое онлайн-источника или пустом ответе взять офлайн-снимок
    simulate_enrichment_failures: int = 0  # для демо: первые N вызовов обогащения падают по таймауту
    script: str = ""  # для provider = "scripted": JSON со сценарием ответов модели

    def validate(self) -> "AgentConfig":
        if self.provider not in PROVIDERS:
            raise ValueError(f"provider {self.provider!r}: допустимо {', '.join(PROVIDERS)}")
        if self.enrichment not in ENRICHMENT:
            raise ValueError(f"enrichment {self.enrichment!r}: допустимо {', '.join(ENRICHMENT)}")
        if self.effort not in EFFORTS:
            raise ValueError(f"effort {self.effort!r}: допустимо {', '.join(EFFORTS)}")
        if self.orchestration not in ORCHESTRATION_MODES:
            raise ValueError(f"orchestration {self.orchestration!r}: допустимо {', '.join(ORCHESTRATION_MODES)}")
        if self.mcp_mode not in MCP_MODES:
            raise ValueError(f"mcp_mode {self.mcp_mode!r}: допустимо {', '.join(MCP_MODES)}")
        if self.role_profile not in ROLE_PROFILES:
            raise ValueError(f"role_profile {self.role_profile!r}: допустимо {', '.join(ROLE_PROFILES)}")
        if self.web_search_mode not in WEB_SEARCH_MODES:
            raise ValueError(f"web_search_mode {self.web_search_mode!r}: допустимо {', '.join(WEB_SEARCH_MODES)}")
        if self.connector_cooldown_days < 0:
            raise ValueError("connector_cooldown_days должен быть >= 0")
        if not 1 <= self.max_steps <= 50:
            raise ValueError("max_steps должен быть от 1 до 50")
        if self.max_tool_calls < 1 or self.max_repeated_calls < 1:
            raise ValueError("max_tool_calls и max_repeated_calls должны быть >= 1")
        if self.max_total_tokens < 100:
            raise ValueError("max_total_tokens должен быть >= 100")
        if self.max_run_duration_s <= 0 or self.max_cost_rub <= 0:
            raise ValueError("max_run_duration_s и max_cost_rub должны быть положительными")
        if self.llm_max_retries < 0 or self.max_eval_iterations < 1:
            raise ValueError("llm_max_retries >= 0 и max_eval_iterations >= 1")
        if self.tool_timeout_s <= 0 or self.request_timeout_s <= 0:
            raise ValueError("таймауты должны быть положительными")
        if self.result_max_chars < 200 or self.context_max_chars < 500:
            raise ValueError("result_max_chars слишком мал (минимум 200)")
        if self.provider == "scripted" and not self.script:
            raise ValueError("для provider = scripted нужен путь script")
        if self.provider == "gigachat":
            if not self.oauth_url.startswith("https://") or not self.gigachat_api_url.startswith("https://"):
                raise ValueError("oauth_url и gigachat_api_url должны начинаться с https://")
        return self


def load_config(path: str | Path | None) -> AgentConfig:
    if path is None:
        return AgentConfig().validate()
    data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    known = {f.name for f in fields(AgentConfig)}
    unknown = set(data) - known
    if unknown:
        raise ValueError(f"{path}: неизвестные ключи конфига: {', '.join(sorted(unknown))}")
    return AgentConfig(**data).validate()
