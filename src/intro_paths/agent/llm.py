"""Провайдеры модели. Цикл агента видит только `LLM.create` -> `LLMResponse`.

- `openai_compatible` — любая модель за OpenAI-совместимым API (routerai.ru, Qwen и т.п):
  адрес и ключ — из переменных окружения, имена которых заданы в конфиге;
- `gigachat` — прямой доступ к GigaChat API Сбера (OAuth 2.0 по Basic-ключу из окружения);
- `anthropic` — Claude через официальный SDK (ручной цикл, без beta-раннера);
- `scripted` — детерминированный офлайн-провайдер для демо и тестов (ответы модели из JSON).

Формат сообщений у провайдеров разный, поэтому историю собирает сам провайдер
(`assistant_message`, `tool_messages`). Блоки ответа Claude кладутся в историю как есть:
блоки thinking нельзя править или выбрасывать.
"""

from __future__ import annotations

import json
import os
import ssl
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import requests
from requests.adapters import HTTPAdapter

from .config import AgentConfig


class LLMError(RuntimeError):
    """Сбой провайдера: сеть, лимиты, 4xx/5xx, пустой ответ. Агент завершает работу аккуратно, а не падает."""

    def __init__(self, message: str, *, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


@dataclass
class ToolCall:
    id: str
    name: str
    input: Any


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


@dataclass
class LLMResponse:
    content: Any  # кладётся в messages как есть
    stop_reason: str  # end_turn | tool_use | max_tokens | refusal | ...
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: Usage | None = None


ToolResult = tuple[str, str, bool]  # (tool_call_id, текст, is_error)


class LLM(Protocol):
    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> LLMResponse: ...

    def assistant_message(self, response: LLMResponse) -> dict:
        """Сообщение ассистента для истории."""
        ...

    def tool_messages(self, results: list[ToolResult]) -> list[dict]:
        """Результаты инструментов в формате провайдера (все результаты хода — вместе)."""
        ...


class _ContentBlocksMixin:
    """Формат Anthropic: ассистент — блоки как есть, результаты — один user-ход с tool_result."""

    def assistant_message(self, response: LLMResponse) -> dict:
        return {"role": "assistant", "content": response.content}

    def tool_messages(self, results: list[ToolResult]) -> list[dict]:
        blocks = []
        for call_id, text, is_error in results:
            block: dict[str, Any] = {"type": "tool_result", "tool_use_id": call_id, "content": text}
            if is_error:
                block["is_error"] = True
            blocks.append(block)
        return [{"role": "user", "content": blocks}]


class AnthropicLLM(_ContentBlocksMixin):
    def __init__(self, cfg: AgentConfig) -> None:
        import anthropic

        self._anthropic = anthropic
        self.cfg = cfg
        # ключ берётся из окружения / профиля `ant auth login`, в конфиге и коде его нет
        self.client = anthropic.Anthropic(timeout=cfg.request_timeout_s, max_retries=2)

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> LLMResponse:
        a = self._anthropic
        kwargs: dict[str, Any] = dict(
            model=self.cfg.model, max_tokens=self.cfg.max_tokens, system=system, tools=tools,
            messages=messages, output_config={"effort": self.cfg.effort},
        )
        try:
            if self.cfg.fallbacks:
                resp = self.client.beta.messages.create(
                    betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kwargs)
            else:
                resp = self.client.messages.create(**kwargs)
        except a.AuthenticationError as exc:
            raise LLMError(
                "нет доступа к API: задайте ANTHROPIC_API_KEY или выполните `ant auth login`",
                retryable=False,
            ) from exc
        except a.RateLimitError as exc:
            raise LLMError("превышен лимит запросов API, повторите позже", retryable=True) from exc
        except a.APITimeoutError as exc:
            raise LLMError("API не ответил вовремя", retryable=True) from exc
        except a.APIConnectionError as exc:
            raise LLMError("нет сети до API", retryable=True) from exc
        except a.APIStatusError as exc:
            raise LLMError(
                f"ошибка API {exc.status_code}: {exc.message}",
                retryable=exc.status_code in (429, 500, 502, 503, 504),
            ) from exc
        calls = [ToolCall(b.id, b.name, b.input) for b in resp.content if b.type == "tool_use"]
        text = "".join(b.text for b in resp.content if b.type == "text")
        raw_usage = getattr(resp, "usage", None)
        usage = None
        if raw_usage is not None:
            in_tok = int(getattr(raw_usage, "input_tokens", 0) or 0)
            out_tok = int(getattr(raw_usage, "output_tokens", 0) or 0)
            usage = Usage(prompt_tokens=in_tok, completion_tokens=out_tok, total_tokens=in_tok + out_tok)
        return LLMResponse(resp.content, resp.stop_reason, text, calls, usage=usage)


class OpenAICompatLLM:
    """Модель за OpenAI-совместимым API / RouterAI (chat.completions + tools). Ключ и адрес — из окружения."""

    def __init__(self, cfg: AgentConfig, client: Any = None) -> None:
        import openai

        self._openai = openai
        self.cfg = cfg
        if client is None:
            key = os.environ.get(cfg.api_key_env, "").strip()
            url = os.environ.get(cfg.base_url_env, "").strip()
            if cfg.provider == "router_ai":
                key = key or os.environ.get("ROUTERAI_API_KEY", "").strip()
                url = url or os.environ.get("ROUTERAI_BASE_URL", "").strip()
            if not key or not url:
                raise ValueError(
                    f"задайте {cfg.api_key_env} (ключ) и {cfg.base_url_env} (адрес API) в .env или окружении")
            if not url.startswith("https://"):
                raise ValueError(f"{cfg.base_url_env} должен начинаться с https://")
            client = openai.OpenAI(api_key=key, base_url=url, timeout=cfg.request_timeout_s, max_retries=2)
        self.client = client

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> LLMResponse:
        o = self._openai
        oa_tools = [{"type": "function", "function": {
            "name": t["name"], "description": t["description"], "parameters": t["input_schema"]}} for t in tools]
        req_kwargs: dict[str, Any] = {
            "model": self.cfg.model,
            "max_tokens": self.cfg.max_tokens,
            "messages": [{"role": "system", "content": system}, *messages],
        }
        if oa_tools:
            req_kwargs["tools"] = oa_tools
        try:
            resp = self.client.chat.completions.create(**req_kwargs)
        except o.AuthenticationError as exc:
            raise LLMError(f"нет доступа к API: проверьте {self.cfg.api_key_env}", retryable=False) from exc
        except o.RateLimitError as exc:
            raise LLMError("превышен лимит запросов API, повторите позже", retryable=True) from exc
        except o.APITimeoutError as exc:
            raise LLMError("API не ответил вовремя", retryable=True) from exc
        except o.APIConnectionError as exc:
            raise LLMError("нет сети до API", retryable=True) from exc
        except o.APIStatusError as exc:
            raise LLMError(
                f"ошибка API {exc.status_code}: {str(exc)[:300]}",
                retryable=exc.status_code in (429, 500, 502, 503, 504),
            ) from exc
        if not resp.choices:
            raise LLMError("API вернул пустой ответ", retryable=True)
        choice = resp.choices[0]
        message = choice.message
        calls: list[ToolCall] = []
        raw_calls: list[dict] = []
        for tc in message.tool_calls or []:
            raw = tc.function.arguments or "{}"
            try:
                args: Any = json.loads(raw)
            except json.JSONDecodeError:
                args = raw  # невалидный JSON дойдёт до проверки схемы и вернётся модели как ошибка
            calls.append(ToolCall(tc.id, tc.function.name, args))
            raw_calls.append({"id": tc.id, "type": "function",
                              "function": {"name": tc.function.name, "arguments": raw}})
        text = message.content or ""
        reason = {"length": "max_tokens", "content_filter": "refusal"}.get(choice.finish_reason or "", "end_turn")
        if not text.strip() and not calls and reason != "refusal":
            raise LLMError("API вернул пустой ответ", retryable=True)
        content: dict[str, Any] = {"role": "assistant", "content": text}
        if raw_calls:
            content["tool_calls"] = raw_calls
        raw_usage = getattr(resp, "usage", None)
        usage = None
        if raw_usage is not None:
            in_tok = int(getattr(raw_usage, "prompt_tokens", 0) or 0)
            out_tok = int(getattr(raw_usage, "completion_tokens", 0) or 0)
            tot = int(getattr(raw_usage, "total_tokens", 0) or (in_tok + out_tok))
            usage = Usage(prompt_tokens=in_tok, completion_tokens=out_tok, total_tokens=tot)
        return LLMResponse(content, "tool_use" if calls else reason, text, calls, usage=usage)

    def assistant_message(self, response: LLMResponse) -> dict:
        return response.content

    def tool_messages(self, results: list[ToolResult]) -> list[dict]:
        # у OpenAI нет is_error: ошибку помечаем в тексте, чтобы модель отличила её от результата
        return [{"role": "tool", "tool_call_id": call_id,
                 "content": f"ОШИБКА ИНСТРУМЕНТА: {text}" if is_error else text}
                for call_id, text, is_error in results]


class _SystemTLSAdapter(HTTPAdapter):
    """TLS-адаптер на системном хранилище сертификатов (Russian Trusted Root CA в Windows)."""

    def __init__(self, cafile: str | None = None, **kwargs: Any) -> None:
        self._cafile = cafile
        super().__init__(**kwargs)

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> Any:
        ctx = ssl.create_default_context()
        if self._cafile:
            ctx.load_verify_locations(cafile=self._cafile)
        kwargs["ssl_context"] = ctx
        return super().init_poolmanager(*args, **kwargs)


def make_gigachat_session() -> tuple[requests.Session, bool]:
    """Создать HTTP-сессию для GigaChat с системной проверкой TLS (или по GIGACHAT_CA_BUNDLE)."""
    if os.environ.get("GIGACHAT_VERIFY_SSL", "").strip().lower() in ("0", "false", "no"):
        return requests.Session(), False
    cafile = (os.environ.get("GIGACHAT_CA_BUNDLE") or os.environ.get("REQUESTS_CA_BUNDLE") or "").strip() or None
    session = requests.Session()
    session.mount("https://", _SystemTLSAdapter(cafile=cafile))
    return session, True


class GigaChatLLM:
    """Прямой провайдер GigaChat API Сбера (OAuth 2.0 + chat/completions + functions)."""

    def __init__(self, cfg: AgentConfig, session: Any = None, verify: bool | None = None) -> None:
        self.cfg = cfg
        self._creds = os.environ.get(cfg.credentials_env, "").strip()
        if session is None and not self._creds:
            raise ValueError(
                f"задайте {cfg.credentials_env} (ключ авторизации GigaChat) в .env или окружении"
            )
        self._scope = os.environ.get(cfg.scope_env, "").strip() or cfg.gigachat_scope
        if not cfg.oauth_url.startswith("https://") or not cfg.gigachat_api_url.startswith("https://"):
            raise ValueError("oauth_url и gigachat_api_url должны начинаться с https://")
        if session is None:
            self.session, self._verify = make_gigachat_session()
        else:
            self.session = session
            self._verify = True if verify is None else verify
        self._token: str | None = None
        self._token_expires_at: float = 0.0
        self._seq: int = 0
        self._call_names: dict[str, str] = {}

    def _map_request_error(self, exc: Exception, stage: str) -> LLMError:
        if isinstance(exc, requests.Timeout):
            return LLMError("API не ответил вовремя" if stage == "chat" else "OAuth GigaChat не ответил вовремя")
        if isinstance(exc, requests.exceptions.SSLError):
            return LLMError(
                "ошибка TLS при подключении к GigaChat: установите сертификат Russian Trusted Root CA "
                "или задайте GIGACHAT_CA_BUNDLE",
                retryable=False,
            )
        if isinstance(exc, requests.ConnectionError):
            return LLMError("нет сети до API")
        return LLMError(f"ошибка сети GigaChat ({type(exc).__name__})")

    def _get_token(self, *, force: bool = False) -> str:
        if not force and self._token and time.time() < self._token_expires_at:
            return self._token
        try:
            resp = self.session.post(
                self.cfg.oauth_url,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Accept": "application/json",
                    "RqUID": str(uuid.uuid4()),
                    "Authorization": f"Basic {self._creds}",
                },
                data={"scope": self._scope},
                timeout=self.cfg.request_timeout_s,
                verify=self._verify,
            )
        except requests.RequestException as exc:
            raise self._map_request_error(exc, "oauth") from exc
        if resp.status_code in (401, 403):
            raise LLMError(
                f"нет доступа к GigaChat OAuth: проверьте {self.cfg.credentials_env} и {self.cfg.scope_env}",
                retryable=False,
            )
        if resp.status_code == 429:
            raise LLMError("превышен лимит запросов API, повторите позже")
        if resp.status_code >= 400:
            raise LLMError(f"ошибка GigaChat OAuth {resp.status_code}: {resp.text[:300]}")
        try:
            data = resp.json()
            token = data["access_token"]
        except (ValueError, TypeError, KeyError) as exc:
            raise LLMError("некорректный ответ GigaChat OAuth") from exc
        if not isinstance(token, str) or not token:
            raise LLMError("GigaChat OAuth вернул пустой access_token")
        expires_at = data.get("expires_at")
        if isinstance(expires_at, (int, float)) and expires_at > 0:
            self._token_expires_at = float(expires_at) / 1000.0 - 60.0
        else:
            self._token_expires_at = time.time() + 1500.0
        self._token = token
        return token

    def _post_chat(self, payload: dict[str, Any], token: str) -> Any:
        url = f"{self.cfg.gigachat_api_url.rstrip('/')}/chat/completions"
        try:
            return self.session.post(
                url,
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {token}",
                },
                json=payload,
                timeout=self.cfg.request_timeout_s,
                verify=self._verify,
            )
        except requests.RequestException as exc:
            raise self._map_request_error(exc, "chat") from exc

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> LLMResponse:
        gc_messages = ([{"role": "system", "content": system}] if system else []) + list(messages)
        gc_functions = [
            {"name": t["name"], "description": t["description"], "parameters": t["input_schema"]}
            for t in tools
        ]
        payload: dict[str, Any] = {
            "model": self.cfg.model,
            "messages": gc_messages,
            "max_tokens": self.cfg.max_tokens,
        }
        if gc_functions:
            payload["functions"] = gc_functions
            payload["function_call"] = "auto"

        token = self._get_token()
        retries = max(0, int(getattr(self.cfg, "llm_max_retries", 0)))
        resp = None
        last_exc: LLMError | None = None
        for attempt in range(retries + 1):
            try:
                resp = self._post_chat(payload, token)
                if resp.status_code == 401:
                    token = self._get_token(force=True)
                    resp = self._post_chat(payload, token)
                if resp.status_code in (429, 500, 502, 503, 504) and attempt < retries:
                    time.sleep(min(0.2 * (2 ** attempt), 2.0))
                    continue
                break
            except LLMError as exc:
                last_exc = exc
                if attempt < retries:
                    time.sleep(min(0.2 * (2 ** attempt), 2.0))
                    continue
                raise
        if resp is None:
            raise last_exc or LLMError("не удалось выполнить запрос к GigaChat")
        if resp.status_code in (401, 403):
            raise LLMError(f"нет доступа к API GigaChat: проверьте {self.cfg.credentials_env}", retryable=False)
        if resp.status_code == 429:
            raise LLMError("превышен лимит запросов API, повторите позже", retryable=True)
        if resp.status_code >= 400:
            raise LLMError(
                f"ошибка API {resp.status_code}: {resp.text[:300]}",
                retryable=resp.status_code >= 500,
            )
        try:
            data = resp.json()
        except ValueError as exc:
            raise LLMError("некорректный JSON от API GigaChat", retryable=True) from exc
        choices = data.get("choices") or []
        if not choices:
            raise LLMError("API вернул пустой ответ", retryable=True)
        choice = choices[0]
        msg = choice.get("message") or {}
        text = msg.get("content") or ""
        calls: list[ToolCall] = []
        fc = msg.get("function_call")
        if isinstance(fc, dict) and fc.get("name"):
            name = str(fc["name"])
            raw_args = fc.get("arguments", {})
            if isinstance(raw_args, str):
                try:
                    args: Any = json.loads(raw_args or "{}")
                except json.JSONDecodeError:
                    args = raw_args
            else:
                args = raw_args
            call_id = f"{name}_{self._seq}"
            self._seq += 1
            self._call_names[call_id] = name
            calls.append(ToolCall(call_id, name, args))

        assistant_msg: dict[str, Any] = {"role": "assistant", "content": text}
        if isinstance(fc, dict):
            assistant_msg["function_call"] = fc
        if msg.get("functions_state_id"):
            assistant_msg["functions_state_id"] = msg["functions_state_id"]
        mapped = {"length": "max_tokens", "blacklist": "refusal"}.get(choice.get("finish_reason") or "", "end_turn")
        if not text.strip() and not calls and mapped != "refusal":
            raise LLMError("API вернул пустой ответ", retryable=True)
        raw_usage = data.get("usage")
        usage = None
        if isinstance(raw_usage, dict):
            in_tok = int(raw_usage.get("prompt_tokens", 0) or 0)
            out_tok = int(raw_usage.get("completion_tokens", 0) or 0)
            tot = int(raw_usage.get("total_tokens", 0) or (in_tok + out_tok))
            usage = Usage(prompt_tokens=in_tok, completion_tokens=out_tok, total_tokens=tot)
        return LLMResponse(assistant_msg, "tool_use" if calls else mapped, text, calls, usage=usage)

    def assistant_message(self, response: LLMResponse) -> dict:
        return response.content

    def tool_messages(self, results: list[ToolResult]) -> list[dict]:
        # GigaChat принимает в role="function" только валидный JSON-объект в строке content.
        out: list[dict] = []
        for call_id, text, is_error in results:
            name = self._call_names.get(call_id, call_id)
            if is_error:
                content = json.dumps({"error": text}, ensure_ascii=False)
            else:
                try:
                    parsed = json.loads(text)
                    content = text if isinstance(parsed, dict) else json.dumps({"result": parsed}, ensure_ascii=False)
                except json.JSONDecodeError:
                    content = json.dumps({"result": text}, ensure_ascii=False)
            out.append({"role": "function", "name": name, "content": content})
        return out


