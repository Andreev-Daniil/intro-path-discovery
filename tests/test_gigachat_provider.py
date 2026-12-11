import json
import time
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest
import requests

from intro_paths.agent.config import AgentConfig
from intro_paths.agent.llm import GigaChatLLM, make_llm
from intro_paths.agent.loop import run_agent
from intro_paths.agent.tools import Session, SnapshotEnrichment
from intro_paths.store import load_network

ROOT = Path(__file__).resolve().parents[1]
CFG = AgentConfig(provider="gigachat", model="GigaChat-2-Max")


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text if text else (json.dumps(payload, ensure_ascii=False) if payload is not None else "")

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class FakeSession:
    """Подмена requests.Session для офлайн-тестирования GigaChat OAuth и chat/completions."""

    def __init__(self, oauth_replies, chat_replies):
        self.oauth_replies = list(oauth_replies)
        self.chat_replies = list(chat_replies)
        self.oauth_calls = []
        self.chat_calls = []

    def post(self, url, headers=None, data=None, json=None, timeout=None, verify=True):
        if "oauth" in url:
            self.oauth_calls.append({"url": url, "headers": dict(headers or {}), "data": dict(data or {}), "verify": verify})
            reply = self.oauth_replies.pop(0)
        else:
            import json as _json

            self.chat_calls.append({
                "url": url,
                "headers": dict(headers or {}),
                "json": _json.loads(_json.dumps(json)),
                "verify": verify,
            })
            reply = self.chat_replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def oauth_ok(token="tok-1", ttl_ms=1_800_000):
    return FakeResponse(200, {"access_token": token, "expires_at": int((time.time() * 1000) + ttl_ms)})


def chat_msg(content="", function_call=None, finish="stop", state_id=None):
    msg = {"role": "assistant", "content": content}
    if function_call is not None:
        msg["function_call"] = function_call
    if state_id is not None:
        msg["functions_state_id"] = state_id
    return FakeResponse(200, {"choices": [{"message": msg, "finish_reason": finish}]})


def session(tmp_path):
    cfg = replace(CFG, outbox_dir=str(tmp_path / "outbox"))
    return Session(
        load_network(ROOT / "data/demo/network.json"),
        cfg,
        SnapshotEnrichment(ROOT / "data/demo/targets"),
        lambda p: False,
        date(2026, 11, 15),
    )


def test_gigachat_tool_roundtrip_caches_token_and_wraps_errors_in_json(tmp_path, monkeypatch):
    monkeypatch.setenv("GIGACHAT_CREDENTIALS", "b64-creds")
    monkeypatch.setenv("GIGACHAT_SCOPE", "GIGACHAT_API_PERS")
    fake = FakeSession(
        [oauth_ok("tok-1")],
        [
            chat_msg(
                function_call={"name": "find_intro_paths", "arguments": {"target": "Apple Inc", "kind": "company", "limit": 99}},
                finish="function_call",
                state_id="state-1",
            ),
            chat_msg(
                function_call={"name": "enrich_target", "arguments": {"target": "Apple Inc", "kind": "company"}},
                finish="function_call",
                state_id="state-2",
            ),
            chat_msg(
                function_call={"name": "find_intro_paths", "arguments": {"target": "Apple Inc", "kind": "company", "limit": 2}},
                finish="function_call",
                state_id="state-3",
            ),
            chat_msg("John Ternus может представить вас Apple Inc."),
        ],
    )
    llm = GigaChatLLM(CFG, session=fake)
    result = run_agent("Кто представит Apple Inc?", llm=llm, session=session(tmp_path), mark_untrusted=True)

    assert result.stop_reason == "end_turn"
    assert "John Ternus" in result.final_text
    assert [r.is_error for r in result.tool_calls] == [True, False, False]
    assert len(fake.oauth_calls) == 1
    assert fake.oauth_calls[0]["headers"]["Authorization"] == "Basic b64-creds"
    assert fake.oauth_calls[0]["data"] == {"scope": "GIGACHAT_API_PERS"}

    req1 = fake.chat_calls[0]["json"]
    assert req1["model"] == "GigaChat-2-Max" and req1["function_call"] == "auto"
    assert {f["name"] for f in req1["functions"]} == {"enrich_target", "find_intro_paths", "request_introduction"}

    req2_msgs = fake.chat_calls[1]["json"]["messages"]
    assert req2_msgs[-2]["functions_state_id"] == "state-1"
    assert req2_msgs[-1]["role"] == "function" and req2_msgs[-1]["name"] == "find_intro_paths"
    err_json = json.loads(req2_msgs[-1]["content"])
    assert "error" in err_json and "limit" in err_json["error"]

    req3_msgs = fake.chat_calls[2]["json"]["messages"]
    untrusted_json = json.loads(req3_msgs[-1]["content"])
    assert "result" in untrusted_json and "Недоверенные данные инструмента" in untrusted_json["result"]


