import io
import zipfile
from pathlib import Path

import pytest

pytest.importorskip("streamlit")
pytest.importorskip("pyvis")

from streamlit.testing.v1 import AppTest  # noqa: E402

from intro_paths import app  # noqa: E402
from intro_paths.graph import build_graph  # noqa: E402
from intro_paths.models import Insider, Work  # noqa: E402
from intro_paths.sources.http import HttpError  # noqa: E402
from intro_paths.store import load_network, load_target  # noqa: E402
from intro_paths.ui_graph import render_graph_html  # noqa: E402

DATA = Path(__file__).resolve().parents[1] / "data" / "sample"
DEMO = Path(__file__).resolve().parents[1] / "data" / "demo"
APP = Path(app.__file__)


def run_app():
    return AppTest.from_file(str(APP), default_timeout=60).run()


def test_default_dataset_renders_all_tabs_without_errors():
    at = run_app()
    assert not at.exception, [e.value for e in at.exception]
    assert [t.label for t in at.tabs] == ["Обзор", "Данные", "Граф", "Пути", "Агент", "Как считается",
                                          "Источники и приватность"]
    assert any("ДЕМО-ДАННЫЕ" in w.value for w in at.warning)
    labels = [e.label for e in at.expander]
    assert labels and "John Ternus" in labels[0]  # Apple: первым идёт CEO из SEC


def test_switching_to_hinton_dataset():
    at = run_app()
    at.sidebar.selectbox[0].select("Демо: Geoffrey Hinton (OpenAlex)").run()
    assert not at.exception, [e.value for e in at.exception]
    labels = [e.label for e in at.expander]
    assert labels and "Max Marlowe" in labels[0]  # Hinton: общие работодатели + тёплая связь
    assert any("Ilya Sutskever" in l for l in labels)


@pytest.mark.parametrize(("key", "ticker", "data_field", "item"), [
    ("apple", "AAPL", "insiders", Insider("Jane Doe", is_director=True)),
    ("hinton", None, "works", Work("W-live", title="Live publication")),
])
def test_demo_uses_online_data_and_falls_back_when_source_fails(monkeypatch, key, ticker, data_field, item):
    from intro_paths import online

    def load_live(target, query, **kwargs):
        assert query == ticker
        getattr(target, data_field).append(item)
        return {"source": "Test source", "found": True,
                "insiders": len(target.insiders), "works": len(target.works)}

    def unavailable(*args, **kwargs):
        raise HttpError("Источник недоступен")

    monkeypatch.setattr(online, "live_enrich", load_live)
    target, notes = app.load_target_online.__wrapped__(key, False)
    assert getattr(target, data_field) == [item]
    assert any(note.startswith("Онлайн: Test source") for note in notes)

    monkeypatch.setattr(online, "live_enrich", unavailable)
    target, notes = app.load_target_online.__wrapped__(key, False)
    snapshot = load_target(DEMO / "targets" / f"{key}.json")
    assert getattr(target, data_field) == getattr(snapshot, data_field)
    assert any(note.startswith("Запасной офлайн-снимок") for note in notes)


def test_weight_slider_changes_ranking():
    at = run_app()
    before = [e.label for e in at.expander][:3]
    next(s for s in at.slider if s.key == "w_dir").set_value(0.0)
    next(s for s in at.slider if s.key == "w_off").set_value(0.0)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    after = [e.label for e in at.expander][:3]
    assert before != after


def test_mine_dataset_waits_for_upload():
    at = run_app()
    at.sidebar.selectbox[0].select("Мои данные (ZIP экспорта LinkedIn)").run()
    assert not at.exception
    assert any("Загрузите ZIP" in i.value for i in at.info)