class ScriptedLLM(_ContentBlocksMixin):
    """Воспроизводит заранее записанные ответы модели: шаг за шагом, без сети."""

    def __init__(self, steps: list[dict]) -> None:
        self.steps = steps
        self.i = 0
        self.seen: list[list[dict]] = []  # снимки messages — для проверок в тестах

    @classmethod
    def from_file(cls, path: str | Path) -> "ScriptedLLM":
        return cls(json.loads(Path(path).read_text(encoding="utf-8")))

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> LLMResponse:
        self.seen.append(json.loads(json.dumps(messages, default=str)))
        if self.i >= len(self.steps):
            raise LLMError("сценарий закончился, а агент продолжает вызывать модель", retryable=False)
        step = self.steps[self.i]
        self.i += 1
        blocks: list[dict] = []
        if step.get("text"):
            blocks.append({"type": "text", "text": step["text"]})
        calls = []
        for c in step.get("tool_calls", []):
            blocks.append({"type": "tool_use", "id": c["id"], "name": c["name"], "input": c["input"]})
            calls.append(ToolCall(c["id"], c["name"], c["input"]))
        raw_usage = step.get("usage")
        usage = None
        if isinstance(raw_usage, dict):
            in_tok = int(raw_usage.get("prompt_tokens", 0) or 0)
            out_tok = int(raw_usage.get("completion_tokens", 0) or 0)
            tot = int(raw_usage.get("total_tokens", 0) or (in_tok + out_tok))
            usage = Usage(prompt_tokens=in_tok, completion_tokens=out_tok, total_tokens=tot)
        return LLMResponse(blocks, "tool_use" if calls else "end_turn", step.get("text", ""), calls, usage=usage)


def make_llm(cfg: AgentConfig) -> LLM:
    if cfg.provider in ("router_ai", "openai_compatible"):
        return OpenAICompatLLM(cfg)
    if cfg.provider == "gigachat":
        return GigaChatLLM(cfg)
    if cfg.provider == "anthropic":
        return AnthropicLLM(cfg)
    if cfg.provider == "scripted":
        return ScriptedLLM.from_file(cfg.script)
    raise ValueError(f"неизвестный provider {cfg.provider!r}")
