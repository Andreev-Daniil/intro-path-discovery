"""CRM-трекер аутрича в SQLite и защита контактов от «выгорания» (Connector Cooldown Guard)."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

OUTREACH_STATUSES = ("queued", "sent", "replied", "intro_made", "declined")
OutreachStatus = Literal["queued", "sent", "replied", "intro_made", "declined"]


class OutreachTracker:
    """Хранит историю одобренных запросов на знакомство и активные окна cooldown по посредникам."""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS outreach_tracker (
                    id TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    action_id TEXT UNIQUE NOT NULL,
                    connector_id TEXT NOT NULL,
                    connector_name TEXT NOT NULL,
                    target TEXT NOT NULL,
                    role_profile TEXT NOT NULL,
                    status TEXT NOT NULL,
                    outreach_kit_json TEXT NOT NULL,
                    note TEXT NOT NULL DEFAULT '',
                    cooldown_until REAL NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_outreach_client_connector
                    ON outreach_tracker (client_id, connector_id, cooldown_until);
                """
            )

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def record_approved_outreach(
        self,
        *,
        client_id: str,
        run_id: str,
        action_id: str,
        connector_id: str,
        connector_name: str,
        target: str,
        role_profile: str = "bd_founder",
        outreach_kit: dict[str, Any] | None = None,
        cooldown_days: int = 14,
        db: sqlite3.Connection | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Записывает одобренный аутрич (может выполняться в общей транзакции SQLite с outbox)."""
        ts = now if now is not None else time.time()
        cooldown_until = ts + max(0, cooldown_days) * 86400.0
        outreach_id = str(uuid4())
        kit_json = json.dumps(outreach_kit or {}, ensure_ascii=False)

        def _insert(conn: sqlite3.Connection) -> dict[str, Any]:
            existing = conn.execute(
                "SELECT * FROM outreach_tracker WHERE action_id=?",
                (action_id,),
            ).fetchone()
            if existing is not None:
                return _row_to_dict(existing)
            conn.execute(
                """
                INSERT INTO outreach_tracker
                (id, client_id, run_id, action_id, connector_id, connector_name, target,
                 role_profile, status, outreach_kit_json, note, cooldown_until, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    outreach_id,
                    client_id,
                    run_id,
                    action_id,
                    connector_id,
                    connector_name,
                    target,
                    role_profile,
                    "queued",
                    kit_json,
                    "",
                    cooldown_until,
                    ts,
                    ts,
                ),
            )
            row = conn.execute("SELECT * FROM outreach_tracker WHERE id=?", (outreach_id,)).fetchone()
            return _row_to_dict(row)

        if db is not None:
            return _insert(db)
        with self.connect() as conn:
            return _insert(conn)

    def get_active_cooldowns(self, client_id: str, *, now: float | None = None) -> dict[str, dict[str, Any]]:
        """Возвращает {connector_id: info} для посредников, находящихся в окне cooldown."""
        ts = now if now is not None else time.time()
        with self.connect() as db:
            rows = db.execute(
                """
                SELECT connector_id, connector_name, target, status, cooldown_until, created_at
                FROM outreach_tracker
                WHERE client_id = ? AND cooldown_until > ? AND status != 'declined'
                ORDER BY cooldown_until DESC
                """,
                (client_id, ts),
            ).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            cid = r["connector_id"]
            if cid not in out:
                days_left = max(1, int((r["cooldown_until"] - ts) / 86400.0 + 0.99))
                out[cid] = {
                    "connector_id": cid,
                    "connector_name": r["connector_name"],
                    "last_target": r["target"],
                    "status": r["status"],
                    "cooldown_until": r["cooldown_until"],
                    "days_left": days_left,
                }
        return out

    def list_outreach(self, client_id: str, *, status: str | None = None) -> list[dict[str, Any]]:
        with self.connect() as db:
            if status:
                rows = db.execute(
                    """
                    SELECT * FROM outreach_tracker
                    WHERE client_id=? AND status=?
                    ORDER BY created_at DESC
                    """,
                    (client_id, status),
                ).fetchall()
            else:
                rows = db.execute(
                    """
                    SELECT * FROM outreach_tracker
                    WHERE client_id=?
                    ORDER BY created_at DESC
                    """,
                    (client_id,),
                ).fetchall()
        return [_row_to_dict(r) for r in rows]

    def update_status(
        self,
        client_id: str,
        outreach_id: str,
        *,
        status: OutreachStatus,
        note: str | None = None,
    ) -> dict[str, Any] | None:
        if status not in OUTREACH_STATUSES:
            raise ValueError(f"недопустимый статус {status!r}; допустимо: {', '.join(OUTREACH_STATUSES)}")
        now = time.time()
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM outreach_tracker WHERE id=? AND client_id=?",
                (outreach_id, client_id),
            ).fetchone()
            if row is None:
                return None
            new_note = row["note"] if note is None else note
            # Если контакт отклонил/отпал, можно снять cooldown при желании или оставить; оставляем историю.
            db.execute(
                "UPDATE outreach_tracker SET status=?, note=?, updated_at=? WHERE id=? AND client_id=?",
                (status, new_note, now, outreach_id, client_id),
            )
            updated = db.execute("SELECT * FROM outreach_tracker WHERE id=?", (outreach_id,)).fetchone()
        return _row_to_dict(updated)


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "client_id": row["client_id"],
        "run_id": row["run_id"],
        "action_id": row["action_id"],
        "connector_id": row["connector_id"],
        "connector_name": row["connector_name"],
        "target": row["target"],
        "role_profile": row["role_profile"],
        "status": row["status"],
        "outreach_kit": json.loads(row["outreach_kit_json"] or "{}"),
        "note": row["note"],
        "cooldown_until": row["cooldown_until"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