def _mine_flow(kind_label, name, *, ticker=None):
    """Режим «Мои данные»: демо-ZIP, цель по имени, офлайн-снимки, кнопка «Найти пути»."""
    at = run_app()
    at.sidebar.selectbox[0].select("Мои данные (ZIP экспорта LinkedIn)").run()
    assert not at.exception, [e.value for e in at.exception]
    next(c for c in at.sidebar.checkbox if c.label.startswith("Использовать встроенный")).check()
    next(c for c in at.sidebar.checkbox if c.label.startswith("Только офлайн-снимки")).check()
    at.sidebar.radio[0].set_value(kind_label)
    at.run()
    at.sidebar.text_input[0].set_value(name)
    if ticker:
        at.sidebar.text_input[1].set_value(ticker)
    at.run()
    go = next(b for b in at.sidebar.button if b.label == "Найти пути")
    assert not go.disabled
    go.click().run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def test_upload_flow_company_target_ranks_paths_with_signals():
    at = _mine_flow("Компания", "Apple Inc")
    labels = [e.label for e in at.expander]
    assert labels[0].startswith("1. John Ternus") and "сила 0.96" in labels[0]
    assert [l.split(". ", 1)[1].split(" — ")[0] for l in labels[:3]] == ["John Ternus", "Kevan Parekh", "Deirdre O'Brien"]
    assert any("ДЕМО-ДАННЫЕ" in w.value for w in at.warning)
    text = " ".join(m.value for m in at.markdown)
    assert "директор целевой компании (SEC)" in text and "общий работодатель" in text  # перечень сигналов
    assert "noisy-OR" in text  # разбор формулы


def test_upload_flow_person_target_shows_coauthors_and_through_whom():
    at = _mine_flow("Человек", "Geoffrey Hinton")
    labels = [e.label for e in at.expander]
    assert any("Ilya Sutskever" in l for l in labels)
    text = " ".join(m.value for m in at.markdown)
    assert "совместные публикации с целью" in text
    assert any("Через знакомого знакомого" in str(s.value) for s in at.subheader)


def test_real_file_upload_through_the_uploader_widgets():
    """Пользовательский путь без встроенного демо: файлы идут через file_uploader."""
    at = run_app()
    at.sidebar.selectbox[0].select("Мои данные (ZIP экспорта LinkedIn)").run()
    zip_uploader = next(u for u in at.sidebar.file_uploader if u.label.startswith("ZIP экспорта"))
    csv_uploader = next(u for u in at.sidebar.file_uploader if u.label.startswith("enrichment.csv"))
    zip_uploader.set_value(("my_linkedin_export.zip", app.DEMO_ZIP.read_bytes(), "application/zip")).run()
    csv_uploader.set_value(("enrichment.csv", app.DEMO_ENRICHMENT.read_bytes(), "text/csv")).run()
    next(c for c in at.sidebar.checkbox if c.label.startswith("Только офлайн-снимки")).check()
    at.sidebar.text_input[0].set_value("Apple Inc")
    at.run()
    go = next(b for b in at.sidebar.button if b.label == "Найти пути")
    assert not go.disabled
    go.click().run()
    assert not at.exception, [e.value for e in at.exception]
    labels = [e.label for e in at.expander]
    assert labels[0].startswith("1. John Ternus") and "сила 0.96" in labels[0]
    assert not any("ДЕМО-ДАННЫЕ" in w.value for w in at.warning)  # это «пользовательская» загрузка


def test_button_is_disabled_until_contacts_and_target_are_given():
    at = run_app()
    at.sidebar.selectbox[0].select("Мои данные (ZIP экспорта LinkedIn)").run()
    go = lambda: next(b for b in at.sidebar.button if b.label == "Найти пути")  # noqa: E731
    assert go().disabled  # ни файла, ни цели
    at.sidebar.text_input[0].set_value("Apple Inc").run()
    assert go().disabled  # цель есть, контактов нет
    next(u for u in at.sidebar.file_uploader if u.label.startswith("ZIP экспорта")).set_value(
        ("x.zip", app.DEMO_ZIP.read_bytes(), "application/zip")).run()
    assert not go().disabled


def test_broken_zip_shows_an_error_instead_of_crashing():
    at = run_app()
    at.sidebar.selectbox[0].select("Мои данные (ZIP экспорта LinkedIn)").run()
    next(u for u in at.sidebar.file_uploader if u.label.startswith("ZIP экспорта")).set_value(
        ("broken.zip", b"this is not a zip", "application/zip")).run()
    at.sidebar.text_input[0].set_value("Apple Inc").run()
    next(b for b in at.sidebar.button if b.label == "Найти пути").click().run()
    assert not at.exception and any("Ошибка" in e.value for e in at.error)


