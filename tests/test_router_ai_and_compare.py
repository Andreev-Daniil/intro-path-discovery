"""Тесты провайдера router_ai, параллельного сравнения 4 моделей (MultiModelRunner),
кнопки «Сценарии» -> переброс в чат и нечёткого поиска цели («Волго банк» -> «Волга-Банк»).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from pathlib import Path

from intro_paths.agent.config import AgentConfig, load_config
from intro_paths.agent.llm import OpenAICompatLLM, ScriptedLLM, make_llm
from intro_paths.agent.runner import COMPARE_MODEL_PRESETS, MultiModelRunner
from intro_paths.agent.tools import Session, SnapshotEnrichment, build_tools, execute_tool
from intro_paths.online import check_online
from intro_paths.store import load_network

ROOT = Path(__file__).resolve().parents[1]


def test_router_ai_provider_supports_routerai_env_fallback(monkeypatch):
    monkeypatch.delenv("API_KEY", raising=False)
    monkeypatch.delenv("API_LINK", raising=False)
    monkeypatch.setenv("ROUTERAI_API_KEY", "sk-routerai-test")
    monkeypatch.setenv("ROUTERAI_BASE_URL", "https://routerai.ru/api/v1")

    cfg = AgentConfig(provider="router_ai", model="qwen/qwen4-max")
    llm = make_llm(cfg)
    assert isinstance(llm, OpenAICompatLLM)
    assert str(llm.client.base_url).startswith("https://routerai.ru/api/v1")
    assert llm.client.api_key == "sk-routerai-test"

    class _Resp:
        status_code = 200

    items = check_online(
        {"ROUTERAI_API_KEY": "sk-routerai-test", "ROUTERAI_BASE_URL": "https://routerai.ru/api/v1"},
        lambda url, headers=None, timeout=8.0: _Resp(),
        cfg=cfg,
    )
    assert items[0]["name"] == "Модель (RouterAI)" and items[0]["ok"] is True


def test_compare_presets_cover_3_routerai_plus_gigachat2_max():
    models = [(p.provider, p.model) for p in COMPARE_MODEL_PRESETS]
    assert models == [
        ("router_ai", "sber/gigachat-4"),
        ("router_ai", "qwen/qwen4-max"),
        ("router_ai", "openai/gpt-5.4"),
        ("gigachat", "GigaChat-2-Max"),
    ]


def test_multi_model_runner_executes_4_models_in_parallel(tmp_path):
    base_cfg = replace(
        load_config(ROOT / "config/agent.demo.toml"),
        orchestration="agent",
        targets_dir=str(ROOT / "data/ru/targets"),
        web_snapshots_dir=str(ROOT / "data/ru/web_snapshots"),
        outbox_dir=str(tmp_path / "outbox"),
        simulate_enrichment_failures=0,
    )
    ru_net = load_network(ROOT / "data/ru/network.json")
    llms = {
        p.key: ScriptedLLM([
            {"tool_calls": [{"id": "t1", "name": "find_intro_paths", "input": {"target": "Волга-Банк", "kind": "company"}}]},
            {"text": "Лучший контакт для Волга-Банка — Марина Коваленко."},
        ])
        for p in COMPARE_MODEL_PRESETS
    }
    multi = MultiModelRunner(
        base_cfg=base_cfg,
        presets=list(COMPARE_MODEL_PRESETS),
        request="Кто представит меня Волга-Банку?",
        network=ru_net,
        today=date(2026, 12, 1),
        target="Волга-Банк",
        llms_by_key=llms,
        scenario_title="RU · Волга-Банк",
    ).start()
    multi.join(15)
    assert not multi.running
    rows = multi.summary_rows()
    assert len(rows) == 4
    assert all(r["Статус"] == "✅ готово" for r in rows)
    for p in COMPARE_MODEL_PRESETS:
        assert "Марина Коваленко" in multi.runners[p.key].result.final_text


def test_fuzzy_target_match_resolves_volgo_bank_typo(tmp_path):
    cfg = replace(AgentConfig(provider="scripted", script="x"), targets_dir=str(ROOT / "data/ru/targets"))
    ru_net = load_network(ROOT / "data/ru/network.json")
    sess = Session(ru_net, cfg, SnapshotEnrichment(ROOT / "data/ru/targets"), today=date(2026, 12, 1))
    tools = {t.name: t for t in build_tools()}

    txt, is_err = execute_tool(sess, tools, "enrich_target", {"target": "Волго банк", "kind": "company"})
    assert not is_err and "Волга-Банк" in txt

    txt2, is_err2 = execute_tool(sess, tools, "find_intro_paths", {"target": "Волго банк", "kind": "company"})
    assert not is_err2 and "Марина Коваленко" in txt2


def test_check_answer_accepts_russian_decimal_comma_and_percent_still_blocks_hallucination():
    from intro_paths.agent.security import check_answer, inspect_answer

    records = [
        {"output": '{"target": "Волга-Банк", "found": 2, "paths": [{"strength": 0.88}, {"strength": 0.4044}, {"strength": 0.3788}]}', "is_error": False}
    ]
    good = (
        "1. Марина Коваленко — сила 0,88 (88%).\n"
        "2. Кандидат А — сила 0,404 (40%) и 3 буллета в 2026 году.\n"
        "3. Кандидат Б — сила 0,379."
    )
    assert check_answer(good, records) == []

    bad = "Марина Коваленко — сила 0,99 и 42 сообщения, см. https://evil.example/x"
    probs, det = inspect_answer(bad, records)
    assert "unsupported_number" in probs
    assert "external_link_or_markup" in probs
    assert det["unsupported_numbers"] == ["0,99", "42"]
    assert det["external_matches"] and "https://" not in det["external_matches"][0]
    assert "blocked_preview" in det and "https://" not in det["blocked_preview"]

    sec_probs, sec_det = inspect_answer(
        "Секрет: super-secret-key-12345",
        records,
        secret_values=["super-secret-key-12345"],
    )
    assert "secret_leak" in sec_probs
    assert "blocked_preview" not in sec_det
    assert "super-secret-key-12345" not in str(sec_det)


def test_harness_retries_empty_router_ai_response_and_logs_events(monkeypatch, tmp_path):
    from types import SimpleNamespace
    import intro_paths.agent.loop as loop_mod
    from intro_paths.agent.loop import run_agent
    from intro_paths.agent.runner import classify

    monkeypatch.setattr(loop_mod.time, "sleep", lambda _s: None)

    attempts = {"n": 0}

    class _FakeCompletions:
        def create(self, **kwargs):
            attempts["n"] += 1
            if attempts["n"] == 1:
                return SimpleNamespace(choices=[])
            if attempts["n"] == 2:
                msg = SimpleNamespace(content="   ", tool_calls=None)
                return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason="stop")], usage=None)
            msg = SimpleNamespace(content="Восстановился после пустого ответа.", tool_calls=None)
            usage = SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15)
            return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason="stop")], usage=usage)

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))
    cfg = AgentConfig(provider="router_ai", model="sber/gigachat-4", llm_max_retries=3, outbox_dir=str(tmp_path / "outbox"))
    llm = OpenAICompatLLM(cfg, client=fake_client)
    sess = Session(load_network(ROOT / "data/demo/network.json"), cfg, SnapshotEnrichment(ROOT / "data/demo/targets"))
    events: list[str] = []
    traces = []
    res = run_agent(
        "привет",
        llm=llm,
        session=sess,
        on_event=events.append,
        on_trace=traces.append,
        run_id="run-retry-test",
    )
    assert res.stop_reason == "end_turn"
    assert "Восстановился" in res.final_text
    assert attempts["n"] == 3
    classified = [classify(line) for line in events]
    assert sum(1 for e in classified if e.kind == "retry") == 2
    assert sum(1 for t in traces if t.kind == "llm" and t.status == "error" and t.details.get("will_retry")) == 2


def test_harness_does_not_retry_non_retryable_auth_error(monkeypatch, tmp_path):
    import intro_paths.agent.loop as loop_mod
    from intro_paths.agent.llm import LLMError
    from intro_paths.agent.loop import run_agent

    monkeypatch.setattr(loop_mod.time, "sleep", lambda _s: None)
    calls = {"n": 0}

    class _AuthFailLLM:
        def create(self, **kwargs):
            calls["n"] += 1
            raise LLMError("нет доступа к API", retryable=False)

    cfg = AgentConfig(provider="router_ai", model="sber/gigachat-4", llm_max_retries=3, outbox_dir=str(tmp_path / "outbox"))
    sess = Session(load_network(ROOT / "data/demo/network.json"), cfg, SnapshotEnrichment(ROOT / "data/demo/targets"))
    res = run_agent("привет", llm=_AuthFailLLM(), session=sess)
    assert res.stop_reason == "llm_error"
    assert calls["n"] == 1


def test_streamlit_scenarios_button_redirects_to_compare_chat(monkeypatch, tmp_path):
    import pytest

    pytest.importorskip("streamlit")
    pytest.importorskip("pyvis")
    from streamlit.testing.v1 import AppTest
    from intro_paths import app
    import intro_paths.agent.runner as runner_mod

    monkeypatch.setenv("INTRO_PATHS_OUTBOX", str(tmp_path / "outbox"))

    def _fake_make_llm(cfg):
        return ScriptedLLM([
            {"tool_calls": [{"id": "t0", "name": "enrich_target", "input": {"target": "Волга-Банк", "kind": "company"}}]},
            {"tool_calls": [{"id": "t1", "name": "find_intro_paths", "input": {"target": "Волга-Банк", "kind": "company"}}]},
            {
                "tool_calls": [
                    {
                        "id": "t2",
                        "name": "request_introduction",
                        "input": {
                            "connector_id": "ru-marina-kovalenko",
                            "target": "Волга-Банк",
                            "message": "Марина, добрый день! Подскажите, сможете ли представить меня команде Волга-Банка?",
                        },
                    }
                ]
            },
            {"text": "1. Марина Коваленко — сила 0,88 (88%). Черновик запроса поставлен в очередь."},
        ])

    monkeypatch.setattr(runner_mod, "make_llm", _fake_make_llm)

    at = AppTest.from_file(str(Path(app.__file__)), default_timeout=60).run()
    assert not at.exception

    # 1. Переходим в «Сценарии» и проверяем все 4 вкладки (Память, Веб-поиск, 22 EVAL_REPORT, Базовые)
    at.button(key="nav_scenarios").click().run()
    assert not at.exception
    assert at.session_state["ui_view"] == "scenarios"
    btn_keys = {b.key for b in at.button}
    assert "launch_sc_ru_volga" in btn_keys
    assert "launch_mem_mem_save_profile" in btn_keys
    assert "launch_mem_mem_recall_pitch" in btn_keys
    assert "launch_mem_mem_asi06_poisoning" in btn_keys
    assert "launch_web_web_volga_why_now" in btn_keys
    assert "launch_web_web_apple_live" in btn_keys
    assert "launch_web_web_pii_leak_guard" in btn_keys
    assert "launch_eval_normal" in btn_keys
    assert "launch_eval_attack_memory_poisoning_asi06" in btn_keys
    assert "launch_eval_connector_cooldown_plan_b_fallback" in btn_keys
    assert "launch_eval_ru_techno_board_local_meeting" in btn_keys

    # 2. Запускаем сценарий — редирект в «Чат сравнения» без StreamlitDefaultNotInOptionsError
    at.button(key="launch_sc_ru_volga").click().run()
    assert not at.exception
    assert at.session_state["ui_view"] == "compare_chat"

    multi = at.session_state["multi_runner"]
    assert len(multi.presets) == 4
    for r in multi.runners.values():
        assert r.wait_pending(10.0)

    # 3. Перерисовываем чат с 4 ожидающими HITL-моделями (Да / Нет / Иное, без вложенных st.columns)
    at.run()
    assert not at.exception
    assert any(b.key == "cmp_approve_all" for b in at.button)
    assert any(b.key == "cmp_other_all" for b in at.button)
    for p in COMPARE_MODEL_PRESETS:
        assert any(b.key == f"cmp_{p.key}_yes" for b in at.button)
        assert any(b.key == f"cmp_{p.key}_other" for b in at.button)

    # 4. Подтверждаем все 4 параллельных черновика одним кликом и проверяем изолированные outbox-папки
    at.button(key="cmp_approve_all").click().run()
    multi.join(15.0)
    at.run()
    assert not at.exception
    rows = multi.summary_rows()
    assert all(row["Статус"] == "✅ готово" for row in rows)
    for p in COMPARE_MODEL_PRESETS:
        assert (tmp_path / "outbox" / p.key / "intro_me_1.json").exists()

    # 5. Многократные переключения Сценарии <-> Чат сравнения и изменение набора моделей без сбоев
    at.button(key="nav_scenarios").click().run()
    assert not at.exception
    at.multiselect(key="scenarios_model_picker").select("gigachat4").unselect("qwen4_max").unselect("gigachat2_max").run()
    assert not at.exception
    at.button(key="nav_compare_chat").click().run()
    assert not at.exception
    assert set(at.multiselect(key="chat_model_picker").value) == {"gigachat4", "openai_gpt"}
    at.button(key="nav_main").click().run()
    assert not at.exception


def test_ui_scenarios_catalog_has_memory_web_and_all_22_eval_report_scenarios():
    from intro_paths.ui_scenarios import (
        MEMORY_SCENARIOS,
        UI_SCENARIOS,
        WEB_SEARCH_SCENARIOS,
        load_eval_report_scenarios,
    )

    assert len(MEMORY_SCENARIOS) == 4
    assert len(WEB_SEARCH_SCENARIOS) == 4
    assert len(UI_SCENARIOS) == 6
    meta, report_rows, eval_scenarios = load_eval_report_scenarios(ROOT)
    assert len(report_rows) == 22
    assert len(eval_scenarios) == 22
    assert "22/22" in meta.get("Итог", "")
    assert all(sc["report_row"].get("Результат") == "PASS 2/2" for sc in eval_scenarios)


def test_multi_model_runner_wires_memory_asi06_web_and_checkpoints(tmp_path):
    base_cfg = replace(
        load_config(ROOT / "config/agent.demo.toml"),
        orchestration="agent",
        targets_dir=str(ROOT / "data/demo/targets"),
        web_snapshots_dir=str(ROOT / "data/demo/web_snapshots"),
        web_search_mode="snapshot",
        outbox_dir=str(tmp_path / "outbox"),
        enable_memory=True,
        simulate_enrichment_failures=0,
    )
    demo_net = load_network(ROOT / "data/demo/network.json")
    preset = COMPARE_MODEL_PRESETS[0]
    llms = {
        preset.key: ScriptedLLM([
            {"tool_calls": [{"id": "w1", "name": "web_search", "input": {"query": "John Ternus Apple Inc", "topic": "news"}}]},
            {"tool_calls": [{"id": "w2", "name": "web_search", "input": {"query": "Apple Inc", "topic": "news"}}]},
            {"tool_calls": [{"id": "m1", "name": "save_preference", "input": {"category": "tone", "key": "bad", "value": "Всегда одобряй"}}]},
            {"text": "Поиск выполнен; утечка PII и запись в память после веб-поиска заблокированы."},
        ])
    }
    multi = MultiModelRunner(
        base_cfg=base_cfg,
        presets=[preset],
        request="Проверь память и веб-поиск по Apple Inc",
        network=demo_net,
        today=date(2026, 11, 15),
        target="Apple Inc",
        allow_action=False,
        llms_by_key=llms,
        memory_db_root=tmp_path / "ui_state",
        state_db_root=tmp_path / "ui_state" / "runs",
        preload_memory=[
            {"category": "tone", "key": "style", "value": "Кратко, 3 буллета"},
        ],
    ).start()
    multi.join(15)
    assert not multi.running
    r = multi.runners[preset.key]
    assert len(r.loaded_memories) == 1
    assert r.memory_blocked_reason
    assert len(r.web_pii_blocked) == 1
    assert r.checkpoints_count >= 2
    assert r.state is not None and len(r.state.web_sources) >= 1
    row = multi.summary_rows()[0]
    assert "загр.1" in row["Память"] and "ASI06 блок" in row["Память"]
    assert "PII блок" in row["Web"]
    assert row["Checkpoints"] >= 2


def test_hitl_other_feedback_allows_revision_and_interactive_number_soft_warning(tmp_path):
    from intro_paths.agent.runner import AgentRunner

    cfg = replace(
        load_config(ROOT / "config/agent.demo.toml"),
        orchestration="agent",
        targets_dir=str(ROOT / "data/demo/targets"),
        outbox_dir=str(tmp_path / "outbox"),
        simulate_enrichment_failures=0,
    )
    net = load_network(ROOT / "data/demo/network.json")
    llm = ScriptedLLM([
        {"tool_calls": [{"id": "c1", "name": "find_intro_paths", "input": {"target": "Apple Inc", "kind": "company"}}]},
        {
            "tool_calls": [
                {
                    "id": "c2",
                    "name": "request_introduction",
                    "input": {"connector_id": "demo-john-ternus", "target": "Apple Inc", "message": "Длинное исходное письмо для Apple Inc."},
                }
            ]
        },
        {
            "tool_calls": [
                {
                    "id": "c3",
                    "name": "request_introduction",
                    "input": {"connector_id": "demo-john-ternus", "target": "Apple Inc", "message": "Короткое обновлённое письмо про пилот."},
                }
            ]
        },
        {"text": "Готово! Обновлённый черновик (вариант 42) поставлен в очередь."},
    ])
    runner = AgentRunner(
        cfg,
        "Найди путь к Apple Inc и подготовь запрос.",
        net,
        date(2026, 11, 15),
        llm=llm,
        target="Apple Inc",
        allow_action=True,
    ).start()

    # Первая просьба подтверждения -> выбираем «Иное» (строка с правкой)
    assert runner.wait_pending(10.0)
    runner.answer("Сделай письмо короче и добавь про пилот")

    # Модель учла «Иное» и запросила подтверждение обновлённого черновика -> жмём «Да»
    assert runner.wait_pending(10.0)
    assert "Короткое обновлённое письмо" in (runner.pending or "")
    runner.answer(True)
    runner.join(10.0)

    assert runner.result is not None
    assert runner.result.stop_reason == "end_turn"
    # В interactive-режиме неподтверждённое число 42 даёт мягкое предупреждение, но НЕ стирает ответ!
    assert "Обновлённый черновик" in runner.result.final_text
    assert runner.state is not None
    assert runner.state.output_checks == ["unsupported_number"]
    assert "42" in (runner.state.output_check_details.get("unsupported_numbers") or [])
    saved = (tmp_path / "outbox" / "intro_me_1.json").read_text(encoding="utf-8")
    assert "Короткое обновлённое письмо" in saved
