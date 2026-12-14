"""Read-Only MCP (Model Context Protocol) JSON-RPC 2.0 сервер.

Принципы безопасности:
- Минимальные привилегии: сервер экспортирует ТОЛЬКО инструменты чтения
  (`enrich_target`, `find_intro_paths`, `web_search`).
  Инструменты с побочными эффектами (`request_introduction`) на MCP-сервере физически отсутствуют.
- Изоляция секретов: ключи внешних API (`SEC_USER_AGENT`, `OPENALEX_API_KEY`, `TAVILY_API_KEY`,
  `BRAVE_SEARCH_API_KEY`) и путь к файлу сети загружаются только внутри процесса MCP-сервера.
- PII Leak Guard для `web_search`: не допускает отправку имён/email приватных контактов из
  LinkedIn-сети в публичный веб-поиск.
"""

from __future__ import annotations

import json
import re
import sys
from datetime import date
from pathlib import Path
from typing import Any, TextIO

from ..config import load_env
from ..sources.web_search import HybridWebSearchSource, SnapshotWebSearchSource
from .config import AgentConfig
from .local_actions import CalendarStore
from .loop import make_session
from .tools import Session, Tool, ToolError, build_tools, execute_tool

MCP_PROTOCOL_VERSION = "2025-03-26"
READ_ONLY_TOOL_NAMES = frozenset({"enrich_target", "find_intro_paths", "web_search", "check_availability"})
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def _check_web_query_privacy(session: Session, query: str) -> None:
    """MCP Privacy Guard: запрещает отправлять имена приватных контактов и email в публичный поиск."""
    if _EMAIL_RE.search(query):
        raise ToolError(
            "MCP Privacy Guard: запрещено отправлять email-адреса в публичный веб-поиск."
        )
    q_lower = query.lower()
    public_targets = {t.name.lower() for t in session.targets.values() if t.name}
    for contact in session.network.contacts.values():
        full_name = contact.full_name.strip()
        if not full_name or len(full_name) < 4:
            continue
        name_lower = full_name.lower()
        # Если этот человек является самой публичной целью (например, Geoffrey Hinton), искать о нём можно.
        if name_lower in public_targets:
            continue
        if name_lower in q_lower:
            raise ToolError(
                "MCP Privacy Guard: запрещено отправлять персональные данные контактов в публичный веб-поиск. "
                "Ищите только публичную информацию о цели."
            )


def _build_web_search_tool(web_source: HybridWebSearchSource) -> Tool:
    def _web_search(session: Session, args: dict[str, Any]) -> dict[str, Any]:
        query = str(args["query"]).strip()
        _check_web_query_privacy(session, query)
        topic = str(args.get("topic") or "news")
        max_results = int(args.get("max_results") or 3)
        res = web_source.search(query, topic=topic, max_results=max_results)
        return res.to_mcp_payload()

    return Tool(
        name="web_search",
        description=(
            "Выполняет Read-Only веб-поиск публичных новостей, профиля компании, публикаций или кадровых "
            "событий о цели (Why Now?). Ключи API изолированы на MCP-сервере. "
            "НИКОГДА не передавайте в запрос имена или email ваших приватных контактов LinkedIn — только "
            "название целевой компании или публичного человека. Возвращает items (title, snippet, source_domain, "
            "published_at) и citations. Ошибки: срабатывание Privacy Guard, таймаут или пустой результат."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "required": ["query"],
            "properties": {
                "query": {
                    "type": "string",
                    "minLength": 2,
                    "maxLength": 160,
                    "description": "Публичный поисковый запрос о цели (без имён ваших контактов).",
                },
                "topic": {
                    "type": "string",
                    "enum": ["news", "company_profile", "person_bio", "hiring", "general"],
                    "description": "Тематика поиска, по умолчанию news.",
                },
                "max_results": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 5,
                    "description": "Сколько результатов вернуть (1–5), по умолчанию 3.",
                },
            },
        },
        handler=_web_search,
        needs_confirmation=None,
    )


def _build_check_availability_tool(calendar: CalendarStore | None) -> Tool:
    def _check_availability(session: Session, args: dict[str, Any]) -> dict[str, Any]:
        date_str = str(args["date"]).strip()
        slot_minutes = int(args.get("slot_minutes") or 30)
        if calendar is None:
            # Если локальная БД календаря не подключена, возвращаем стандартные слоты без конфликтов.
            return CalendarStore(Path("data") / ".cache" / "ephemeral_calendar.sqlite3").check_availability(
                session.owner_id,
                date_str=date_str,
                slot_minutes=slot_minutes,
            )
        try:
            return calendar.check_availability(session.owner_id, date_str=date_str, slot_minutes=slot_minutes)
        except ValueError as exc:
            raise ToolError(f"неверная дата (ожидается YYYY-MM-DD): {exc}") from exc

    return Tool(
        name="check_availability",
        description=(
            "Read-Only проверка локального календаря пользователя на указанную дату (YYYY-MM-DD). "
            "Возвращает список занятых встреч и свободных слотов для планирования звонка или фоллоу-апа. "
            "Ничего не меняет и не создаёт встреч. Ошибки: неверный формат даты."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "required": ["date"],
            "properties": {
                "date": {
                    "type": "string",
                    "pattern": "^\\d{4}-\\d{2}-\\d{2}$",
                    "description": "Дата проверки слотов в формате YYYY-MM-DD.",
                },
                "slot_minutes": {
                    "type": "integer",
                    "minimum": 15,
                    "maximum": 120,
                    "description": "Длительность слота в минутах (по умолчанию 30).",
                },
            },
        },
        handler=_check_availability,
        needs_confirmation=None,
    )