def test_gigachat_refreshes_expired_token_on_401(tmp_path, monkeypatch):
    monkeypatch.setenv("GIGACHAT_CREDENTIALS", "b64-creds")
    fake = FakeSession(
        [oauth_ok("tok-old"), oauth_ok("tok-fresh")],
        [FakeResponse(401, text="expired"), chat_msg("готово")],
    )
    llm = GigaChatLLM(CFG, session=fake)
    result = run_agent("привет", llm=llm, session=session(tmp_path))

    assert result.stop_reason == "end_turn" and result.final_text == "готово"
    assert len(fake.oauth_calls) == 2
    assert fake.chat_calls[0]["headers"]["Authorization"] == "Bearer tok-old"
    assert fake.chat_calls[1]["headers"]["Authorization"] == "Bearer tok-fresh"


def test_gigachat_finish_reasons_are_mapped(tmp_path, monkeypatch):
    monkeypatch.setenv("GIGACHAT_CREDENTIALS", "b64-creds")
    llm = GigaChatLLM(CFG, session=FakeSession([oauth_ok()], [chat_msg("обрезано", finish="length")]))
    assert run_agent("x", llm=llm, session=session(tmp_path)).stop_reason == "max_tokens"

    llm = GigaChatLLM(CFG, session=FakeSession([oauth_ok()], [chat_msg("", finish="blacklist")]))
    assert run_agent("x", llm=llm, session=session(tmp_path)).stop_reason == "refusal"


@pytest.mark.parametrize("oauth_reply,chat_reply,fragment", [
    (FakeResponse(401, text="bad creds"), None, "нет доступа к GigaChat OAuth"),
    (requests.Timeout("slow"), None, "не ответил вовремя"),
    (requests.exceptions.SSLError("cert"), None, "ошибка TLS"),
    (requests.ConnectionError("offline"), None, "нет сети"),
    (oauth_ok(), FakeResponse(429, text="rate"), "лимит запросов"),
    (oauth_ok(), FakeResponse(500, text="server"), "ошибка API 500"),
    (oauth_ok(), requests.Timeout("slow chat"), "не ответил вовремя"),
])
def test_gigachat_failures_end_run_gracefully(tmp_path, monkeypatch, oauth_reply, chat_reply, fragment):
    monkeypatch.setenv("GIGACHAT_CREDENTIALS", "b64-creds")
    fake = FakeSession([oauth_reply], [] if chat_reply is None else [chat_reply])
    result = run_agent("привет", llm=GigaChatLLM(CFG, session=fake), session=session(tmp_path))
    assert result.stop_reason == "llm_error" and fragment in result.final_text


def test_missing_gigachat_credentials_raises_clear_error(monkeypatch):
    monkeypatch.delenv("GIGACHAT_CREDENTIALS", raising=False)
    with pytest.raises(ValueError, match="GIGACHAT_CREDENTIALS"):
        make_llm(CFG)
