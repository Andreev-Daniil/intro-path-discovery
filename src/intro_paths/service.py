"""Owner-scoped HTTP service powered by the unified industrial AgentHarness.

Preserves 100% backward compatibility with D32 endpoints and SQLite `runs`/`outbox` schemas,
while adding per-step Checkpoints, Resume, Traces, Long-Term Memory (OWASP ASI06), and `/confirm`.
"""
from __future__ import annotations

import hmac
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import asdict, replace
from pathlib import Path
from typing import Literal
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from .agent.checkpoints import CheckpointStore
from .agent.config import load_config
from .agent.crm import OUTREACH_STATUSES, OutreachStatus, OutreachTracker
from .agent.harness import AgentHarness
from .agent.llm import make_llm
from .agent.local_actions import CalendarStore, list_meeting_briefs, save_meeting_brief_file
from .agent.loop import make_session
from .agent.memory import ALLOWED_CATEGORIES, MemoryStore
from .agent.observability import render_prometheus_metrics, to_otlp_payload
from .agent.roles import get_role_profile, list_role_profiles


class RunInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request: str = Field(min_length=1, max_length=4000)
    target: str = Field(min_length=1, max_length=120)
    kind: Literal["company", "person"] = "company"
    allow_action: StrictBool = False
    mode: Literal["auto", "workflow", "agent"] | None = None
    role_profile: Literal["bd_founder", "recruiter", "job_seeker"] | None = None
    web_search_mode: Literal["live", "snapshot", "disabled"] | None = None
    use_memory: StrictBool = True


class OutreachUpdateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: OutreachStatus
    note: str | None = Field(default=None, max_length=500)


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approve: StrictBool


class ConfirmInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: str = Field(min_length=1, max_length=128)
    action_id: str = Field(min_length=1, max_length=128)
    approve: StrictBool


class MemoryInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    category: Literal["tone", "language", "role", "bio", "excluded_contact", "target_preference"]
    key: str = Field(min_length=1, max_length=64)
    value: str = Field(min_length=1, max_length=300)


