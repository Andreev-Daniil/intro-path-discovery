"""Наблюдаемость (Production Observability) ИИ-агента Intro-Path Discovery:

- Структурированный JSONL-лог спанов и запусков (`data/logs/agent_traces.jsonl`) с редакцией секретов;
- Экспорт трасс в формате OpenTelemetry OTLP/HTTP JSON (GenAI Semantic Conventions: `gen_ai.*`)
  — совместим с Langfuse, Arize Phoenix, Jaeger, Grafana Tempo (`OTEL_EXPORTER_OTLP_ENDPOINT`);
- Вычисление p50/p95 латентности, агрегированных метрик и детекция аномалий (алерты);
- Генерация метрик в формате Prometheus (`GET /metrics`, text/plain 0.0.4).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import requests

_LOG_LOCK = threading.Lock()


def _hex_id(seed: str, length: int) -> str:
    return hashlib.sha256(seed.encode("utf-8", errors="ignore")).hexdigest()[:length]


def sanitize_details(obj: Any, secret_values: Iterable[str] | None = None) -> Any:
    """Рекурсивно заменяет секреты на [REDACTED] перед записью в логи или экспортом трасс."""
    secrets = [s for s in (secret_values or []) if s and len(s) >= 8]
    if not secrets:
        return obj
    if isinstance(obj, str):
        out = obj
        for s in secrets:
            if s in out:
                out = out.replace(s, "[REDACTED]")
        return out
    if isinstance(obj, dict):
        return {k: sanitize_details(v, secrets) for k, v in obj.items()}
    if isinstance(obj, list):
        return [sanitize_details(v, secrets) for v in obj]
    return obj


def default_trace_log_path() -> Path:
    env_path = (os.environ.get("INTRO_PATHS_TRACE_LOG") or "").strip()
    if env_path:
        return Path(env_path)
    return Path(__file__).resolve().parents[3] / "data" / "logs" / "agent_traces.jsonl"


def append_jsonl_event(record: dict[str, Any], *, path: Path | None = None) -> None:
    """Потокобезопасная дозапись структурированного JSON-события в JSONL-журнал."""
    target = path or default_trace_log_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "ts": datetime.now(timezone.utc).isoformat(),
            **record,
        }
        line = json.dumps(payload, ensure_ascii=False, default=str) + "\n"
        with _LOG_LOCK:
            with target.open("a", encoding="utf-8") as fh:
                fh.write(line)
    except OSError:
        # Ошибка записи в лог никогда не должна ломать выполнение агента.
        pass


def tail_jsonl_log(path: Path | None = None, *, limit: int = 40) -> list[dict[str, Any]]:
    """Читает последние `limit` записей из JSONL-лога (для инспектора в Streamlit UI)."""
    target = path or default_trace_log_path()
    if not target.exists():
        return []
    try:
        lines = target.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for raw in lines[-max(1, limit):]:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                out.append(parsed)
        except ValueError:
            continue
    return out


def _otlp_attr(key: str, value: Any) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    if isinstance(value, float):
        return {"key": key, "value": {"doubleValue": value}}
    return {"key": key, "value": {"stringValue": str(value)}}


def to_otlp_payload(
    run_id: str,
    spans: list[dict[str, Any]],
    *,
    service_name: str = "intro-paths-agent",
    model: str = "",
    provider: str = "",
) -> dict[str, Any]:
    """Преобразует список `TraceSpan` запуска в OTLP/HTTP JSON (OpenTelemetry GenAI Semantic Conventions)."""
    trace_id = _hex_id(f"trace:{run_id}", 32)
    root_span_id = _hex_id(f"root:{run_id}", 16)

    otlp_spans: list[dict[str, Any]] = []
    min_start_ns: int | None = None
    max_end_ns: int | None = None

    for idx, sp in enumerate(spans):
        span_id = _hex_id(f"span:{sp.get('id') or idx}:{run_id}", 16)
        created_s = float(sp.get("created_at") or time.time())
        dur_ms = max(0.0, float(sp.get("duration_ms") or 0.0))
        end_ns = int(created_s * 1_000_000_000)
        start_ns = max(0, end_ns - int(dur_ms * 1_000_000))
        min_start_ns = start_ns if min_start_ns is None else min(min_start_ns, start_ns)
        max_end_ns = end_ns if max_end_ns is None else max(max_end_ns, end_ns)

        kind = str(sp.get("kind", "span"))
        name = str(sp.get("name", kind))
        status = str(sp.get("status", "ok"))
        details = sp.get("details") if isinstance(sp.get("details"), dict) else {}

        attrs: list[dict[str, Any]] = [
            _otlp_attr("intro_paths.run_id", run_id),
            _otlp_attr("intro_paths.span.kind", kind),
            _otlp_attr("intro_paths.step", int(sp.get("step") or 0)),
            _otlp_attr("intro_paths.status", status),
            _otlp_attr("intro_paths.cost_rub", float(sp.get("cost_rub") or 0.0)),
        ]
        if kind == "llm":
            attrs.append(_otlp_attr("gen_ai.system", provider or "router_ai"))
            attrs.append(_otlp_attr("gen_ai.request.model", model or name))
            attrs.append(_otlp_attr("gen_ai.usage.total_tokens", int(sp.get("tokens") or 0)))
        elif kind in ("tool", "mcp"):
            attrs.append(_otlp_attr("gen_ai.tool.name", name))
        elif kind == "guardrail":
            attrs.append(_otlp_attr("intro_paths.guardrail.name", name))

        for dk, dv in list(details.items())[:12]:
            if dk == "blocked_preview":
                continue
            attrs.append(_otlp_attr(f"intro_paths.detail.{dk}", dv if isinstance(dv, (bool, int, float, str)) else json.dumps(dv, ensure_ascii=False)))

        otel_status_code = 1 if status == "ok" else 2  # 1=STATUS_CODE_OK, 2=STATUS_CODE_ERROR
        otlp_spans.append(
            {
                "traceId": trace_id,
                "spanId": span_id,
                "parentSpanId": root_span_id,
                "name": f"{kind}.{name}",
                "kind": 3 if kind in ("llm", "mcp") else 1,  # 3=CLIENT, 1=INTERNAL
                "startTimeUnixNano": str(start_ns),
                "endTimeUnixNano": str(end_ns),
                "attributes": attrs,
                "status": {"code": otel_status_code, "message": "" if status == "ok" else status},
            }
        )

    now_ns = int(time.time() * 1_000_000_000)
    root_span = {
        "traceId": trace_id,
        "spanId": root_span_id,
        "name": "intro_paths.agent.run",
        "kind": 2,  # SERVER
        "startTimeUnixNano": str(min_start_ns if min_start_ns is not None else now_ns),
        "endTimeUnixNano": str(max_end_ns if max_end_ns is not None else now_ns),
        "attributes": [
            _otlp_attr("intro_paths.run_id", run_id),
            _otlp_attr("gen_ai.system", provider or "router_ai"),
            _otlp_attr("gen_ai.request.model", model or "unknown"),
            _otlp_attr("intro_paths.spans.count", len(spans)),
        ],
        "status": {"code": 1},
    }

    return {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [
                        _otlp_attr("service.name", service_name),
                        _otlp_attr("service.version", "2026.1"),
                        _otlp_attr("telemetry.sdk.name", "intro-paths-observability"),
                    ]
                },
                "scopeSpans": [
                    {
                        "scope": {"name": "intro_paths.agent.harness", "version": "1.0.0"},
                        "spans": [root_span, *otlp_spans],
                    }
                ],
            }
        ]
    }


def otlp_endpoint_configured() -> str:
    return (os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or "").strip()


def export_otlp_async(
    payload: dict[str, Any],
    *,
    endpoint: str | None = None,
    timeout_s: float = 3.0,
) -> bool:
    """Асинхронно отправляет OTLP/HTTP JSON в коллектор (Langfuse / Phoenix / Jaeger), если задан endpoint."""
    ep = (endpoint if endpoint is not None else otlp_endpoint_configured()).strip()
    if not ep:
        return False
    url = ep if ep.rstrip("/").endswith("/v1/traces") else f"{ep.rstrip('/')}/v1/traces"
    headers = {"Content-Type": "application/json"}
    raw_hdrs = (os.environ.get("OTEL_EXPORTER_OTLP_HEADERS") or "").strip()
    if raw_hdrs:
        for pair in raw_hdrs.split(","):
            if "=" in pair:
                k, v = pair.split("=", 1)
                if k.strip():
                    headers[k.strip()] = v.strip()

    def _send() -> None:
        try:
            requests.post(url, json=payload, headers=headers, timeout=timeout_s)
        except requests.RequestException:
            pass

    threading.Thread(target=_send, daemon=True, name="otlp-exporter").start()
    return True


def compute_percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    rank = (pct / 100.0) * (len(ordered) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return round(ordered[lo], 2)
    frac = rank - lo
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * frac, 2)


def evaluate_alerts(summary: dict[str, Any]) -> list[dict[str, str]]:
    """Детектор аномалий по агрегированным метрикам запусков."""
    alerts: list[dict[str, str]] = []
    total = int(summary.get("total_runs") or 0)
    if total == 0:
        return alerts

    retries = int(summary.get("total_retries") or 0)
    if retries > 0 and (retries / total) >= 0.25:
        alerts.append(
            {
                "severity": "warning",
                "code": "high_retry_rate",
                "message": f"Повышенная частота повторов LLM: {retries} retry на {total} запусков — проверьте стабильность RouterAI/провайдера.",
            }
        )

    rej = int((summary.get("guardrails") or {}).get("output_rejected", 0))
    if rej > 0 and (rej / total) >= 0.25:
        alerts.append(
            {
                "severity": "warning",
                "code": "high_output_rejection_rate",
                "message": f"Высокая доля блокировок Output Sanitizer: {rej}/{total} запусков ({round(100 * rej / total)}%). Проверьте промпт или модели на галлюцинации.",
            }
        )

    p95_ms = float(summary.get("p95_ms") or 0.0)
    if p95_ms >= 30_000.0:
        alerts.append(
            {
                "severity": "warning",
                "code": "high_p95_latency",
                "message": f"Высокая хвостовая латентность p95 = {p95_ms / 1000.0:.1f} с (порог 30.0 с).",
            }
        )

    llm_errs = int(summary.get("llm_error_runs") or 0)
    if llm_errs > 0:
        alerts.append(
            {
                "severity": "critical",
                "code": "llm_errors_detected",
                "message": f"Зафиксированы неустранимые ошибки модели (`llm_error`): {llm_errs} из {total} запусков.",
            }
        )

    budget_hits = int((summary.get("guardrails") or {}).get("budget_or_token_limit", 0))
    if budget_hits > 0:
        alerts.append(
            {
                "severity": "info",
                "code": "budget_limit_hit",
                "message": f"Сработали жёсткие лимиты бюджета/токенов Harness: {budget_hits} раз(а).",
            }
        )

    return alerts


def _prom_label(val: str) -> str:
    return str(val).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def render_prometheus_metrics(summary: dict[str, Any]) -> str:
    """Рендерит агрегированные метрики агента в формате Prometheus (text/plain; version=0.0.4)."""
    lines: list[str] = [
        "# HELP intro_paths_runs_total Total number of agent runs recorded.",
        "# TYPE intro_paths_runs_total counter",
        f"intro_paths_runs_total {int(summary.get('total_runs') or 0)}",
        "# HELP intro_paths_runs_by_status_total Agent runs broken down by final status.",
        "# TYPE intro_paths_runs_by_status_total counter",
        f'intro_paths_runs_by_status_total{{status="completed"}} {int(summary.get("completed_runs") or 0)}',
        f'intro_paths_runs_by_status_total{{status="waiting_approval"}} {int(summary.get("waiting_approval_runs") or 0)}',
        f'intro_paths_runs_by_status_total{{status="failed"}} {int(summary.get("failed_runs") or 0)}',
        "# HELP intro_paths_llm_retries_total Total number of Harness-level LLM retries.",
        "# TYPE intro_paths_llm_retries_total counter",
        f"intro_paths_llm_retries_total {int(summary.get('total_retries') or 0)}",
        "# HELP intro_paths_tokens_total Total LLM tokens consumed.",
        "# TYPE intro_paths_tokens_total counter",
        f"intro_paths_tokens_total {int(summary.get('total_tokens') or 0)}",
        "# HELP intro_paths_cost_rub_total Estimated cumulative LLM cost in RUB.",
        "# TYPE intro_paths_cost_rub_total counter",
        f"intro_paths_cost_rub_total {float(summary.get('total_cost_rub') or 0.0):.6f}",
        "# HELP intro_paths_run_duration_ms_p50 Median run duration in milliseconds.",
        "# TYPE intro_paths_run_duration_ms_p50 gauge",
        f"intro_paths_run_duration_ms_p50 {float(summary.get('p50_ms') or 0.0):.2f}",
        "# HELP intro_paths_run_duration_ms_p95 95th percentile run duration in milliseconds.",
        "# TYPE intro_paths_run_duration_ms_p95 gauge",
        f"intro_paths_run_duration_ms_p95 {float(summary.get('p95_ms') or 0.0):.2f}",
        "# HELP intro_paths_guardrail_triggers_total Guardrail blocks/triggers by type.",
        "# TYPE intro_paths_guardrail_triggers_total counter",
    ]
    for gname, gcount in sorted((summary.get("guardrails") or {}).items()):
        lines.append(f'intro_paths_guardrail_triggers_total{{guardrail="{_prom_label(gname)}"}} {int(gcount)}')

    lines.extend([
        "# HELP intro_paths_model_runs_total Runs per model.",
        "# TYPE intro_paths_model_runs_total counter",
    ])
    for m in summary.get("by_model") or []:
        lbl = f'model="{_prom_label(m["model"])}",provider="{_prom_label(m["provider"])}"'
        lines.append(f"intro_paths_model_runs_total{{{lbl}}} {int(m['runs'])}")

    lines.append("")
    return "\n".join(lines)
