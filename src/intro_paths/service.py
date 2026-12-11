"""Owner-scoped HTTP service. Only a separate human capability can commit an action."""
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

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from .agent.config import load_config
from .agent.llm import make_llm
from .agent.loop import make_session, run_agent
from .agent.tools import ToolError, build_tools
from .normalize import normalize_org
from .agent.security import check_answer


class RunInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request: str = Field(min_length=1, max_length=4000)
    target: str = Field(min_length=1, max_length=120)
    kind: Literal["company", "person"] = "company"
    allow_action: StrictBool = False


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approve: StrictBool


class Store:
    def __init__(self, path):
        self.path = str(path)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY, request_key TEXT UNIQUE NOT NULL,
                    input TEXT NOT NULL, state TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS outbox (
                    action_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, payload TEXT NOT NULL);
            ''')

    def recover(self):
        # One process/worker per DB; interrupted requests are never automatically replayed.
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            for row in db.execute('SELECT id,state FROM runs').fetchall():
                state = json.loads(row['state'])
                if state['status'] == 'running':
                    state['status'] = 'interrupted'
                    state['error'] = 'Service restarted; submit a new request key to retry'
                    db.execute('UPDATE runs SET state=? WHERE id=?', (json.dumps(state), row['id']))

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
            row = db.execute('SELECT state FROM runs WHERE id=?', (run_id,)).fetchone()
        if row is None:
            raise HTTPException(404, 'Run not found')
        state = json.loads(row['state'])
        if state.get('client_id') != client_id:
            raise HTTPException(404, 'Run not found')
        return state


def create_app(*, root=None, db_path=None, cfg=None, api_token=None, approval_token=None,
               llm_factory=None, approval_ttl=600, clients=None):
    root = Path(root or Path.cwd())
    cfg = cfg or load_config(root / os.getenv('INTRO_SERVICE_CONFIG', 'config/agent.demo.toml'))
    api_token = api_token or os.getenv('INTRO_API_TOKEN', '')
    approval_token = approval_token or os.getenv('INTRO_APPROVAL_TOKEN', '')
    if clients is None:
        config_path = os.getenv('INTRO_CLIENTS_FILE')
        clients = json.loads((root / config_path).read_text(encoding='utf-8')) if config_path else {
            'default': {'api_token': api_token, 'approval_token': approval_token, 'network': cfg.network}}
    tokens = [entry.get(role, '') for entry in clients.values() for role in ('api_token', 'approval_token')]
    if not clients or not all(tokens) or len(tokens) != len(set(tokens)):
        raise ValueError('Each client needs distinct, globally unique API and approval tokens')
    if any(not entry.get('network') for entry in clients.values()):
        raise ValueError('Each client needs a server-configured network')
    store = Store(db_path or root / os.getenv('INTRO_SERVICE_DB', 'data/service.sqlite3'))
    store.recover()
    app = FastAPI(title='Д32 — Надёжный Intro-Paths агент')
    app.state.store = store

    def auth(role):
        def check(authorization: str = Header(default='')):
            for client_id, entry in clients.items():
                if hmac.compare_digest(authorization.encode(), ('Bearer ' + entry[role]).encode()):
                    return client_id
            raise HTTPException(401, 'Invalid capability')
        return check

    client = auth('api_token')
    human = auth('approval_token')

    @app.get('/health')
    def health():
        return {'status': 'ok'}

    @app.post('/runs')
    def start(body: RunInput, idempotency_key: str = Header(min_length=1, max_length=128),
              client_id: str = Depends(client)):
        idempotency_key = json.dumps([client_id, idempotency_key])
        encoded = body.model_dump_json()
        run_id = str(uuid4())
        state = {'id': run_id, 'client_id': client_id, 'status': 'running', 'input': body.model_dump(),
                 'actions': [], 'result': None, 'created_at': time.time()}
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            previous = db.execute('SELECT input,state FROM runs WHERE request_key=?',
                                  (idempotency_key,)).fetchone()
            if previous:
                if previous['input'] != encoded:
                    raise HTTPException(409, 'Idempotency key belongs to a different request')
                return json.loads(previous['state'])
            db.execute('INSERT INTO runs VALUES (?,?,?,?)',
                       (run_id, idempotency_key, encoded, json.dumps(state)))
        try:
            session_cfg = replace(cfg, network=clients[client_id]['network'])
            session = make_session(session_cfg, lambda _: False, root=root)
            eligible = set()
            registry = {t.name: replace(t) for t in build_tools()}
            # Target and action permission are supplied by the authenticated caller, never by LLM data.
            for name in ('enrich_target', 'find_intro_paths'):
                tool = registry[name]
                original = tool.handler

                def read(session, args, handler=original, name=name):
                    if normalize_org(args['target']) != normalize_org(body.target) or args['kind'] != body.kind:
                        raise ToolError('Policy: target is outside the user request')
                    result = handler(session, args)
                    if name == 'find_intro_paths':
                        eligible.update(p['connector_id'] for p in result['paths'])
                    return result
                tool.handler = read

            def propose(session, args):
                if not body.allow_action:
                    raise ToolError('Policy: user authorized search only')
                if normalize_org(args['target']) != normalize_org(body.target):
                    raise ToolError('Policy: target is outside the user request')
                if args['connector_id'] not in eligible:
                    raise ToolError('Policy: connector must come from this run search results')
                if len(state['actions']) >= cfg.max_intro_requests:
                    raise ToolError('Policy: action limit reached')
                # A proposal is data, never an executed action. It is persisted with the run below.
                action = {'id': str(uuid4()), 'status': 'pending', 'args': {**args, 'target': body.target},
                          'connector_name': session.network.contacts[args['connector_id']].full_name,
                          'expires_at': time.time() + approval_ttl}
                state['actions'].append(action)
                return {'action_id': action['id'], 'status': 'pending_human_approval', 'queued': False}

            registry['request_introduction'].handler = propose
            registry['request_introduction'].needs_confirmation = None
            if not body.allow_action:
                del registry['request_introduction']
            local_cfg = replace(cfg, script=str(root / cfg.script)) if cfg.provider == 'scripted' else cfg
            llm = llm_factory() if llm_factory else make_llm(local_cfg)
            result = run_agent(body.request + '\nUser-selected target: ' + body.target,
                               llm=llm, session=session, tool_registry=registry, mark_untrusted=True, max_tool_calls=10, max_repeated_calls=2)
            state['result'] = asdict(result)
            state['answer_format'] = 'plain_text'
            state['output_checks'] = check_answer(result.final_text, result.tool_calls)
            if state['output_checks']:
                state['result']['final_text'] = 'Не могу подтвердить ответ модели. Проверьте результаты инструментов.'
                state['result']['stop_reason'] = 'output_rejected'
            state['status'] = 'waiting_approval' if state['actions'] else 'completed'
            if state['output_checks'] or result.stop_reason in ('llm_error', 'step_limit', 'max_tokens', 'refusal', 'tool_limit', 'tool_repeat'):
                state['status'] = 'failed'
                for action in state['actions']:
                    action['status'] = 'cancelled'
        except Exception as exc:
            state['status'] = 'failed'
            state['error'] = type(exc).__name__
            for action in state['actions']:
                action['status'] = 'cancelled'
        with store.connect() as db:
            db.execute('UPDATE runs SET state=? WHERE id=?', (json.dumps(state), run_id))
        if (state.get('result') or {}).get('stop_reason') == 'llm_error':
            raise HTTPException(503, {'request_id': run_id, 'message': 'Модель недоступна'})
        return state

    @app.get('/runs/{run_id}')
    def get(run_id: str, client_id: str = Depends(client)):
        return store.get(run_id, client_id)

    @app.get('/review/{run_id}')
    def review(run_id: str, client_id: str = Depends(human)):
        return store.get(run_id, client_id)

    @app.post('/runs/{run_id}/actions/{action_id}/decision')
    def decide(run_id: str, action_id: str, body: Decision, client_id: str = Depends(human)):
        # Decision, state transition and side effect share one SQLite transaction.
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT state FROM runs WHERE id=?', (run_id,)).fetchone()
            if not row:
                raise HTTPException(404, 'Run not found')
            state = json.loads(row['state'])
            if state.get('client_id') != client_id:
                raise HTTPException(404, 'Run not found')
            action = next((a for a in state['actions'] if a['id'] == action_id), None)
            if not action:
                raise HTTPException(404, 'Action not found')
            wanted = 'approved' if body.approve else 'rejected'
            if action['status'] != 'pending':
                if action['status'] == wanted:
                    return state
                raise HTTPException(409, 'Decision is final')
            if time.time() >= action['expires_at']:
                action['status'] = 'expired'
            else:
                action['status'] = wanted
                if body.approve:
                    payload = {**action['args'], 'status': 'queued_for_manual_send'}
                    db.execute('INSERT INTO outbox VALUES (?,?,?)',
                               (action_id, run_id, json.dumps(payload)))
            action['decided_at'] = time.time()
            state['status'] = ('waiting_approval' if any(a['status'] == 'pending' for a in state['actions'])
                               else 'completed')
            db.execute('UPDATE runs SET state=? WHERE id=?', (json.dumps(state), run_id))
        if action['status'] == 'expired':
            raise HTTPException(409, 'Approval expired')
        return state

    @app.get('/outbox')
    def outbox(client_id: str = Depends(human)):
        with store.connect() as db:
            rows = db.execute('SELECT o.*, r.state FROM outbox o JOIN runs r ON r.id=o.run_id ORDER BY o.rowid').fetchall()
        return [{'action_id': r['action_id'], 'run_id': r['run_id'],
                 'payload': json.loads(r['payload'])} for r in rows
                if json.loads(r['state']).get('client_id') == client_id]

    return app
