"""Тесты для гибридного веб-поиска в Read-Only MCP, типовых ролей (BD/Founder, Recruiter, Job Seeker),
Double Opt-In Outreach Kit и CRM-трекера аутрича с Connector Cooldown Guard.
"""

from __future__ import annotations

import json
import time
from dataclasses import replace
from pathlib import Path

from fastapi.testclient import TestClient

from intro_paths.agent.config import load_config
from intro_paths.agent.crm import OutreachTracker
from intro_paths.agent.llm import ScriptedLLM
from intro_paths.agent.mcp_client import StdioMCPClient
from intro_paths.agent.roles import get_role_profile, list_role_profiles
from intro_paths.service import create_app
from intro_paths.sources.http import HttpClient
from intro_paths.sources.web_search import ALLOWED_SEARCH_HOSTS, HybridWebSearchSource, SnapshotWebSearchSource

ROOT = Path(__file__).resolve().parents[1]


class _FakeResp:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


class _FakeSession:
    def __init__(self, post_reply=None, get_replies=None):
        self.headers = {}
        self.post_reply = post_reply
        self.get_replies = list(get_replies or [])
        self.calls = []

    def post(self, url, json=None, timeout=None):
        self.calls.append(("POST", url, json))
        return self.post_reply

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append(("GET", url, params))
        return self.get_replies.pop(0)


def test_hybrid_web_search_priority_and_snapshot_fallback(tmp_path):
    assert "api.tavily.com" in ALLOWED_SEARCH_HOSTS
    assert "api.duckduckgo.com" in ALLOWED_SEARCH_HOSTS

    # 1. Tavily используется первым, если задан TAVILY_API_KEY
    sess = _FakeSession(
        post_reply=_FakeResp(
            200,
            {
                "results": [
                    {
                        "title": "<b>Acme News</b>",
                        "content": "Acme launched <i>AI</i> platform.\u200b",
                        "url": "https://acme.example/news",
                        "published_date": "2026-11-01",
                    }
                ]
            },
        )
    )
    src = HybridWebSearchSource(
        http=HttpClient(user_agent="test", session=sess, cache_dir=tmp_path / "cache", min_interval=0),
        snapshots=SnapshotWebSearchSource(ROOT / "data/demo/web_snapshots"),
        mode="live",
        env={"TAVILY_API_KEY": "tvly-secret-123"},
    )
    res = src.search("Acme Corp news", topic="news", max_results=2)
    assert res.provider == "tavily"
    assert len(res.hits) == 1
    assert res.hits[0].title == "Acme News"
    assert "<b>" not in res.hits[0].title and "\u200b" not in res.hits[0].snippet

    # 2. Вымышленная демо-цель Contoso Labs никогда не уходит в сеть — сразу берёт снимок
    sess_empty = _FakeSession()
    src_fictional = HybridWebSearchSource(
        http=HttpClient(user_agent="test", session=sess_empty, cache_dir=tmp_path / "cache2", min_interval=0),
        snapshots=SnapshotWebSearchSource(ROOT / "data/demo/web_snapshots"),
        mode="live",
        env={"TAVILY_API_KEY": "tvly-secret-123"},
    )
    res_fictional = src_fictional.search("Contoso Labs news")
    assert res_fictional.provider == "snapshot"
    assert len(res_fictional.hits) >= 1
    assert sess_empty.calls == []

    # 3. Бесплатный стек (DuckDuckGo + Wikipedia) без API-ключей
    ddg_sess = _FakeSession(
        get_replies=[
            _FakeResp(
                200,
                {
                    "Heading": "OpenAI",
                    "AbstractText": "AI research company.",
                    "AbstractURL": "https://en.wikipedia.org/wiki/OpenAI",
                    "RelatedTopics": [],
                },
            ),
            _FakeResp(
                200,
                ["OpenAI", ["OpenAI"], ["AI research lab"], ["https://en.wikipedia.org/wiki/OpenAI"]],
            ),
        ]
    )
    src_free = HybridWebSearchSource(
        http=HttpClient(user_agent="test", session=ddg_sess, cache_dir=tmp_path / "cache3", min_interval=0),
        mode="live",
        env={},
    )
    res_free = src_free.search("OpenAI", max_results=2)
    assert res_free.provider == "duckduckgo+wikipedia"
    assert res_free.hits[0].source_domain == "en.wikipedia.org"


