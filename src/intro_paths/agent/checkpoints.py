"""SQLite-хранилище пошаговых чекпойнтов (Working Memory) и журнала трасс (Traces)."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .observability import append_jsonl_event, compute_percentile, evaluate_alerts
from .state import AgentState, TraceSpan

_SCHEMA_LOCK = threading.Lock()


class CheckpointStore:
    """Хранит пошаговые снимки AgentState, журнал трасс (Traces) и агрегированную телеметрию запусков в SQLite.

    Не модифицирует существующие таблицы `runs` и `outbox`, обеспечивая 100% обратную совместимость.
    """

    def __init__(self, path: str | Path, *, trace_log_path: str | Path | None = None) -> None:
        self.path = str(path)
        self.trace_log_path = Path(trace_log_path) if trace_log_path is not None else None
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with _SCHEMA_LOCK:
            with self.connect() as db:
                db.execute("PRAGMA journal_mode=WAL;")
                db.executescript(
                    """
                CREATE TABLE IF NOT EXISTS checkpoints (
                    run_id TEXT NOT NULL,
                    client_id TEXT NOT NULL,
                    step INTEGER NOT NULL,
                    phase TEXT NOT NULL,
                    state_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY (run_id, step)
                );
                CREATE INDEX IF NOT EXISTS idx_checkpoints_run_client
                    ON checkpoints (run_id, client_id, step);

                CREATE TABLE IF NOT EXISTS traces (
                    id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    client_id TEXT NOT NULL,
                    step INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    duration_ms REAL NOT NULL,
                    tokens INTEGER NOT NULL DEFAULT 0,
                    cost_rub REAL NOT NULL DEFAULT 0.0,
                    details_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_traces_run_client
                    ON traces (run_id, client_id, created_at);

                CREATE TABLE IF NOT EXISTS run_metrics (
                    run_id TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    route TEXT NOT NULL,
                    status TEXT NOT NULL,
                    stop_reason TEXT NOT NULL,
                    steps INTEGER NOT NULL DEFAULT 0,
                    tool_calls INTEGER NOT NULL DEFAULT 0,
                    tool_errors INTEGER NOT NULL DEFAULT 0,
                    retries INTEGER NOT NULL DEFAULT 0,
                    tokens INTEGER NOT NULL DEFAULT 0,
                    cost_rub REAL NOT NULL DEFAULT 0.0,
                    duration_ms REAL NOT NULL DEFAULT 0.0,
                    guardrail_blocks INTEGER NOT NULL DEFAULT 0,
                    output_checks_json TEXT NOT NULL DEFAULT '[]',
                    user_request TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_run_metrics_client_created
                    ON run_metrics (client_id, created_at DESC);
                """
                )

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA busy_timeout=30000;")
            with db:
                yield db
        finally:
            db.close()

    def save_checkpoint(self, state: AgentState) -> None:
        state.touch()
        payload = state.model_dump_json()
        with self.connect() as db:
            db.execute(
                """
                INSERT OR REPLACE INTO checkpoints (run_id, client_id, step, phase, state_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (state.run_id, state.client_id, state.step_counter, state.phase, payload, state.updated_at),
            )

    def load_latest_checkpoint(self, run_id: str, client_id: str) -> AgentState | None:
        with self.connect() as db:
            row = db.execute(
                """
                SELECT state_json FROM checkpoints
                WHERE run_id = ? AND client_id = ?
                ORDER BY step DESC
                LIMIT 1
                """,
                (run_id, client_id),
            ).fetchone()
        if row is None:
            return None
        return AgentState.model_validate_json(row["state_json"])

    def list_checkpoints(self, run_id: str, client_id: str) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                """
                SELECT run_id, client_id, step, phase, created_at, state_json
                FROM checkpoints
                WHERE run_id = ? AND client_id = ?
                ORDER BY step ASC
                """,
                (run_id, client_id),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            parsed = json.loads(row["state_json"])
            out.append(
                {
                    "run_id": row["run_id"],
                    "step": row["step"],
                    "phase": row["phase"],
                    "status": parsed.get("status"),
                    "route": parsed.get("route"),
                    "created_at": row["created_at"],
                    "budget": parsed.get("budget"),
                    "taint": parsed.get("taint"),
                }
            )
        return out

    def add_trace(self, span: TraceSpan) -> None:
        with self.connect() as db:
            db.execute(
                """
                INSERT OR REPLACE INTO traces
                (id, run_id, client_id, step, kind, name, status, duration_ms, tokens, cost_rub, details_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    span.id,
                    span.run_id,
                    span.client_id,
                    span.step,
                    span.kind,
                    span.name,
                    span.status,
                    round(span.duration_ms, 3),
                    span.tokens,
                    round(span.cost_rub, 6),
                    json.dumps(span.details, ensure_ascii=False, default=str),
                    span.created_at,
                ),
            )
        if self.trace_log_path is not None:
            append_jsonl_event(
                {
                    "event": "trace_span",
                    "trace_id": span.run_id,
                    "span_id": span.id,
                    "client_id": span.client_id,
                    "step": span.step,
                    "kind": span.kind,
                    "name": span.name,
                    "status": span.status,
                    "duration_ms": round(span.duration_ms, 3),
                    "tokens": span.tokens,
                    "cost_rub": round(span.cost_rub, 6),
                    "details": span.details,
                },
                path=self.trace_log_path,
            )

    def record_run_summary(
        self,
        *,
        run_id: str,
        client_id: str,
        provider: str,
        model: str,
        route: str,
        status: str,
        stop_reason: str,
        steps: int,
        tool_calls: int,
        tool_errors: int,
        retries: int,
        tokens: int,
        cost_rub: float,
        duration_ms: float,
        guardrail_blocks: int,
        output_checks: list[str],
        user_request: str = "",
        created_at: float | None = None,
    ) -> None:
        ts = created_at if created_at is not None else time.time()
        with self.connect() as db:
            db.execute(
                """
                INSERT OR REPLACE INTO run_metrics
                (run_id, client_id, provider, model, route, status, stop_reason, steps, tool_calls,
                 tool_errors, retries, tokens, cost_rub, duration_ms, guardrail_blocks,
                 output_checks_json, user_request, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    client_id,
                    provider,
                    model,
                    route,
                    status,
                    stop_reason,
                    int(steps),
                    int(tool_calls),
                    int(tool_errors),
                    int(retries),
                    int(tokens),
                    round(float(cost_rub), 6),
                    round(float(duration_ms), 2),
                    int(guardrail_blocks),
                    json.dumps(list(output_checks), ensure_ascii=False),
                    user_request[:240],
                    ts,
                ),
            )
        if self.trace_log_path is not None:
            append_jsonl_event(
                {
                    "event": "run_summary",
                    "trace_id": run_id,
                    "client_id": client_id,
                    "provider": provider,
                    "model": model,
                    "route": route,
                    "status": status,
                    "stop_reason": stop_reason,
                    "steps": int(steps),
                    "tool_calls": int(tool_calls),
                    "tool_errors": int(tool_errors),
                    "retries": int(retries),
                    "tokens": int(tokens),
                    "cost_rub": round(float(cost_rub), 6),
                    "duration_ms": round(float(duration_ms), 2),
                    "guardrail_blocks": int(guardrail_blocks),
                    "output_checks": list(output_checks),
                },
                path=self.trace_log_path,
            )

    def list_recent_runs(self, client_id: str | None = None, *, limit: int = 50) -> list[dict[str, Any]]:
        with self.connect() as db:
            if client_id:
                rows = db.execute(
                    """
                    SELECT * FROM run_metrics
                    WHERE client_id = ?
                    ORDER BY created_at DESC
                    LIMIT ?
                    """,
                    (client_id, max(1, int(limit))),
                ).fetchall()
            else:
                rows = db.execute(
                    """
                    SELECT * FROM run_metrics
                    ORDER BY created_at DESC
                    LIMIT ?
                    """,
                    (max(1, int(limit)),),
                ).fetchall()
        return [
            {
                "run_id": r["run_id"],
                "client_id": r["client_id"],
                "provider": r["provider"],
                "model": r["model"],
                "route": r["route"],
                "status": r["status"],
                "stop_reason": r["stop_reason"],
                "steps": r["steps"],
                "tool_calls": r["tool_calls"],
                "tool_errors": r["tool_errors"],
                "retries": r["retries"],
                "tokens": r["tokens"],
                "cost_rub": r["cost_rub"],
                "duration_ms": r["duration_ms"],
                "guardrail_blocks": r["guardrail_blocks"],
                "output_checks": json.loads(r["output_checks_json"] or "[]"),
                "user_request": r["user_request"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def get_observability_summary(self, client_id: str | None = None, *, limit: int = 200) -> dict[str, Any]:
        """Агрегирует метрики запусков, спанов, Guardrails, p50/p95 латентность и алерты."""
        runs = self.list_recent_runs(client_id=client_id, limit=limit)
        durations = [float(r["duration_ms"]) for r in runs]
        completed = sum(1 for r in runs if r["status"] == "completed")
        waiting = sum(1 for r in runs if r["status"] == "waiting_approval")
        failed = sum(1 for r in runs if r["status"] == "failed")
        llm_err_runs = sum(1 for r in runs if r["stop_reason"] == "llm_error")
        total_tokens = sum(int(r["tokens"]) for r in runs)
        total_cost = round(sum(float(r["cost_rub"]) for r in runs), 6)
        total_retries = sum(int(r["retries"]) for r in runs)
        total_blocks = sum(int(r["guardrail_blocks"]) for r in runs)

        # Разбивка по моделям
        by_model_map: dict[tuple[str, str], dict[str, Any]] = {}
        for r in runs:
            key = (r["provider"], r["model"])
            bucket = by_model_map.setdefault(
                key,
                {
                    "provider": r["provider"],
                    "model": r["model"],
                    "runs": 0,
                    "ok_runs": 0,
                    "output_rejected": 0,
                    "llm_errors": 0,
                    "retries": 0,
                    "tokens": 0,
                    "cost_rub": 0.0,
                    "_durations": [],
                },
            )
            bucket["runs"] += 1
            if r["status"] in ("completed", "waiting_approval"):
                bucket["ok_runs"] += 1
            if r["stop_reason"] == "output_rejected":
                bucket["output_rejected"] += 1
            if r["stop_reason"] == "llm_error":
                bucket["llm_errors"] += 1
            bucket["retries"] += int(r["retries"])
            bucket["tokens"] += int(r["tokens"])
            bucket["cost_rub"] = round(bucket["cost_rub"] + float(r["cost_rub"]), 6)
            bucket["_durations"].append(float(r["duration_ms"]))

        by_model: list[dict[str, Any]] = []
        for b in by_model_map.values():
            durs = b.pop("_durations")
            b["avg_ms"] = round(sum(durs) / len(durs), 1) if durs else 0.0
            b["p50_ms"] = compute_percentile(durs, 50)
            b["p95_ms"] = compute_percentile(durs, 95)
            b["success_rate_pct"] = round(100.0 * b["ok_runs"] / max(1, b["runs"]), 1)
            by_model.append(b)
        by_model.sort(key=lambda x: (-x["runs"], x["model"]))

        # Разбивка по типам спанов и Guardrails из таблицы traces
        with self.connect() as db:
            if client_id:
                span_rows = db.execute(
                    """
                    SELECT kind, name, status, duration_ms, details_json
                    FROM traces WHERE client_id = ?
                    ORDER BY created_at DESC LIMIT 2000
                    """,
                    (client_id,),
                ).fetchall()
            else:
                span_rows = db.execute(
                    """
                    SELECT kind, name, status, duration_ms, details_json
                    FROM traces ORDER BY created_at DESC LIMIT 2000
                    """
                ).fetchall()

        by_kind_map: dict[str, dict[str, Any]] = {}
        guardrails: dict[str, int] = {
            "output_rejected": sum(1 for r in runs if r["stop_reason"] == "output_rejected"),
            "unsupported_number": 0,
            "external_link_or_markup": 0,
            "secret_leak": 0,
            "owasp_asi06": 0,
            "pii_leak_guard": 0,
            "rule_of_two": 0,
            "budget_or_token_limit": sum(
                1 for r in runs if r["stop_reason"] in ("token_limit", "budget_limit", "time_limit")
            ),
        }
        for r in runs:
            for chk in r["output_checks"]:
                if chk in guardrails:
                    guardrails[chk] += 1

        for sr in span_rows:
            k = sr["kind"]
            bk = by_kind_map.setdefault(k, {"kind": k, "count": 0, "errors": 0, "blocked": 0, "_durs": []})
            bk["count"] += 1
            if sr["status"] == "error":
                bk["errors"] += 1
            elif sr["status"] == "blocked":
                bk["blocked"] += 1
            bk["_durs"].append(float(sr["duration_ms"]))

            if k == "guardrail" and sr["name"] == "rule_of_two":
                guardrails["rule_of_two"] += 1
            elif k in ("tool", "mcp") and sr["status"] == "error":
                if sr["name"] == "save_preference":
                    guardrails["owasp_asi06"] += 1
                elif sr["name"] == "web_search":
                    guardrails["pii_leak_guard"] += 1

        by_span_kind: list[dict[str, Any]] = []
        for bk in by_kind_map.values():
            durs = bk.pop("_durs")
            bk["avg_ms"] = round(sum(durs) / len(durs), 2) if durs else 0.0
            bk["p95_ms"] = compute_percentile(durs, 95)
            by_span_kind.append(bk)
        by_span_kind.sort(key=lambda x: -x["count"])

        summary: dict[str, Any] = {
            "total_runs": len(runs),
            "completed_runs": completed,
            "waiting_approval_runs": waiting,
            "failed_runs": failed,
            "llm_error_runs": llm_err_runs,
            "total_tokens": total_tokens,
            "total_cost_rub": total_cost,
            "total_retries": total_retries,
            "total_guardrail_blocks": total_blocks,
            "avg_ms": round(sum(durations) / len(durations), 1) if durations else 0.0,
            "p50_ms": compute_percentile(durations, 50),
            "p95_ms": compute_percentile(durations, 95),
            "by_model": by_model,
            "by_span_kind": by_span_kind,
            "guardrails": guardrails,
            "recent_runs": runs[:50],
        }
        summary["alerts"] = evaluate_alerts(summary)
        return summary

    def list_traces(self, run_id: str, client_id: str) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                """
                SELECT id, run_id, client_id, step, kind, name, status, duration_ms,
                       tokens, cost_rub, details_json, created_at
                FROM traces
                WHERE run_id = ? AND client_id = ?
                ORDER BY created_at ASC, rowid ASC
                """,
                (run_id, client_id),
            ).fetchall()
        return [
            {
                "id": r["id"],
                "run_id": r["run_id"],
                "step": r["step"],
                "kind": r["kind"],
                "name": r["name"],
                "status": r["status"],
                "duration_ms": r["duration_ms"],
                "tokens": r["tokens"],
                "cost_rub": r["cost_rub"],
                "details": json.loads(r["details_json"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def export_traces_jsonl(self, run_id: str, client_id: str) -> str:
        traces = self.list_traces(run_id, client_id)
        return "\n".join(json.dumps(t, ensure_ascii=False) for t in traces)