class MCPServerCore:
    """Ядро MCP-сервера (JSON-RPC 2.0): разделяет протокол и транспорт (stdio / in-process)."""

    def __init__(
        self,
        session: Session,
        *,
        server_name: str = "intro-paths-readonly-mcp",
        web_source: HybridWebSearchSource | None = None,
        calendar: CalendarStore | None = None,
        root: Path | None = None,
    ) -> None:
        self.session = session
        self.server_name = server_name
        self.calendar = calendar
        # Строго Read-Only реестр: любые инструменты с needs_confirmation или вне белого списка исключены.
        self.tools: dict[str, Tool] = {
            t.name: t
            for t in build_tools()
            if t.name in READ_ONLY_TOOL_NAMES and t.needs_confirmation is None
        }
        if web_source is None:
            snap_dir = Path(session.cfg.web_snapshots_dir)
            if not snap_dir.is_absolute() and root is not None:
                snap_dir = root / snap_dir
            web_source = HybridWebSearchSource(
                snapshots=SnapshotWebSearchSource(snap_dir),
                mode=session.cfg.web_search_mode,
            )
        self.web_source = web_source
        self.tools["web_search"] = _build_web_search_tool(web_source)
        self.tools["check_availability"] = _build_check_availability_tool(calendar)
        self.initialized = False

    def handle_request(self, message: dict[str, Any]) -> dict[str, Any] | None:
        """Обрабатывает одно JSON-RPC 2.0 сообщение. Для уведомлений возвращает None."""
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _jsonrpc_error(message.get("id") if isinstance(message, dict) else None, -32600, "Invalid Request")

        req_id = message.get("id")
        method = message.get("method")
        params = message.get("params") or {}

        if not isinstance(method, str):
            return _jsonrpc_error(req_id, -32600, "Missing method")

        if method == "notifications/initialized":
            self.initialized = True
            return None

        if method == "initialize":
            self.initialized = True
            return _jsonrpc_result(
                req_id,
                {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {
                        "name": self.server_name,
                        "version": "1.1.0",
                        "readOnly": True,
                    },
                },
            )

        if method == "ping":
            return _jsonrpc_result(req_id, {"status": "ok", "readOnly": True})

        if method == "tools/list":
            tools_payload = [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "inputSchema": tool.input_schema,
                    "annotations": {
                        "readOnlyHint": True,
                        "destructiveHint": False,
                        "idempotentHint": True,
                    },
                }
                for tool in self.tools.values()
            ]
            return _jsonrpc_result(req_id, {"tools": tools_payload})

        if method == "tools/call":
            if not isinstance(params, dict):
                return _jsonrpc_error(req_id, -32602, "params must be an object")
            name = params.get("name")
            arguments = params.get("arguments", {})
            if not isinstance(name, str) or name not in self.tools:
                return _jsonrpc_result(
                    req_id,
                    {
                        "content": [
                            {
                                "type": "text",
                                "text": f"MCP policy: инструмент {name!r} недоступен на Read-Only сервере "
                                f"(доступны: {', '.join(sorted(self.tools))})",
                            }
                        ],
                        "isError": True,
                    },
                )
            text, is_error = execute_tool(self.session, self.tools, name, arguments)
            return _jsonrpc_result(
                req_id,
                {
                    "content": [{"type": "text", "text": text}],
                    "isError": is_error,
                },
            )

        return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def serve_stdio(core: MCPServerCore, *, stdin: TextIO | None = None, stdout: TextIO | None = None) -> int:
    """Читает NDJSON JSON-RPC 2.0 запросы из stdin и пишет ответы в stdout."""
    inp = stdin or sys.stdin
    out = stdout or sys.stdout
    for raw_line in inp:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = _jsonrpc_error(None, -32700, f"Parse error: {exc}")
        else:
            resp = core.handle_request(msg)
        if resp is not None:
            out.write(json.dumps(resp, ensure_ascii=False) + "\n")
            out.flush()
    return 0


def run_mcp_stdio_server(
    *,
    network: str,
    targets_dir: str = "data/demo/targets",
    enrichment: str = "snapshot",
    fallback_to_snapshot: bool = True,
    simulate_enrichment_failures: int = 0,
    tool_timeout_s: float = 20.0,
    result_max_chars: int = 6000,
    web_search_mode: str = "live",
    web_snapshots_dir: str = "data/demo/web_snapshots",
    root: Path | None = None,
    today: date | None = None,
) -> int:
    """Запускает изолированный Read-Only MCP stdio-сервер (вызывается из `intro-paths mcp-server`)."""
    load_env()
    try:
        sys.stdin.reconfigure(encoding="utf-8")
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    cfg = AgentConfig(
        provider="scripted",
        script="unused",
        network=network,
        targets_dir=targets_dir,
        enrichment=enrichment,
        fallback_to_snapshot=fallback_to_snapshot,
        simulate_enrichment_failures=simulate_enrichment_failures,
        tool_timeout_s=tool_timeout_s,
        result_max_chars=result_max_chars,
        web_search_mode=web_search_mode,
        web_snapshots_dir=web_snapshots_dir,
    )
    session = make_session(cfg, lambda _: False, root=root, today=today)
    core = MCPServerCore(session, root=root)
    return serve_stdio(core)