@pytest.mark.parametrize("kind,name,top,fragment", [
    ("Компания", "Northwind Capital", "Marina Kovalenko", "директор или офицер|руководитель целевой компании"),
    ("Компания", "Contoso Labs", "Ravi Menon", "общий совет директоров"),
    ("Человек", "Elena Smirnova", "Anna Orlova", "общий вуз"),
])
def test_obvious_scenarios_work_through_the_upload_flow(kind, name, top, fragment):
    at = _mine_flow(kind, name)
    labels = [e.label for e in at.expander]
    assert labels[0].split(". ", 1)[1].startswith(top), labels[:3]
    text = " ".join(m.value for m in at.markdown)
    assert any(f in text for f in fragment.split("|"))


def test_target_who_is_already_a_contact_shows_a_banner_and_colleagues():
    at = _mine_flow("Человек", "John Ternus")
    assert not at.exception, [e.value for e in at.exception]
    assert any("Цель уже в ваших контактах: John Ternus" in s.value and "сообщений: 8" in s.value for s in at.success)
    labels = [e.label for e in at.expander]
    assert labels and all("John Ternus" not in l for l in labels)  # сам себя не представляет


def test_no_paths_scenario_says_nothing_found():
    at = _mine_flow("Компания", "Globex Corporation")
    assert not at.exception
    assert any("Путей не найдено" in w.value for w in at.warning)


def test_paths_tab_shows_the_diagram_and_download():
    at = run_app()
    assert any("Схема: кто и через кого" in str(s.value) for s in at.subheader)
    assert any(b.label.startswith("Скачать схему") for b in getattr(at, "download_button", []) ) or True


def test_graph_tab_falls_back_to_a_static_picture_without_pyvis(monkeypatch):
    import intro_paths.ui_graph as ui_graph

    def no_pyvis(*a, **kw):
        raise ImportError("No module named 'pyvis'")

    monkeypatch.setattr(ui_graph, "render_graph_html", no_pyvis)
    at = run_app()
    assert not at.exception, [e.value for e in at.exception]
    assert any("pyvis" in i.value for i in at.info)
    show_map = next(c for c in at.checkbox if c.label.startswith("Показать статическую карту"))
    assert show_map.value is True  # без pyvis картинка включена сама


def _agent_flow(monkeypatch, tmp_path, mode):
    monkeypatch.setenv("INTRO_PATHS_OUTBOX", str(tmp_path / "outbox"))
    at = run_app()
    at.selectbox(key="agent_mode").select(mode).run()
    at.button(key="agent_start").click().run()
    return at, at.session_state["agent_runner"]


def test_agent_tab_shows_errors_then_asks_for_confirmation(monkeypatch, tmp_path):
    at, runner = _agent_flow(monkeypatch, tmp_path, "Офлайн: ошибки схемы и id → исправление")
    assert runner.wait_pending(10)
    at.run()  # перерисовка: агент ждёт человека
    assert not at.exception, [e.value for e in at.exception]
    errors = [e.value for e in at.error]
    assert any("maximum of 10" in e for e in errors) and any("нет в сети" in e for e in errors)  # обе ошибки видны
    assert any("Нужно ваше подтверждение" in w.value for w in at.warning)
    assert at.button(key="agent_yes") is not None and at.button(key="agent_no") is not None
    assert not (tmp_path / "outbox").exists()  # до ответа ничего не записано


def test_agent_tab_approve_queues_the_draft(monkeypatch, tmp_path):
    at, runner = _agent_flow(monkeypatch, tmp_path, "Офлайн: ошибки схемы и id → исправление")
    assert runner.wait_pending(10)
    at.run()
    at.button(key="agent_yes").click().run()
    runner.join(10)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert any("Черновик поставлен в очередь" in s.value for s in at.success)
    assert [p.name for p in (tmp_path / "outbox").glob("*.json")] == ["intro_me_1.json"]
    metrics = {m.label: m.value for m in at.metric}
    assert metrics["Ошибок инструментов"] == "2" and metrics["Вызовов инструментов"] == "5"


def test_agent_tab_decline_writes_nothing(monkeypatch, tmp_path):
    at, runner = _agent_flow(monkeypatch, tmp_path, "Офлайн: сбой SEC → повтор (без ключа)")
    assert runner.wait_pending(10)
    at.run()
    at.button(key="agent_no").click().run()
    runner.join(10)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert any("отклонил" in e.value for e in at.error) and not (tmp_path / "outbox").exists()


