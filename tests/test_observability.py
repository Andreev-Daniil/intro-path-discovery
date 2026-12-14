"""Тесты слоя наблюдаемости (Observability):
- SQLite `run_metrics` + агрегированные p50/p95, разбивка по моделям и Guardrails;
- Структурированный JSONL-журнал с редакцией секретов;
- Экспорт OpenTelemetry OTLP/HTTP JSON (GenAI Semantic Conventions);
- Детектор аномалий (алерты) и Prometheus `/metrics`;
- FastAPI эндпоинты (`/runs/{id}/traces?format=otlp`, `/observability/summary`, `/metrics`);
- Streamlit UI вкладка «📈 Наблюдаемость» + Trace Waterfall.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from pathlib import Path

from fastapi.testclient import TestClient

from intro_paths.agent.checkpoints import CheckpointStore
from intro_paths.agent.config import load_config
from intro_paths.agent.llm import ScriptedLLM
from intro_paths.agent.observability import (
    compute_percentile,
    evaluate_alerts,
    render_prometheus_metrics,
    sanitize_details,
    tail_jsonl_log,
    to_otlp_payload,
)
from intro_paths.agent.runner import COMPARE_MODEL_PRESETS, MultiModelRunner
from intro_paths.service import create_app
from intro_paths.store import load_network

ROOT = Path(__file__).resolve().parents[1]


def test_otlp_payload_and_secret_redaction_in_jsonl(tmp_path):
    log_path = tmp_path / "agent_traces.jsonl"
    store = CheckpointStore(tmp_path / "tel.sqlite3", trace_log_path=log_path)
    from intro_paths.agent.state import TraceSpan

    secret = "sk-very-secret-key-987654321"
    clean_det = sanitize_details({"error": f"bad key {secret}", "nested": [secret]}, [secret])
    assert secret not in str(clean_det) and "[REDACTED]" in str(clean_det)

    store.add_trace(
        TraceSpan(
            run_id="run-otlp-1",
            client_id="alice",
            step=1,
            kind="llm",
            name="sber/gigachat-4",
            status="ok",
            duration_ms=420.5,
            tokens=1200,
            cost_rub=0.25,
            details=clean_det,
        )
    )
    store.add_trace(
        TraceSpan(
            run_id="run-otlp-1",
            client_id="alice",
            step=1,
            kind="mcp",
            name="find_intro_paths",
            status="ok",
            duration_ms=15.0,
            details={"found": 3},
        )
    )

    spans = store.list_traces("run-otlp-1", "alice")
    otlp = to_otlp_payload("run-otlp-1", spans, model="sber/gigachat-4", provider="router_ai")
    res_spans = otlp["resourceSpans"][0]["scopeSpans"][0]["spans"]
    assert len(res_spans) == 3  # root + 2 child spans
    assert res_spans[0]["name"] == "intro_paths.agent.run"
    llm_attrs = {a["key"]: a["value"] for a in res_spans[1]["attributes"]}
    assert llm_attrs["gen_ai.request.model"]["stringValue"] == "sber/gigachat-4"
    assert llm_attrs["gen_ai.usage.total_tokens"]["intValue"] == "1200"

    tail = tail_jsonl_log(log_path, limit=10)
    assert len(tail) == 2
    assert secret not in log_path.read_text(encoding="utf-8")


def test_observability_summary_percentiles_alerts_and_prometheus(tmp_path):
    store = CheckpointStore(tmp_path / "obs.sqlite3")
    for i, (dur, status, stop, retries, checks) in enumerate(
        [
            (1000.0, "completed", "end_turn", 0, []),
            (2000.0, "completed", "end_turn", 1, []),
            (35000.0, "failed", "output_rejected", 1, ["unsupported_number"]),
            (4000.0, "failed", "llm_error", 2, []),
        ],
        start=1,
    ):
        store.record_run_summary(
            run_id=f"r-{i}",
            client_id="me",
            provider="router_ai",
            model="sber/gigachat-4",
            route="autonomous_agent",
            status=status,
            stop_reason=stop,
            steps=3,
            tool_calls=2,
            tool_errors=0,
            retries=retries,
            tokens=1000 * i,
            cost_rub=0.2 * i,
            duration_ms=dur,
            guardrail_blocks=1 if checks else 0,
            output_checks=checks,
            user_request=f"Запрос {i}",
        )

    summary = store.get_observability_summary(client_id="me")
    assert summary["total_runs"] == 4
    assert summary["completed_runs"] == 2
    assert summary["failed_runs"] == 2
    assert summary["total_retries"] == 4
    assert summary["p50_ms"] == compute_percentile([1000.0, 2000.0, 35000.0, 4000.0], 50)
    assert summary["p95_ms"] >= 30000.0
    alert_codes = {a["code"] for a in summary["alerts"]}
    assert {"high_retry_rate", "high_output_rejection_rate", "high_p95_latency", "llm_errors_detected"} <= alert_codes
    assert evaluate_alerts({"total_runs": 0}) == []

    prom = render_prometheus_metrics(summary)
    assert "intro_paths_runs_total 4" in prom
    assert "intro_paths_llm_retries_total 4" in prom
    assert 'intro_paths_guardrail_triggers_total{guardrail="unsupported_number"} 1' in prom
    assert 'intro_paths_model_runs_total{model="sber/gigachat-4",provider="router_ai"} 4' in prom


def test_fastapi_observability_endpoints_and_otlp_format(tmp_path):
    llm = ScriptedLLM([
        {"tool_calls": [{"id": "c1", "name": "find_intro_paths", "input": {"target": "Apple Inc", "kind": "company"}}]},
        {"text": "Найден путь через John Ternus."},
    ])
    cfg = replace(
        load_config(ROOT / "config/agent.demo.toml"),
        orchestration="agent",
        targets_dir=str(ROOT / "data/demo/targets"),
        outbox_dir=str(tmp_path / "outbox"),
    )
    app = create_app(
        root=ROOT,
        cfg=cfg,
        db_path=tmp_path / "svc.sqlite3",
        clients={
            "alice": {
                "api_token": "alice-tok",
                "approval_token": "alice-hum",
                "network": "data/demo/network.json",
            },
            "bob": {
                "api_token": "bob-tok",
                "approval_token": "bob-hum",
                "network": "data/demo/network.json",
            },
        },
        llm_factory=lambda: llm,
    )
    c = TestClient(app)
    res = c.post(
        "/runs",
        json={"request": "Кто представит Apple Inc?", "target": "Apple Inc", "kind": "company", "allow_action": False},
        headers={"Authorization": "Bearer alice-tok", "Idempotency-Key": "obs-run-1"},
    )
    assert res.status_code == 200
    run_id = res.json()["id"]

    # OTLP export по run_id
    otlp_res = c.get(f"/runs/{run_id}/traces?format=otlp", headers={"Authorization": "Bearer alice-tok"})
    assert otlp_res.status_code == 200
    assert "resourceSpans" in otlp_res.json()

    # Изоляция summary по client_id
    alice_sum = c.get("/observability/summary", headers={"Authorization": "Bearer alice-tok"}).json()
    bob_sum = c.get("/observability/summary", headers={"Authorization": "Bearer bob-tok"}).json()
    assert alice_sum["total_runs"] == 1
    assert bob_sum["total_runs"] == 0

    # Prometheus /metrics
    prom_res = c.get("/metrics")
    assert prom_res.status_code == 200
    assert "text/plain" in prom_res.headers["content-type"]
    assert "intro_paths_runs_total 1" in prom_res.text


def test_streamlit_observability_page_and_trace_waterfall(monkeypatch, tmp_path):
    import pytest

    pytest.importorskip("streamlit")
    pytest.importorskip("pyvis")
    from streamlit.testing.v1 import AppTest
    from intro_paths import app
    import intro_paths.agent.runner as runner_mod

    monkeypatch.setenv("INTRO_PATHS_OUTBOX", str(tmp_path / "outbox"))

    def _fake_make_llm(cfg):
        return ScriptedLLM([
            {"tool_calls": [{"id": "t1", "name": "find_intro_paths", "input": {"target": "Глобекс Корпорация", "kind": "company"}}]},
            {"text": "В вашей сети не найдено путей знакомства к Глобекс Корпорации."},
        ])

    monkeypatch.setattr(runner_mod, "make_llm", _fake_make_llm)

    at = AppTest.from_file(str(Path(app.__file__)), default_timeout=60).run()
    assert not at.exception

    # Открываем «Наблюдаемость» до запусков (пустое состояние без ошибок)
    at.button(key="nav_observability").click().run()
    assert not at.exception
    assert at.session_state["ui_view"] == "observability"

    # Запускаем сценарий (4 модели) -> записывает телеметрию и JSONL
    at.button(key="nav_scenarios").click().run()
    at.button(key="launch_sc_ru_globex").click().run()
    assert not at.exception
    multi: MultiModelRunner = at.session_state["multi_runner"]
    multi.join(15.0)
    at.run()
    assert not at.exception
    for p in COMPARE_MODEL_PRESETS:
        assert len(multi.runners[p.key].traces) >= 2

    # Возвращаемся в «Наблюдаемость» — проверяем метрики и Trace Waterfall без исключений
    at.button(key="nav_observability").click().run()
    assert not at.exception
    assert (tmp_path / "ui_state" / "agent_traces.jsonl").exists()
    assert (tmp_path / "ui_state" / "telemetry.sqlite3").exists()
