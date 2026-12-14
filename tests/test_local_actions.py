"""Тесты локальных действий агента: календарь (.ics + SQLite), проверка слотов,
автоматические follow-up напоминания и локальные Markdown-досье с защитой от path traversal.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from intro_paths.agent.config import load_config
from intro_paths.agent.llm import ScriptedLLM
from intro_paths.agent.local_actions import CalendarStore, render_ics, save_meeting_brief_file
from intro_paths.service import create_app

ROOT = Path(__file__).resolve().parents[1]


def test_ics_rendering_and_calendar_availability(tmp_path):
    ics = render_ics(
        uid="m1",
        title="Встреча с John Ternus; Apple",
        start_iso="2026-12-20T10:00:00Z",
        end_iso="2026-12-20T10:30:00Z",
        description="Повестка\n1. Знакомство",
        attendees=["John Ternus"],
    )
    assert "BEGIN:VCALENDAR" in ics and "BEGIN:VEVENT" in ics and "BEGIN:VALARM" in ics
    assert "DTSTART:20261220T100000Z" in ics and "DTEND:20261220T103000Z" in ics

    with pytest.raises(ValueError):
        render_ics(uid="bad", title="x", start_iso="2026-12-20T11:00:00Z", end_iso="2026-12-20T10:00:00Z")

    cal = CalendarStore(tmp_path / "cal.sqlite3", calendar_dir=tmp_path / "ics")
    ev = cal.schedule_event(
        client_id="alice",
        run_id="r1",
        action_id="a1",
        title="Sync Apple",
        start_iso="2026-12-20T09:00:00Z",
        end_iso="2026-12-20T09:30:00Z",
        attendees=["John Ternus"],
    )
    assert Path(ev["ics_path"]).exists()

    avail = cal.check_availability("alice", date_str="2026-12-20", slot_minutes=30)
    assert avail["busy_count"] == 1
    assert avail["free_slots"][0]["start_iso"] == "2026-12-20T09:30:00Z"
    assert cal.check_availability("bob", date_str="2026-12-20")["busy_count"] == 0


def test_save_meeting_brief_blocks_path_traversal(tmp_path):
    notes = tmp_path / "notes"
    p = save_meeting_brief_file(notes_dir=notes, client_id="alice", title="apple-sync", content="Тезисы для встречи.")
    assert p.exists() and p.is_relative_to(notes.resolve())
    assert "# apple-sync" in p.read_text(encoding="utf-8")

    with pytest.raises(ValueError):
        save_meeting_brief_file(notes_dir=notes, client_id="alice", title="../secret", content="hack")
    with pytest.raises(ValueError):
        save_meeting_brief_file(notes_dir=notes, client_id="alice", title="sub/file", content="hack")


def test_service_local_meeting_brief_and_auto_followup_ics(tmp_path):
    cfg = replace(
        load_config(ROOT / "config/agent.demo.toml"),
        simulate_enrichment_failures=0,
        calendar_dir=str(tmp_path / "calendar"),
        notes_dir=str(tmp_path / "notes"),
    )
    clients = {
        "alice": {"api_token": "alice-tok", "approval_token": "alice-hum", "network": "data/demo/network.json"},
        "bob": {"api_token": "bob-tok", "approval_token": "bob-hum", "network": "tests/data/d32/empty_network.json"},
    }

    # 1. Outreach Kit HITL -> автоматически создаёт follow-up .ics напоминание!
    c1 = TestClient(
        create_app(
            root=ROOT,
            db_path=tmp_path / "svc.sqlite3",
            cfg=cfg,
            clients=clients,
            llm_factory=lambda: ScriptedLLM([
                {"text": "Здравствуйте, John! Знаю, что вы связаны с Apple Inc. Удобно ли переслать мой короткий абзац команде?"}
            ]),
        )
    )
    ah = {"Authorization": "Bearer alice-tok", "Idempotency-Key": "k-kit"}
    hh = {"Authorization": "Bearer alice-hum"}
    bh = {"Authorization": "Bearer bob-tok"}

    run1 = c1.post(
        "/runs",
        json={"request": "Найди пути к Apple Inc и подготовь запрос", "target": "Apple Inc", "allow_action": True, "mode": "auto"},
        headers=ah,
    ).json()
    aid1 = run1["actions"][0]["id"]
    dec1 = c1.post("/confirm", json={"run_id": run1["id"], "action_id": aid1, "approve": True}, headers=hh).json()
    fu_ics = dec1["actions"][0]["followup_ics_path"]
    assert Path(fu_ics).exists() and "BEGIN:VEVENT" in Path(fu_ics).read_text(encoding="utf-8")

    # 2. Постановка встречи и сохранение досье через HITL
    c2 = TestClient(
        create_app(
            root=ROOT,
            db_path=tmp_path / "svc.sqlite3",
            cfg=cfg,
            clients=clients,
            llm_factory=lambda: ScriptedLLM([
                {"tool_calls": [{"id": "a1", "name": "check_availability", "input": {"date": "2026-12-22"}}]},
                {
                    "tool_calls": [
                        {
                            "id": "a2",
                            "name": "schedule_meeting",
                            "input": {
                                "title": "Apple Intro Call",
                                "start_iso": "2026-12-22T11:00:00Z",
                                "end_iso": "2026-12-22T11:30:00Z",
                                "attendees": ["John Ternus"],
                            },
                        },
                        {
                            "id": "a3",
                            "name": "save_meeting_brief",
                            "input": {
                                "title": "apple-call-brief",
                                "content": "Повестка: тёплое знакомство с Apple Inc.",
                            },
                        },
                    ]
                },
                {"text": "Встреча и досье ожидают подтверждения человеком."},
            ]),
        )
    )
    run2 = c2.post(
        "/runs",
        json={"request": "Поставь встречу и сохрани досье", "target": "Apple Inc", "allow_action": True, "mode": "agent"},
        headers={"Authorization": "Bearer alice-tok", "Idempotency-Key": "k-meet"},
    ).json()
    assert len(run2["actions"]) == 2
    for act in run2["actions"]:
        assert c2.post("/confirm", json={"run_id": run2["id"], "action_id": act["id"], "approve": True}, headers=hh).status_code == 200

    meetings = c2.get("/meetings", headers=ah).json()
    assert len(meetings) == 2  # 1 follow-up + 1 meeting
    assert c2.get("/meetings", headers=bh).json() == []

    notes = c2.get("/notes", headers=ah).json()
    assert len(notes) == 1 and notes[0]["name"] == "apple-call-brief.md"
    assert c2.get("/notes", headers=bh).json() == []
