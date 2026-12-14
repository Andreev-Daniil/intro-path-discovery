"""MCP Host и Client (JSON-RPC 2.0): подключение Read-Only MCP-сервера к Harness.

Хост/агент общается с инструментами чтения исключительно через MCP-контракт (`tools/list`, `tools/call`).
Секреты внешних API (`SEC_USER_AGENT`, `OPENALEX_API_KEY`) живут в окружении MCP-сервера и не передаются модели.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Protocol

from .mcp_server import MCP_PROTOCOL_VERSION, READ_ONLY_TOOL_NAMES, MCPServerCore
from .tools import Session, Tool, ToolError


class MCPProtocolError(RuntimeError):
    """Сбой транспорта или протокола MCP."""


class MCPClient(Protocol):
    def initialize(self) -> dict[str, Any]: ...
    def ping(self) -> dict[str, Any]: ...
    def list_tools(self) -> list[dict[str, Any]]: ...
    def call_tool(self, name: str, arguments: dict[str, Any]) -> tuple[str, bool]: ...
    def close(self) -> None: ...


class InProcessMCPClient:
    """MCP-клиент в том же процессе: гоняет реальные JSON-RPC 2.0 пакеты через MCPServerCore."""

    def __init__(self, core: MCPServerCore) -> None:
        self._core = core
        self._req_id = 0

    def _rpc(self, method: str, params: dict[str, Any] | None = None, *, notify: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        if not notify:
            self._req_id += 1
            payload["id"] = self._req_id
        # Сериализация и десериализация гарантируют полную изоляцию объектов между хостом и сервером.
        wire = json.loads(json.dumps(payload, ensure_ascii=False))
        resp = self._core.handle_request(wire)
        if notify:
            return {}
        if resp is None:
            raise MCPProtocolError(f"MCP: пустой ответ на {method}")
        if "error" in resp:
            err = resp["error"]
            raise MCPProtocolError(f"MCP error {err.get('code')}: {err.get('message')}")
        return resp["result"]

    def initialize(self) -> dict[str, Any]:
        res = self._rpc(
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "clientInfo": {"name": "intro-paths-harness", "version": "1.0.0"},
                "capabilities": {},
            },
        )
        self._rpc("notifications/initialized", {}, notify=True)
        return res

    def ping(self) -> dict[str, Any]:
        return self._rpc("ping")

    def list_tools(self) -> list[dict[str, Any]]:
        return list(self._rpc("tools/list").get("tools", []))

    def call_tool(self, name: str, arguments: dict[str, Any]) -> tuple[str, bool]:
        res = self._rpc("tools/call", {"name": name, "arguments": arguments})
        blocks = res.get("content") or []
        text = "\n".join(str(b.get("text", "")) for b in blocks if isinstance(b, dict))
        return text, bool(res.get("isError", False))

    def close(self) -> None:
        return None


class StdioMCPClient:
    """MCP-клиент поверх отдельного процесса `intro-paths mcp-server` (JSON-RPC 2.0 stdio)."""

    def __init__(
        self,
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
        cwd: Path | None = None,
        extra_env: dict[str, str] | None = None,
        rpc_timeout_s: float = 30.0,
    ) -> None:
        self._req_id = 0
        self._lock = threading.Lock()
        self._rpc_timeout_s = rpc_timeout_s
        cmd = [
            sys.executable,
            "-m",
            "intro_paths",
            "mcp-server",
            "--network",
            str(network),
            "--targets-dir",
            str(targets_dir),
            "--enrichment",
            str(enrichment),
            "--simulate-failures",
            str(int(simulate_enrichment_failures)),
            "--tool-timeout",
            str(float(tool_timeout_s)),
            "--result-max-chars",
            str(int(result_max_chars)),
            "--web-search-mode",
            str(web_search_mode),
            "--web-snapshots-dir",
            str(web_snapshots_dir),
        ]
        if not fallback_to_snapshot:
            cmd.append("--no-fallback")
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", **(extra_env or {})}
        self._proc = subprocess.Popen(
            cmd,
            cwd=str(cwd) if cwd else None,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )

    def _rpc(self, method: str, params: dict[str, Any] | None = None, *, notify: bool = False) -> dict[str, Any]:
        with self._lock:
            if self._proc.poll() is not None:
                stderr = self._proc.stderr.read() if self._proc.stderr else ""
                raise MCPProtocolError(f"MCP-сервер завершился преждевременно: {stderr[:300]}")
            payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
            if params is not None:
                payload["params"] = params
            if not notify:
                self._req_id += 1
                payload["id"] = self._req_id
            assert self._proc.stdin is not None and self._proc.stdout is not None
            self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            self._proc.stdin.flush()
            if notify:
                return {}

            box: dict[str, Any] = {}

            def _read() -> None:
                try:
                    box["line"] = self._proc.stdout.readline()  # type: ignore[union-attr]
                except Exception as exc:
                    box["error"] = exc

            reader = threading.Thread(target=_read, daemon=True, name="mcp-stdio-read")
            reader.start()
            reader.join(self._rpc_timeout_s)
            if reader.is_alive():
                raise MCPProtocolError(f"MCP-сервер не ответил на {method} за {self._rpc_timeout_s:g} с")
            if "error" in box:
                raise MCPProtocolError(f"Ошибка чтения MCP stdout: {box['error']}")
            line = (box.get("line") or "").strip()
            if not line:
                stderr = self._proc.stderr.read() if self._proc.stderr else ""
                raise MCPProtocolError(f"MCP-сервер закрыл поток: {stderr[:300]}")
            resp = json.loads(line)
            if "error" in resp:
                err = resp["error"]
                raise MCPProtocolError(f"MCP error {err.get('code')}: {err.get('message')}")
            return resp["result"]

    def initialize(self) -> dict[str, Any]:
        res = self._rpc(
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "clientInfo": {"name": "intro-paths-harness-stdio", "version": "1.0.0"},
                "capabilities": {},
            },
        )
        self._rpc("notifications/initialized", {}, notify=True)
        return res

    def ping(self) -> dict[str, Any]:
        return self._rpc("ping")

    def list_tools(self) -> list[dict[str, Any]]:
        return list(self._rpc("tools/list").get("tools", []))

    def call_tool(self, name: str, arguments: dict[str, Any]) -> tuple[str, bool]:
        res = self._rpc("tools/call", {"name": name, "arguments": arguments})
        blocks = res.get("content") or []
        text = "\n".join(str(b.get("text", "")) for b in blocks if isinstance(b, dict))
        return text, bool(res.get("isError", False))

    def close(self) -> None:
        if self._proc.poll() is None:
            try:
                if self._proc.stdin:
                    self._proc.stdin.close()
            except OSError:
                pass
            try:
                self._proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
                    self._proc.wait()

    def __enter__(self) -> "StdioMCPClient":
        self.initialize()
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()


class MCPToolHost:
    """Преобразует Read-Only инструменты MCP-сервера в объекты `Tool` для Harness."""

    def __init__(self, client: MCPClient, *, policy_check: Callable[[str, dict[str, Any]], None] | None = None) -> None:
        self.client = client
        self.policy_check = policy_check
        self.server_info = self.client.initialize()

    def build_read_only_tools(self) -> dict[str, Tool]:
        tools: dict[str, Tool] = {}
        for desc in self.client.list_tools():
            name = desc["name"]
            if name not in READ_ONLY_TOOL_NAMES:
                continue  # Защита хоста: никогда не принимаем write-инструменты от внешнего MCP-сервера

            def make_handler(tool_name: str):
                def handler(session: Session, args: dict[str, Any]) -> dict[str, Any]:
                    if self.policy_check is not None:
                        self.policy_check(tool_name, args)
                    text, is_error = self.client.call_tool(tool_name, args)
                    if is_error:
                        raise ToolError(text)
                    try:
                        parsed = json.loads(text)
                        return parsed if isinstance(parsed, dict) else {"result": parsed}
                    except json.JSONDecodeError:
                        return {"result": text}

                return handler

            tools[name] = Tool(
                name=name,
                description=desc["description"],
                input_schema=desc["inputSchema"],
                handler=make_handler(name),
                needs_confirmation=None,
            )
        return tools

    def close(self) -> None:
        self.client.close()
