"""Локальные действия агента:
1. Локальный календарь в SQLite (`meetings`) + генерация `.ics` (RFC 5545 iCalendar) + проверка слотов;
2. Автоматические локальные `.ics`-напоминания о Follow-up для одобренного аутрича;
3. Локальное Markdown-досье к встрече (`data/notes/`) с жёсткой защитой от path traversal.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from .security import strip_invisible_chars

_SAFE_SLUG_RE = re.compile(r"[^a-zA-Z0-9а-яА-ЯёЁ_-]+")


def _safe_slug(text: str, fallback: str = "item") -> str:
    cleaned = _SAFE_SLUG_RE.sub("-", (text or "").strip()).strip("-_")
    return (cleaned[:48] or fallback).lower()


def _ics_escape(text: str) -> str:
    return (
        strip_invisible_chars(text or "")
        .replace("\\", "\\\\")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
        .replace(";", "\\;")
        .replace(",", "\\,")
    )


def _parse_iso_dt(value: str) -> datetime:
    dt = datetime.fromisoformat(value.strip())
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def render_ics(
    *,
    uid: str,
    title: str,
    start_iso: str,
    end_iso: str,
    description: str = "",
    attendees: list[str] | None = None,
    alarm_minutes_before: int = 15,
) -> str:
    """Генерирует валидный RFC 5545 iCalendar (`.ics`) с напоминанием VALARM."""
    dt_start = _parse_iso_dt(start_iso)
    dt_end = _parse_iso_dt(end_iso)
    if dt_end <= dt_start:
        raise ValueError("время окончания встречи должно быть позже времени начала")
    now_utc = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Intro-Paths//Local Calendar//RU",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        f"UID:{_ics_escape(uid)}@intro-paths.local",
        f"DTSTAMP:{now_utc}",
        f"DTSTART:{dt_start.strftime('%Y%m%dT%H%M%SZ')}",
        f"DTEND:{dt_end.strftime('%Y%m%dT%H%M%SZ')}",
        f"SUMMARY:{_ics_escape(title)}",
        f"DESCRIPTION:{_ics_escape(description)}",
    ]
    for att in attendees or []:
        clean_att = strip_invisible_chars(att).strip()
        if clean_att:
            lines.append(f"ATTENDEE;CN={_ics_escape(clean_att)}:mailto:manual@intro-paths.local")
    if alarm_minutes_before > 0:
        lines.extend(
            [
                "BEGIN:VALARM",
                "ACTION:DISPLAY",
                f"DESCRIPTION:Напоминание: {_ics_escape(title)}",
                f"TRIGGER:-PT{int(alarm_minutes_before)}M",
                "END:VALARM",
            ]
        )
    lines.extend(["END:VEVENT", "END:VCALENDAR", ""])
    return "\r\n".join(lines)


class CalendarStore:
    """SQLite-хранилище локальных встреч и follow-up напоминаний + запись `.ics` файлов."""

    def __init__(self, db_path: str | Path, *, calendar_dir: str | Path = "data/calendar") -> None:
        self.db_path = str(db_path)
        self.calendar_dir = Path(calendar_dir)
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS meetings (
                    id TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    action_id TEXT UNIQUE NOT NULL,
                    kind TEXT NOT NULL,           -- meeting | followup
                    title TEXT NOT NULL,
                    start_iso TEXT NOT NULL,
                    end_iso TEXT NOT NULL,
                    attendees_json TEXT NOT NULL,
                    notes TEXT NOT NULL DEFAULT '',
                    ics_path TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_meetings_client_start
                    ON meetings (client_id, start_iso);
                """
            )

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.db_path, timeout=30)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def check_availability(
        self,
        client_id: str,
        *,
        date_str: str,
        work_start_hour: int = 9,
        work_end_hour: int = 18,
        slot_minutes: int = 30,
    ) -> dict[str, Any]:
        """Проверяет локальный календарь на дату `YYYY-MM-DD` и возвращает занятые и свободные слоты."""
        day = datetime.strptime(date_str.strip(), "%Y-%m-%d").replace(tzinfo=timezone.utc)
        day_start = day.replace(hour=work_start_hour, minute=0, second=0, microsecond=0)
        day_end = day.replace(hour=work_end_hour, minute=0, second=0, microsecond=0)

        with self.connect() as db:
            rows = db.execute(
                """
                SELECT id, kind, title, start_iso, end_iso
                FROM meetings
                WHERE client_id = ? AND start_iso LIKE ?
                ORDER BY start_iso ASC
                """,
                (client_id, f"{date_str.strip()}%"),
            ).fetchall()

        busy: list[dict[str, Any]] = []
        busy_ranges: list[tuple[datetime, datetime]] = []
        for r in rows:
            s_dt = _parse_iso_dt(r["start_iso"])
            e_dt = _parse_iso_dt(r["end_iso"])
            busy.append(
                {
                    "id": r["id"],
                    "kind": r["kind"],
                    "title": r["title"],
                    "start_iso": r["start_iso"],
                    "end_iso": r["end_iso"],
                }
            )
            busy_ranges.append((s_dt, e_dt))

        free_slots: list[dict[str, str]] = []
        cursor = day_start
        delta = timedelta(minutes=max(15, slot_minutes))
        while cursor + delta <= day_end and len(free_slots) < 8:
            slot_end = cursor + delta
            overlaps = any(not (slot_end <= b_start or cursor >= b_end) for b_start, b_end in busy_ranges)
            if not overlaps:
                free_slots.append(
                    {
                        "start_iso": cursor.isoformat().replace("+00:00", "Z"),
                        "end_iso": slot_end.isoformat().replace("+00:00", "Z"),
                    }
                )
            cursor = slot_end

        return {
            "date": date_str.strip(),
            "busy_count": len(busy),
            "busy": busy,
            "free_slots": free_slots,
        }

    def schedule_event(
        self,
        *,
        client_id: str,
        run_id: str,
        action_id: str,
        title: str,
        start_iso: str,
        end_iso: str,
        attendees: list[str] | None = None,
        notes: str = "",
        kind: str = "meeting",
        db: sqlite3.Connection | None = None,
    ) -> dict[str, Any]:
        """Сохраняет встречу/напоминание в SQLite и записывает `.ics` файл в `calendar_dir`."""
        _parse_iso_dt(start_iso)
        _parse_iso_dt(end_iso)
        attendees = list(attendees or [])
        meeting_id = str(uuid4())
        ics_body = render_ics(
            uid=meeting_id,
            title=title,
            start_iso=start_iso,
            end_iso=end_iso,
            description=notes,
            attendees=attendees,
        )
        client_dir = (self.calendar_dir / _safe_slug(client_id, "default")).resolve()
        root_resolved = self.calendar_dir.resolve()
        if not client_dir.is_relative_to(root_resolved):
            raise ValueError("недопустимый путь календаря")
        client_dir.mkdir(parents=True, exist_ok=True)
        fname = f"{kind}_{_safe_slug(title, 'event')}_{meeting_id[:8]}.ics"
        ics_file = (client_dir / fname).resolve()
        if not ics_file.is_relative_to(client_dir):
            raise ValueError("недопустимое имя файла .ics")
        ics_file.write_text(ics_body, encoding="utf-8", newline="\n")

        now = time.time()

        def _insert(conn: sqlite3.Connection) -> dict[str, Any]:
            existing = conn.execute("SELECT * FROM meetings WHERE action_id=?", (action_id,)).fetchone()
            if existing is not None:
                return _meeting_row_to_dict(existing)
            conn.execute(
                """
                INSERT INTO meetings
                (id, client_id, run_id, action_id, kind, title, start_iso, end_iso,
                 attendees_json, notes, ics_path, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    meeting_id,
                    client_id,
                    run_id,
                    action_id,
                    kind,
                    title,
                    start_iso,
                    end_iso,
                    json.dumps(attendees, ensure_ascii=False),
                    notes,
                    str(ics_file),
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM meetings WHERE id=?", (meeting_id,)).fetchone()
            return _meeting_row_to_dict(row)

        if db is not None:
            return _insert(db)
        with self.connect() as conn:
            return _insert(conn)

    def schedule_followup_for_outreach(
        self,
        *,
        client_id: str,
        run_id: str,
        action_id: str,
        connector_name: str,
        target: str,
        followup_message: str,
        followup_days: int = 5,
        db: sqlite3.Connection | None = None,
    ) -> dict[str, Any]:
        """Создаёт локальное `.ics`-напоминание о follow-up через N дней после одобрения аутрича."""
        base_dt = datetime.now(timezone.utc) + timedelta(days=max(1, followup_days))
        start_dt = base_dt.replace(hour=10, minute=0, second=0, microsecond=0)
        end_dt = start_dt + timedelta(minutes=15)
        return self.schedule_event(
            client_id=client_id,
            run_id=run_id,
            action_id=f"followup-{action_id}",
            title=f"Follow-up: {connector_name} -> {target}",
            start_iso=start_dt.isoformat().replace("+00:00", "Z"),
            end_iso=end_dt.isoformat().replace("+00:00", "Z"),
            attendees=[connector_name],
            notes=followup_message,
            kind="followup",
            db=db,
        )

    def list_meetings(self, client_id: str) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT * FROM meetings WHERE client_id=? ORDER BY start_iso ASC",
                (client_id,),
            ).fetchall()
        return [_meeting_row_to_dict(r) for r in rows]


def _meeting_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "client_id": row["client_id"],
        "run_id": row["run_id"],
        "action_id": row["action_id"],
        "kind": row["kind"],
        "title": row["title"],
        "start_iso": row["start_iso"],
        "end_iso": row["end_iso"],
        "attendees": json.loads(row["attendees_json"] or "[]"),
        "notes": row["notes"],
        "ics_path": row["ics_path"],
        "created_at": row["created_at"],
    }


def save_meeting_brief_file(
    *,
    notes_dir: str | Path,
    client_id: str,
    title: str,
    content: str,
) -> Path:
    """Безопасно сохраняет локальное Markdown-досье к встрече (жёсткая защита от path traversal)."""
    if ".." in title or "/" in title or "\\" in title:
        raise ValueError("недопустимые символы пути в названии заметки")
    base = Path(notes_dir).resolve()
    client_dir = (base / _safe_slug(client_id, "default")).resolve()
    if not client_dir.is_relative_to(base):
        raise ValueError("path traversal в client_id")
    client_dir.mkdir(parents=True, exist_ok=True)
    slug = _safe_slug(title, "brief")
    target_path = (client_dir / f"{slug}.md").resolve()
    if not target_path.is_relative_to(client_dir):
        raise ValueError("path traversal в имени файла")
    clean_body = strip_invisible_chars(content).strip()
    target_path.write_text(f"# {strip_invisible_chars(title).strip()}\n\n{clean_body}\n", encoding="utf-8", newline="\n")
    return target_path


def list_meeting_briefs(notes_dir: str | Path, client_id: str) -> list[dict[str, str]]:
    base = Path(notes_dir).resolve()
    client_dir = (base / _safe_slug(client_id, "default")).resolve()
    if not client_dir.exists() or not client_dir.is_relative_to(base):
        return []
    return [
        {"name": p.name, "path": str(p), "preview": p.read_text(encoding="utf-8")[:200]}
        for p in sorted(client_dir.glob("*.md"))
    ]