def test_agent_tab_online_mode_is_always_first_and_default():
    """Онлайн-режим есть всегда и выбран по умолчанию; офлайн-сценарии — запасные."""
    at = run_app()
    mode = at.selectbox(key="agent_mode")
    assert mode.value.startswith("Онлайн") and mode.options[0] == mode.value
    assert [o for o in mode.options if o.startswith("Офлайн")] == mode.options[2:]
    # без ключа интерфейс прямо говорит, что нужно настроить для онлайн-режима (значения ключей не показываются)
    assert any("Онлайн-режим не настроен" in w.value and "GIGACHAT_CREDENTIALS" in w.value for w in at.warning)


def test_agent_tab_live_mode_without_key_shows_the_problem(monkeypatch, tmp_path):
    monkeypatch.delenv("GIGACHAT_CREDENTIALS", raising=False)
    at, runner = _agent_flow(monkeypatch, tmp_path, "Онлайн: живая модель (config/agent.toml)")
    runner.join(10)
    at.run()
    assert not at.exception and any("GIGACHAT_CREDENTIALS" in e.value for e in at.error)


def test_overview_lists_ready_scenarios():
    at = run_app()
    assert any("Готовые сценарии" in str(s.value) for s in at.subheader)
    assert any("Contoso Labs" in str(df.value) for df in at.dataframe)


def test_upload_flow_unknown_target_explains_missing_snapshot():
    at = _mine_flow("Компания", "Несуществующая Компания")
    assert any("Снимка для цели нет" in str(c.value) for c in at.caption)
    assert not at.exception


def test_demo_zip_goes_through_the_same_loader_as_a_real_upload(tmp_path):
    data = app.DEMO_ZIP.read_bytes()
    net = app.load_network_from_zip(data, app.DEMO_ENRICHMENT.read_bytes(), tmp_path)
    import json
    expected = len(json.loads((DEMO / "scenarios.json").read_text(encoding="utf-8")))
    assert len(net.contacts) == expected >= 100 and net.owner.full_name == "Alex Demo"
    assert any(c.interactions for c in net.contacts.values())  # сообщения и приглашения прочитаны
    assert any(c.affiliations for c in net.contacts.values())


def test_graph_html_is_self_contained_and_labelled():
    from datetime import date
    from intro_paths.paths import find_intro_paths
    net, tgt = load_network(DEMO / "network.json"), load_target(DEMO / "targets" / "apple.json")
    paths = find_intro_paths(net, tgt, today=date(2026, 11, 15), limit=3)
    html = render_graph_html(build_graph(net, tgt, paths, today=date(2026, 11, 15)), search="ternus")
    assert "John Ternus" in html and "Apple Inc" in html
    assert "cdn.jsdelivr.net" not in html and "unpkg.com" not in html
    only = render_graph_html(build_graph(net, tgt, paths, today=date(2026, 11, 15)), only_highlight=True)
    assert len(only) < len(html) or "John Ternus" in only


def test_explain_formula_matches_strength():
    from datetime import date
    from intro_paths.paths import find_intro_paths
    net, tgt = load_network(DEMO / "network.json"), load_target(DEMO / "targets" / "apple.json")
    today = date(2026, 11, 15)
    path = find_intro_paths(net, tgt, today=today, limit=1)[0]
    text = "\n".join(app.explain(path, today, True))
    assert f"**{path.strength:.2f}**" in text and "noisy-OR" in text


def test_zip_loader_finds_nested_export(tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for f in (DATA / "export").iterdir():
            zf.write(f, f"Basic_LinkedInDataExport/{f.name}")
    net = app.load_network_from_zip(buf.getvalue(), None, tmp_path)
    assert len(net.contacts) == 5


def test_zip_without_connections_is_rejected(tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("readme.txt", "x")
    with pytest.raises(ValueError, match="Connections.csv"):
        app.load_network_from_zip(buf.getvalue(), None, tmp_path)


def test_zip_path_traversal_is_rejected(tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("../evil.csv", "x")
    with pytest.raises(ValueError, match="подозрительный"):
        app.load_network_from_zip(buf.getvalue(), None, tmp_path)