def test_mcp_stdio_web_search_blocks_private_contact_pii_and_isolates_api_keys():
    with StdioMCPClient(
        network=str(ROOT / "data/demo/network.json"),
        targets_dir=str(ROOT / "data/demo/targets"),
        enrichment="snapshot",
        web_search_mode="snapshot",
        web_snapshots_dir=str(ROOT / "data/demo/web_snapshots"),
        cwd=ROOT,
        extra_env={"TAVILY_API_KEY": "tvly-top-secret-key-999"},
    ) as client:
        tools = client.list_tools()
        assert {t["name"] for t in tools} == {"enrich_target", "find_intro_paths", "web_search", "check_availability"}
        assert "tvly-top-secret-key-999" not in json.dumps(tools)

        # Попытка утечки имени приватного контакта или email в web_search блокируется Privacy Guard
        err_pii, is_err = client.call_tool("web_search", {"query": "John Ternus Apple Inc"})
        assert is_err and "MCP Privacy Guard" in err_pii

        err_email, is_err2 = client.call_tool("web_search", {"query": "contact@private.example"})
        assert is_err2 and "MCP Privacy Guard" in err_email

        # Публичный запрос о цели работает
        ok_text, is_err3 = client.call_tool("web_search", {"query": "Apple Inc news", "topic": "news"})
        assert not is_err3
        payload = json.loads(ok_text)
        assert payload["found"] >= 1 and "tvly-top-secret-key-999" not in ok_text
        assert payload["citations"] and payload["citations"][0]["url"].startswith("https://")


def test_outreach_crm_tracker_cooldown_and_endpoints(tmp_path):
    tracker = OutreachTracker(tmp_path / "crm.sqlite3")
    rec = tracker.record_approved_outreach(
        client_id="alice",
        run_id="r1",
        action_id="a1",
        connector_id="demo-john-ternus",
        connector_name="John Ternus",
        target="Apple Inc",
        role_profile="bd_founder",
        outreach_kit={"connector_ask": "hi"},
        cooldown_days=14,
        now=1_000_000.0,
    )
    assert rec["status"] == "queued"
    active = tracker.get_active_cooldowns("alice", now=1_000_000.0 + 3600)
    assert "demo-john-ternus" in active and active["demo-john-ternus"]["days_left"] == 14
    assert tracker.get_active_cooldowns("alice", now=1_000_000.0 + 15 * 86400) == {}
    assert tracker.get_active_cooldowns("bob", now=1_000_000.0 + 3600) == {}

    updated = tracker.update_status("alice", rec["id"], status="replied", note="Обещал переслать")
    assert updated and updated["status"] == "replied" and updated["note"] == "Обещал переслать"
    assert tracker.update_status("bob", rec["id"], status="sent") is None


def test_service_roles_double_optin_kit_and_outreach_pipeline(tmp_path):
    cfg = replace(load_config(ROOT / "config/agent.demo.toml"), simulate_enrichment_failures=0)
    clients = {
        "alice": {"api_token": "alice-tok", "approval_token": "alice-hum", "network": "data/demo/network.json"},
        "bob": {"api_token": "bob-tok", "approval_token": "bob-hum", "network": "tests/data/d32/empty_network.json"},
    }
    llm_steps = [
        {"text": "Здравствуйте, John! Знаю, что вы связаны с Apple Inc. Удобно ли переслать мой короткий абзац команде?"},
    ]
    c = TestClient(
        create_app(
            root=ROOT,
            db_path=tmp_path / "svc.sqlite3",
            cfg=cfg,
            clients=clients,
            llm_factory=lambda: ScriptedLLM(llm_steps),
        )
    )
    ah = {"Authorization": "Bearer alice-tok", "Idempotency-Key": "bd-1"}
    hh = {"Authorization": "Bearer alice-hum"}
    bh = {"Authorization": "Bearer bob-tok"}

    roles = c.get("/roles").json()
    assert {r["id"] for r in roles} == {"bd_founder", "recruiter", "job_seeker"}
    assert get_role_profile("bd_founder").id == "bd_founder"
    assert len(list_role_profiles()) == 3

    run = c.post(
        "/runs",
        json={
            "request": "Найди пути к Apple Inc и подготовь запрос на знакомство",
            "target": "Apple Inc",
            "allow_action": True,
            "mode": "auto",
            "role_profile": "bd_founder",
            "web_search_mode": "snapshot",
        },
        headers=ah,
    ).json()
    assert run["status"] == "waiting_approval"
    assert run["role_profile"] == "bd_founder"
    assert run["web_sources"]
    kit = run["actions"][0]["outreach_kit"]
    assert kit["role_profile"] == "bd_founder"
    assert kit["forwardable_blurb"] and kit["followup_message"] and kit["talking_points"]

    # Подтверждение человеком записывает задачу в outbox И в CRM outreach_tracker
    aid = run["actions"][0]["id"]
    assert c.post("/confirm", json={"run_id": run["id"], "action_id": aid, "approve": True}, headers=hh).status_code == 200

    outreach = c.get("/outreach", headers=ah).json()
    assert len(outreach) == 1 and outreach[0]["connector_id"] == "demo-john-ternus"
    assert outreach[0]["status"] == "queued"
    assert c.get("/outreach", headers=bh).json() == []

    # Обновление статуса в CRM (изоляция 404 для bob)
    oid = outreach[0]["id"]
    assert c.patch(f"/outreach/{oid}", json={"status": "sent"}, headers=bh).status_code == 404
    patched = c.patch(f"/outreach/{oid}", json={"status": "intro_made", "note": "Познакомили!"}, headers=ah).json()
    assert patched["status"] == "intro_made" and patched["note"] == "Познакомили!"
