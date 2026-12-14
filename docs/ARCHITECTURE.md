# Архитектура промышленного ИИ-агента `intro_paths` (стандарты 2025–2026)

Система спроектирована по принципу **«код (Harness) управляет моделью, а не наоборот»** в соответствии с гайдлайнами Anthropic, Meta (Rule of Two) и OWASP Agentic Security (ASI06).

---

## 1. Анатомия системы: Harness, MCP и Checkpoints

| Слой | Реализация | Что делает |
|---|---|---|
| **API / Клиенты** | `service.py`, `cli.py`, `app.py`, `agent/runner.py` | Авторизация по Bearer-токенам (`client_id` берётся из токена, не из промпта), единый вход в `AgentHarness`. |
| **Harness (Обвязка)** | `agent/harness.py`, `agent/loop.py`, `agent/state.py` | Сборка контекста, валидация аргументов (JSON Schema + Pydantic `extra="forbid"`), права и Правило двух, лимиты (шаги, вызовы, токены, время, бюджет ₽), технические retry, трассировка `traces`. |
| **MCP (Read-Only)** | `agent/mcp_server.py`, `agent/mcp_client.py`, `sources/web_search.py` | Стандартный JSON-RPC 2.0 сервер (`intro-paths mcp-server`) с минимальными привилегиями: `enrich_target`, `find_intro_paths` и `web_search` (гибридный поиск `Tavily`/`Brave` → `DuckDuckGo+Wikipedia` → офлайн-снимки). Секреты (`.env`) и сеть изолированы на сервере; **PII Leak Guard** запрещает отправку имён приватных контактов в веб-поиск. |
| **Роли и CRM-аутрич** | `agent/roles.py`, `agent/crm.py` | Профили ролей (`bd_founder` — флагманский Warm-Intro & Deal Intelligence Copilot, `recruiter`, `job_seeker`), **Double Opt-In Outreach Kit** (просьба + пересылаемый абзац + фоллоу-ап + talking points), таблица `outreach_tracker` с **Connector Cooldown Guard** и автопереключением на Plan B. |
| **Checkpoints (State)** | `agent/checkpoints.py` | SQLite-таблицы `checkpoints` и `traces`. Снимок `AgentState` сохраняется после каждого шага/фазы. Прерванный запуск возобновляется через `POST /runs/{run_id}/resume`. |

---

## 2. Оркестрация: Workflow-first (5 паттернов Anthropic)

Режим `orchestration = "auto"` в [config/agent.toml](../config/agent.toml) следует правилу *«начинай с Workflow, переходи к автономному агенту только при необходимости»*:

1. **Роутер (`RequestRouter`):** классифицирует запрос в ветку `search_workflow`, `search_and_draft`, `preference_update`, `autonomous_agent` или `out_of_scope`.
2. **Цепочка (`Prompt Chaining`):** детерминированный пайплайн в `AgentHarness._run_workflow` (обогащение с retry → поиск → аналитика → синтез/черновик → санитизация). Модель участвует только в 1–2 шагах.
3. **Параллельные вызовы (`run_parallel_reads`):** независимые read-only вызовы выполняются параллельно (write-инструменты запрещены к распараллеливанию на уровне кода).
4. **Оркестратор и субагенты (`subagents.py`):**
   - `NetworkAnalystSubagent` работает в чистом окне без истории диалога и без write-инструментов (попытка выдать write-инструмент бросает `PermissionError`), возвращая компактный JSON `NetworkAnalysisBrief`.
   - `Handoff` передаёт составителю `DraftingSpecialistAgent` только проверенную сводку `HandoffBrief`.
5. **Генератор и Оценщик (`DraftEvaluatorOptimizer`):** проверяет черновик на groundedness, отсутствие выдуманных совместных фактов («мы работали вместе»), EchoLeak и длину, итеративно исправляя до `max_eval_iterations`.

---

## 3. Многоуровневая защита (Defense in Depth)

1. **Разделение прав и Правило двух (Meta):** `TaintState` отслеживает `(A) read_untrusted` и `(B) read_private`. При активном `(A + B)` автономное выполнение `(C)` заблокировано `RuleOfTwoPolicy`: допустима только инертная `pending`-карточка.
2. **Изоляция аргументов:** `client_id`, `owner_id` и сеть контактов подставляются Harness из сессии/токена.
3. **Human-in-the-Loop:** подтверждение отдельным `approval_token` через `POST /confirm` или `POST /runs/{run_id}/actions/{action_id}/decision` с проверкой владельца, `action_id`, TTL и атомарной транзакцией SQLite.
4. **Санитизация выхода и черновиков (`security.py`):** блокировка EchoLeak (URL, markdown-картинки, `data:`, `javascript:`, HTML, обфусцированные домены), невидимых bidi/zero-width символов, утечек внутренних тегов и секретов, неподтверждённых чисел.
5. **Жёсткие лимиты в коде:** `max_steps`, `max_tool_calls`, `max_repeated_calls`, `max_total_tokens`, `max_run_duration_s`, `max_cost_rub`.

---

## 4. 3-уровневая память и защита от OWASP ASI06

- **Краткосрочная (`memory.py`, `security.py`):** Spotlighting случайным тегом `<data-HEX>` с экранированием закрывающих тегов; `minimize_tool_output` + `compact_messages` для сжатия контекста.
- **Рабочая (`checkpoints.py`):** пошаговые чекпойнты в SQLite + `Idempotency-Key` на `/runs` и `/runs/{id}/resume` + уникальный `action_id` в `outbox`.
- **Долгосрочная (`MemoryStore`):** таблица `client_memory` в SQLite с локальным гибридным векторно-лексическим поиском (`numpy` cosine). Защита от отравления (OWASP ASI06):
  - Разрешённый `provenance`: только `user_explicit` или `code_verified`.
  - `save_preference` блокируется при активном `taint.read_untrusted` (нельзя отравить память из результата поиска).
  - Инъекционные директивы и ссылки отклоняются при записи (`POST /memory` → 400).
  - При загрузке в контекст память оборачивается в `<historical-context priority="low">`.

---

## 5. Evals как часть системы

- **YAML-сценарии регрессии:** [evals/scenarios.yaml](../evals/scenarios.yaml) (12 сценариев: базовые, EchoLeak, отравление памяти ASI06, Правило двух, crash & resume, лимит токенов/бюджета, Workflow + Evaluator–Optimizer, изоляция секретов MCP stdio).
- **Уровень 1 (код):** автоматические проверки инвариантов Harness, чекпойнтов, трасс, HITL, памяти и изоляции.
- **Уровень 2 (LLM-судья):** `OfflineGroundednessJudge` (воспроизводимо в CI) и `LiveLLMJudge` (`--live-judge` с живой моделью).

### Быстрые команды

```bash
# 1. Прогон всех 12 регрессионных YAML-сценариев (Уровень 1 + 2)
python run_evals.py --repeat 2
# или через CLI:
intro-paths eval

# 2. Запуск с живым LLM-судьёй (при настроенном .env)
intro-paths eval --live-judge

# 3. Запуск Read-Only MCP stdio-сервера
intro-paths mcp-server --network data/demo/network.json

# 4. Запуск FastAPI-сервиса
intro-paths serve --host 127.0.0.1 --port 8000
```