class Store:
    def __init__(self, path):
        self.path = str(path)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY, request_key TEXT UNIQUE NOT NULL,
                    input TEXT NOT NULL, state TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS outbox (
                    action_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, payload TEXT NOT NULL);
                """
            )
        self.checkpoints = CheckpointStore(
            self.path,
            trace_log_path=Path(self.path).parent / "agent_traces.jsonl",
        )
        self.memory = MemoryStore(self.path)
        self.outreach = OutreachTracker(self.path)

    def recover(self):
        # One process/worker per DB; interrupted requests can be explicitly resumed via POST /runs/{id}/resume.
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for row in db.execute("SELECT id,state FROM runs").fetchall():
                state = json.loads(row["state"])
                if state["status"] == "running":
                    state["status"] = "interrupted"
                    state["error"] = "Service restarted; call POST /runs/{id}/resume or submit a new request key"
                    db.execute("UPDATE runs SET state=? WHERE id=?", (json.dumps(state), row["id"]))

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def get(self, run_id, client_id):
        with self.connect() as db:
            row = db.execute("SELECT state FROM runs WHERE id=?", (run_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "Run not found")
        state = json.loads(row["state"])
        if state.get("client_id") != client_id:
            raise HTTPException(404, "Run not found")
        return state


def create_app(
    *,
    root=None,
    db_path=None,
    cfg=None,
    api_token=None,
    approval_token=None,
    llm_factory=None,
    approval_ttl=600,
    clients=None,
):
    root = Path(root or Path.cwd())
    cfg = cfg or load_config(root / os.getenv("INTRO_SERVICE_CONFIG", "config/agent.demo.toml"))
    api_token = api_token or os.getenv("INTRO_API_TOKEN", "")
    approval_token = approval_token or os.getenv("INTRO_APPROVAL_TOKEN", "")
    if clients is None:
        config_path = os.getenv("INTRO_CLIENTS_FILE")
        clients = (
            json.loads((root / config_path).read_text(encoding="utf-8"))
            if config_path
            else {"default": {"api_token": api_token, "approval_token": approval_token, "network": cfg.network}}
        )
    tokens = [entry.get(role, "") for entry in clients.values() for role in ("api_token", "approval_token")]
    if not clients or not all(tokens) or len(tokens) != len(set(tokens)):
        raise ValueError("Each client needs distinct, globally unique API and approval tokens")
    if any(not entry.get("network") for entry in clients.values()):
        raise ValueError("Each client needs a server-configured network")
    store = Store(db_path or root / os.getenv("INTRO_SERVICE_DB", "data/service.sqlite3"))
    store.recover()
    cal_dir = Path(cfg.calendar_dir) if Path(cfg.calendar_dir).is_absolute() else (root / cfg.calendar_dir)
    notes_dir = Path(cfg.notes_dir) if Path(cfg.notes_dir).is_absolute() else (root / cfg.notes_dir)
    calendar = CalendarStore(store.path, calendar_dir=cal_dir)
    app = FastAPI(title="Intro-Paths — Промышленный ИИ-агент (Harness + MCP + Checkpoints)")
    app.state.store = store
    app.state.checkpoints = store.checkpoints
    app.state.memory = store.memory
    app.state.outreach = store.outreach
    app.state.calendar = calendar

    secret_values = list(tokens)

    def auth(role):
        def check(authorization: str = Header(default="")):
            for client_id, entry in clients.items():
                if hmac.compare_digest(authorization.encode(), ("Bearer " + entry[role]).encode()):
                    return client_id
            raise HTTPException(401, "Invalid capability")

        return check

    client = auth("api_token")
    human = auth("approval_token")

    def _apply_decision(run_id: str, action_id: str, approve: bool, client_id: str) -> dict:
        # Decision, state transition and side effect share one SQLite transaction.
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT state FROM runs WHERE id=?", (run_id,)).fetchone()
            if not row:
                raise HTTPException(404, "Run not found")
            state = json.loads(row["state"])
            if state.get("client_id") != client_id:
                raise HTTPException(404, "Run not found")
            action = next((a for a in state["actions"] if a["id"] == action_id), None)
            if not action:
                raise HTTPException(404, "Action not found")
            wanted = "approved" if approve else "rejected"
            if action["status"] != "pending":
                if action["status"] == wanted:
                    return state
                raise HTTPException(409, "Decision is final")
            if time.time() >= action["expires_at"]:
                action["status"] = "expired"
            else:
                action["status"] = wanted
                if approve:
                    tool_name = action.get("tool_name", "request_introduction")
                    if tool_name == "schedule_meeting":
                        ev = calendar.schedule_event(
                            client_id=client_id,
                            run_id=run_id,
                            action_id=action_id,
                            title=str(action["args"]["title"]),
                            start_iso=str(action["args"]["start_iso"]),
                            end_iso=str(action["args"]["end_iso"]),
                            attendees=list(action["args"].get("attendees") or []),
                            notes=str(action["args"].get("notes") or ""),
                            kind="meeting",
                            db=db,
                        )
                        payload = {**action["args"], "tool": "schedule_meeting", "meeting_id": ev["id"], "ics_path": ev["ics_path"], "status": "scheduled_locally"}
                        db.execute("INSERT INTO outbox VALUES (?,?,?)", (action_id, run_id, json.dumps(payload)))
                        action["ics_path"] = ev["ics_path"]
                    elif tool_name == "save_meeting_brief":
                        brief_path = save_meeting_brief_file(
                            notes_dir=notes_dir,
                            client_id=client_id,
                            title=str(action["args"]["title"]),
                            content=str(action["args"]["content"]),
                        )
                        payload = {**action["args"], "tool": "save_meeting_brief", "path": str(brief_path), "status": "saved_locally"}
                        db.execute("INSERT INTO outbox VALUES (?,?,?)", (action_id, run_id, json.dumps(payload)))
                        action["brief_path"] = str(brief_path)
                    else:
                        payload = {**action["args"], "status": "queued_for_manual_send"}
                        db.execute("INSERT INTO outbox VALUES (?,?,?)", (action_id, run_id, json.dumps(payload)))
                        store.outreach.record_approved_outreach(
                            client_id=client_id,
                            run_id=run_id,
                            action_id=action_id,
                            connector_id=str(action["args"].get("connector_id", "")),
                            connector_name=str(action.get("connector_name", "")),
                            target=str(action["args"].get("target", "")),
                            role_profile=str(action.get("role_profile", cfg.role_profile)),
                            outreach_kit=action.get("outreach_kit"),
                            cooldown_days=cfg.connector_cooldown_days,
                            db=db,
                        )
                        kit = action.get("outreach_kit") or {}
                        if isinstance(kit, dict) and kit.get("followup_message"):
                            role_obj = get_role_profile(str(action.get("role_profile", cfg.role_profile)))
                            fu = calendar.schedule_followup_for_outreach(
                                client_id=client_id,
                                run_id=run_id,
                                action_id=action_id,
                                connector_name=str(action.get("connector_name", "")),
                                target=str(action["args"].get("target", "")),
                                followup_message=str(kit["followup_message"]),
                                followup_days=role_obj.followup_days,
                                db=db,
                            )
                            action["followup_ics_path"] = fu["ics_path"]
            action["decided_at"] = time.time()
            state["status"] = (
                "waiting_approval"
                if any(a["status"] == "pending" for a in state["actions"])
                else "completed"
            )
            db.execute("UPDATE runs SET state=? WHERE id=?", (json.dumps(state), run_id))
        if action["status"] == "expired":
            raise HTTPException(409, "Approval expired")
        return state

    def _execute_harness(
        run_id: str,
        client_id: str,
        body: RunInput,
        *,
        resume_state=None,
    ) -> dict:
        state = {
            "id": run_id,
            "client_id": client_id,
            "status": "running",
            "input": body.model_dump(),
            "actions": [],
            "result": None,
            "created_at": time.time(),
        }
        try:
            session_cfg = replace(
                cfg,
                network=clients[client_id]["network"],
                web_search_mode=body.web_search_mode or cfg.web_search_mode,
            )
            session = make_session(session_cfg, lambda _: False, root=root)
            local_cfg = replace(session_cfg, script=str(root / cfg.script)) if cfg.provider == "scripted" else session_cfg
            llm = llm_factory() if llm_factory else make_llm(local_cfg)
            harness = AgentHarness(
                cfg=local_cfg,
                session=session,
                llm=llm,
                client_id=client_id,
                checkpoints=store.checkpoints,
                memory=store.memory,
                outreach=store.outreach,
                calendar=calendar,
                approval_ttl=approval_ttl,
                secret_values=secret_values,
                root=root,
                hitl_mode="pending_card",
            )
            agent_state, result = harness.run(
                body.request,
                run_id=run_id,
                target=body.target,
                kind=body.kind,
                allow_action=body.allow_action,
                mode=body.mode,
                role_profile=body.role_profile,
                use_memory=body.use_memory,
                enforce_target_scope=True,
                mark_untrusted=True,
                enforce_output_checks=True,
                resume_state=resume_state,
            )
            state["actions"] = agent_state.actions
            state["result"] = asdict(result)
            state["answer_format"] = "plain_text"
            state["output_checks"] = agent_state.output_checks
            state["status"] = agent_state.status
            state["route"] = agent_state.route
            state["role_profile"] = agent_state.role_profile
            state["web_sources"] = agent_state.web_sources
            state["budget"] = agent_state.budget.model_dump()
            state["taint"] = agent_state.taint.model_dump()
            state["memory_ids"] = agent_state.memory_ids
        except Exception as exc:
            state["status"] = "failed"
            state["error"] = type(exc).__name__
            for action in state["actions"]:
                action["status"] = "cancelled"
        with store.connect() as db:
            db.execute("UPDATE runs SET state=? WHERE id=?", (json.dumps(state), run_id))
        if (state.get("result") or {}).get("stop_reason") == "llm_error":
            raise HTTPException(503, {"request_id": run_id, "message": "Модель недоступна"})
        return state

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.post("/runs")
    def start(
        body: RunInput,
        idempotency_key: str = Header(min_length=1, max_length=128),
        client_id: str = Depends(client),
    ):
        scoped_key = json.dumps([client_id, idempotency_key])
        encoded = body.model_dump_json()
        run_id = str(uuid4())
        initial_state = {
            "id": run_id,
            "client_id": client_id,
            "status": "running",
            "input": body.model_dump(),
            "actions": [],
            "result": None,
            "created_at": time.time(),
        }
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT input,state FROM runs WHERE request_key=?", (scoped_key,)).fetchone()
            if previous:
                if previous["input"] != encoded:
                    raise HTTPException(409, "Idempotency key belongs to a different request")
                return json.loads(previous["state"])
            db.execute(
                "INSERT INTO runs VALUES (?,?,?,?)",
                (run_id, scoped_key, encoded, json.dumps(initial_state)),
            )
        return _execute_harness(run_id, client_id, body)

    @app.post("/runs/{run_id}/resume")
    def resume(
        run_id: str,
        idempotency_key: str = Header(min_length=1, max_length=128),
        client_id: str = Depends(client),
    ):
        """Возобновляет прерванный запуск с последнего пошагового чекпойнта в SQLite."""
        current = store.get(run_id, client_id)
        if current["status"] in ("completed", "waiting_approval"):
            return current
        if current["status"] != "interrupted":
            raise HTTPException(409, f"Run cannot be resumed from status {current['status']!r}")
        cp = store.checkpoints.load_latest_checkpoint(run_id, client_id)
        if cp is None:
            raise HTTPException(409, "No checkpoint available to resume")
        body = RunInput.model_validate(current["input"])
        return _execute_harness(run_id, client_id, body, resume_state=cp)

    @app.get("/runs/{run_id}")
    def get(run_id: str, client_id: str = Depends(client)):
        return store.get(run_id, client_id)

    @app.get("/runs/{run_id}/checkpoints")
    def checkpoints_view(run_id: str, client_id: str = Depends(client)):
        store.get(run_id, client_id)
        return store.checkpoints.list_checkpoints(run_id, client_id)

    @app.get("/runs/{run_id}/traces")
    def traces_view(
        run_id: str,
        format: str = Query("json", pattern="^(json|otlp)$"),
        client_id: str = Depends(client),
    ):
        run_state = store.get(run_id, client_id)
        spans = store.checkpoints.list_traces(run_id, client_id)
        if format == "otlp":
            return to_otlp_payload(
                run_id,
                spans,
                model=cfg.model,
                provider=cfg.provider,
            )
        return spans

    @app.get("/observability/summary")
    def observability_summary(
        limit: int = Query(200, ge=1, le=1000),
        client_id: str = Depends(client),
    ):
        """Агрегированная телеметрия по запускам клиента: p50/p95 latency, модели, Guardrails и алерты."""
        return store.checkpoints.get_observability_summary(client_id=client_id, limit=limit)

    @app.get("/metrics", response_class=PlainTextResponse)
    def prometheus_metrics():
        """Метрики агента в формате Prometheus (text/plain; version=0.0.4)."""
        summary = store.checkpoints.get_observability_summary(client_id=None, limit=500)
        return PlainTextResponse(
            render_prometheus_metrics(summary),
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    @app.get("/review/{run_id}")
    def review(run_id: str, client_id: str = Depends(human)):
        return store.get(run_id, client_id)

    @app.post("/runs/{run_id}/actions/{action_id}/decision")
    def decide(run_id: str, action_id: str, body: Decision, client_id: str = Depends(human)):
        return _apply_decision(run_id, action_id, body.approve, client_id)

    @app.post("/confirm")
    def confirm(body: ConfirmInput, client_id: str = Depends(human)):
        """Алиас подтверждения действия по стандарту HITL (/confirm с проверкой action_id, владельца и TTL)."""
        return _apply_decision(body.run_id, body.action_id, body.approve, client_id)

    @app.get("/outbox")
    def outbox(client_id: str = Depends(human)):
        with store.connect() as db:
            rows = db.execute(
                "SELECT o.*, r.state FROM outbox o JOIN runs r ON r.id=o.run_id ORDER BY o.rowid"
            ).fetchall()
        return [
            {"action_id": r["action_id"], "run_id": r["run_id"], "payload": json.loads(r["payload"])}
            for r in rows
            if json.loads(r["state"]).get("client_id") == client_id
        ]

    @app.get("/memory")
    def list_memory(client_id: str = Depends(client)):
        return store.memory.list_all(client_id)

    @app.post("/memory")
    def save_memory(body: MemoryInput, client_id: str = Depends(client)):
        try:
            return store.memory.save(
                client_id=client_id,
                category=body.category,
                key=body.key,
                value=body.value,
                provenance="user_explicit",
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.delete("/memory/{memory_id}")
    def delete_memory(memory_id: str, client_id: str = Depends(client)):
        if not store.memory.delete(client_id, memory_id):
            raise HTTPException(404, "Memory entry not found")
        return {"deleted": True, "id": memory_id}

    @app.get("/roles")
    def roles_view():
        return list_role_profiles()

    @app.get("/outreach")
    def outreach_list(status: str | None = None, client_id: str = Depends(client)):
        if status is not None and status not in OUTREACH_STATUSES:
            raise HTTPException(400, f"Invalid status {status!r}")
        return store.outreach.list_outreach(client_id, status=status)

    @app.patch("/outreach/{outreach_id}")
    def outreach_update(outreach_id: str, body: OutreachUpdateInput, client_id: str = Depends(client)):
        updated = store.outreach.update_status(client_id, outreach_id, status=body.status, note=body.note)
        if updated is None:
            raise HTTPException(404, "Outreach record not found")
        return updated

    @app.get("/meetings")
    def meetings_list(client_id: str = Depends(client)):
        return calendar.list_meetings(client_id)

    @app.get("/notes")
    def notes_list(client_id: str = Depends(client)):
        return list_meeting_briefs(notes_dir, client_id)

    return app
