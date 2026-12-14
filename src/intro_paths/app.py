"""Streamlit-интерфейс Intro-Path Discovery.

Запуск:  streamlit run src/intro_paths/app.py

Вкладки: обзор конвейера и целей проекта, данные, интерактивный граф, ранжированные пути,
«как считается» (с пересчётом весов) и источники/приватность.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import zipfile
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path

# Работает и без установки пакета (`streamlit run src/intro_paths/app.py`), в любом окружении.
_SRC = str(Path(__file__).resolve().parents[1])
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

import streamlit as st
import streamlit.components.v1 as components

from intro_paths.config import build_services, load_env
from intro_paths.graph import ChainPath, build_graph, find_chain_paths, graph_stats
from intro_paths.models import Affiliation, Network, Period, Target
from intro_paths.network import build_network
from intro_paths.normalize import normalize_org
from intro_paths.paths import IntroPath, find_intro_paths, with_direct_contacts
from intro_paths.scoring import (
    DEFAULT,
    ScoringConfig,
    combine_strength,
    effective_warmth,
    network_has_interactions,
)
from intro_paths.store import load_network, load_target
from intro_paths.target_enrich import confirm_candidates, enrich_company, enrich_person
from intro_paths.agent.checkpoints import CheckpointStore
from intro_paths.agent.config import AgentConfig, load_config
from intro_paths.agent.memory import ALLOWED_CATEGORIES, MemoryStore
from intro_paths.agent.observability import (
    otlp_endpoint_configured,
    render_prometheus_metrics,
    tail_jsonl_log,
    to_otlp_payload,
)
from intro_paths.agent.runner import (
    COMPARE_MODEL_PRESETS,
    COMPARE_PRESETS_BY_KEY,
    AgentRunner,
    MultiModelRunner,
)
from intro_paths.online import LIVE_ERRORS, OFFLINE_ENV, check_online, enrich_online, forced_offline
from intro_paths.picture import graph_svg, paths_diagram_svg
from intro_paths.ui_graph import legend, render_graph_html
from intro_paths.ui_scenarios import (
    MEMORY_SCENARIOS,
    UI_SCENARIOS,
    WEB_SEARCH_SCENARIOS,
    load_eval_report_scenarios,
)


def _st_version() -> tuple[int, int]:
    parts = (st.__version__.split(".") + ["0", "0"])[:2]
    return int(parts[0]), int(re.sub(r"\D", "", parts[1]) or 0)


# st.dataframe(**STRETCH) есть только в новых Streamlit; в старых — use_container_width
STRETCH = {"width": "stretch"} if _st_version() >= (1, 50) else {"use_container_width": True}


def embed_html(html: str, height: int) -> None:
    """Показать HTML/SVG во фрейме: st.iframe в новых версиях, components.html в старых."""
    if hasattr(st, "iframe"):
        st.iframe(html, height=height)
    else:
        components.html(html, height=height, scrolling=True)


def show_svg(svg: str) -> None:
    match = re.search(r"viewBox='0 0 (\d+) (\d+)'", svg)
    height = int(match.group(2)) if match else 600
    embed_html(f"<style>body{{margin:0}}svg{{max-width:100%;height:auto}}</style>{svg}", height + 24)

ROOT = Path(__file__).resolve().parents[2]
SAMPLE = ROOT / "data" / "sample"
DEMO = ROOT / "data" / "demo"
DEMO_TODAY = date(2026, 11, 15)
DEMO_ZIP = DEMO / "linkedin_export_demo.zip"
DEMO_ENRICHMENT = DEMO / "enrichment.csv"
DEMO_TARGETS = DEMO / "targets"

DS_APPLE = "Демо: Apple (SEC EDGAR)"
DS_HINTON = "Демо: Geoffrey Hinton (OpenAlex)"
DS_MINE = "Мои данные (ZIP экспорта LinkedIn)"
DEMO_FILES = {DS_APPLE: "apple", DS_HINTON: "hinton"}

# RU-синтетика — набор по умолчанию: русскоязычный, 1500 контактов, вымышленные цели.
RU = ROOT / "data" / "ru"
RU_TODAY = date(2026, 12, 1)
RU_TARGETS = RU / "targets"
DS_RU = "Демо: RU-синтетика (по умолчанию)"
RU_TARGET_CHOICES = {
    "volga": "Волга-Банк (компания)",
    "techno": "ТехноСфера (компания)",
    "sokolova": "Мария Соколова (человек)",
    "globex_ru": "Глобекс Корпорация (путей нет)",
}


@dataclass
class Result:
    network: Network
    target: Target
    paths: list[IntroPath]
    notes: list[str]


# ----------------------------------------------------------------- загрузка и расчёт

def find_export_dir(root: Path) -> Path:
    """Папка с Connections.csv внутри распакованного архива (на любой глубине)."""
    for candidate in root.rglob("Connections.csv"):
        return candidate.parent
    raise ValueError("в архиве нет Connections.csv — загрузите экспорт LinkedIn целиком")


def load_network_from_zip(data: bytes, enrichment: bytes | None, workdir: Path) -> Network:
    zip_path = workdir / "export.zip"
    zip_path.write_bytes(data)
    with zipfile.ZipFile(zip_path) as zf:
        for member in zf.namelist():  # защита от path traversal
            if Path(member).is_absolute() or ".." in Path(member).parts:
                raise ValueError("подозрительный путь в архиве")
        zf.extractall(workdir / "export")
    enrichment_path = None
    if enrichment:
        enrichment_path = workdir / "enrichment.csv"
        enrichment_path.write_bytes(enrichment)
    return build_network(find_export_dir(workdir / "export"), enrichment_path)


def run_search(
    network: Network, *, kind: str, name: str, ticker: str = "", online: bool = True,
    offline_only: bool = False, deep: bool = False, top: int = 20, limit: int = 10,
    progress=lambda m: None, snapshot_dir: Path | None = None, today: date | None = None, services=None,
) -> Result:
    """Поиск путей. Онлайн-режим включён по умолчанию; офлайн-снимок — только запасной вариант."""
    notes: list[str] = []
    target = Target(name=name, kind=kind)
    if kind == "company":
        target.affiliations.append(Affiliation("position", name, normalize_org(name), Period(), ""))
    if offline_only or not online or forced_offline():
        if forced_offline() and not offline_only:
            notes.append(f"Сеть отключена ({OFFLINE_ENV}): использую офлайн-снимок")
        if snapshot_dir is not None:  # только готовые снимки SEC EDGAR / OpenAlex, без сети
            from intro_paths.agent.tools import SnapshotEnrichment, ToolError

            try:
                target = SnapshotEnrichment(snapshot_dir).enrich(name, kind, ticker or None)
                notes.append(f"Офлайн-снимок цели: инсайдеров SEC — {len(target.insiders)}, работ — {len(target.works)}")
            except ToolError as exc:
                notes.append(f"Снимка для цели нет, ищу только по месту работы и вузу: {exc}")
    else:
        target, online_notes = enrich_online(target, ticker or None, services=services,
                                             snapshot_dir=snapshot_dir, progress=progress)
        notes += online_notes
        if deep:
            try:
                pubs = (services or build_services(use_edgar=False)).publications
                n = confirm_candidates(network, target, pubs, top=top, progress=progress)
                notes.append(f"Проверено контактов во внешних источниках: {n}")
            except LIVE_ERRORS as exc:
                notes.append(f"Глубокий режим недоступен: {exc}")
    return Result(network, target, find_intro_paths(network, target, today=today, limit=limit), notes)


DEMO_TICKERS = {"apple": "AAPL"}


@st.cache_data(ttl=3600, show_spinner="Онлайн: запрашиваю SEC EDGAR / OpenAlex / Crossref…")
def load_target_online(key: str, offline: bool):
    """Цель демо-набора: онлайн по умолчанию, при сбое или пустом ответе — снимок. Кэш на час."""
    snapshot = load_target(DEMO / "targets" / f"{key}.json")
    if offline:
        return snapshot, [f"Сеть отключена ({OFFLINE_ENV}): офлайн-снимок цели"]
    fresh = Target(name=snapshot.name, affiliations=list(snapshot.affiliations), kind=snapshot.kind)
    target, notes = enrich_online(fresh, DEMO_TICKERS.get(key), snapshot_dir=DEMO_TARGETS)
    if target is fresh:  # онлайн ничего не дал и снимка нет — остаёмся на снимке демо-набора
        target = snapshot
    return target, notes


def paths_to_rows(paths: list[IntroPath]) -> list[dict]:
    return [
        {"#": i, "Контакт": p.connector.full_name, "Сила": p.strength,
         "Сигналы": "; ".join(s.detail for s in p.signals if s.weight > 0),
         "Профиль": p.connector.profile_url}
        for i, p in enumerate(paths, start=1)
    ]


def paths_to_json(paths: list[IntroPath]) -> str:
    payload = [
        {"rank": i, "connector": {"id": p.connector.id, "full_name": p.connector.full_name,
                                  "profile_url": p.connector.profile_url},
         "strength": p.strength,
         "signals": [{"code": s.code, "detail": s.detail, "weight": s.weight,
                      "evidence_url": s.evidence_url} for s in p.signals]}
        for i, p in enumerate(paths, start=1)
    ]
    return json.dumps(payload, ensure_ascii=False, indent=2)


def explain(path: IntroPath, today: date, has_data: bool) -> list[str]:
    """Разбор формулы: noisy-OR по сигналам и множитель тепла."""
    weighted = [s for s in path.signals if s.weight > 0]
    if not weighted:
        return []
    factors = " · ".join(f"(1 − {s.weight:.2f})" for s in weighted)
    base = combine_strength(weighted)
    warm = effective_warmth(path.connector, today, has_data)
    mult = 1.0 if warm is None else 0.5 + 0.5 * warm
    lines = [f"**Сигналы (noisy-OR):** 1 − {factors} = **{base:.2f}**"]
    lines.append("Данных о переписке нет → множитель тепла **1.00**" if warm is None else
                 f"**Тепло связи** {warm:.2f} → множитель 0.5 + 0.5·{warm:.2f} = **{mult:.2f}**")
    lines.append(f"**Итог:** {base:.2f} × {mult:.2f} = **{path.strength:.2f}**")
    return lines


@st.cache_data(show_spinner=False)
def load_dataset(base: Path, key: str):
    network = load_network(base / "network.json")
    target = load_target(base / "targets" / f"{key}.json")
    scenarios_path = base / "scenarios.json"
    scenarios = json.loads(scenarios_path.read_text(encoding="utf-8")) if scenarios_path.exists() else {}
    return network, target, scenarios


def load_demo(key: str):
    return load_dataset(DEMO, key)


# --------------------------------------------------------------------------- вкладки

def weights_ui() -> ScoringConfig:
    st.markdown("Меняйте веса — рейтинг на вкладке «Пути» и граф пересчитаются сразу.")
    c1, c2, c3 = st.columns(3)
    with c1:
        st.caption("Организации")
        employer = st.slider("Общий работодатель", 0.0, 1.0, DEFAULT.employer, 0.05, key="w_employer")
        school = st.slider("Общий вуз", 0.0, 1.0, DEFAULT.school, 0.05, key="w_school")
        board = st.slider("Общий совет директоров", 0.0, 1.0, DEFAULT.board, 0.05, key="w_board")
    with c2:
        st.caption("Люди")
        director = st.slider("Директор цели (SEC)", 0.0, 1.0, DEFAULT.insider_director, 0.05, key="w_dir")
        officer = st.slider("Офицер цели (SEC)", 0.0, 1.0, DEFAULT.insider_officer, 0.05, key="w_off")
        co_base = st.slider("Соавторство: первая работа", 0.0, 1.0, DEFAULT.coauthor_base, 0.05, key="w_cob")
        co_step = st.slider("Соавторство: +за каждую работу", 0.0, 0.3, DEFAULT.coauthor_step, 0.01, key="w_cos")
    with c3:
        st.caption("Понижающие коэффициенты")
        unknown = st.slider("Период неизвестен", 0.0, 1.0, DEFAULT.unknown_time_factor, 0.05, key="w_unk")
        name_only = st.slider("Совпало только имя", 0.0, 1.0, DEFAULT.name_only_factor, 0.05, key="w_name")
        stale = st.slider("Давнее свидетельство", 0.0, 1.0, DEFAULT.stale_factor, 0.05, key="w_stale")
        hop = st.slider("Скидка за 3-й хоп", 0.0, 1.0, DEFAULT.hop_discount, 0.05, key="w_hop")
    return replace(
        DEFAULT, employer=employer, school=school, board=board, insider_director=director,
        insider_officer=officer, coauthor_base=co_base, coauthor_step=co_step,
        unknown_time_factor=unknown, name_only_factor=name_only, stale_factor=stale, hop_discount=hop,
    )


def tab_overview(network, target, graph, has_data, demo, dataset_dir=DEMO):
    contacts = list(network.contacts.values())
    cols = st.columns(6)
    cols[0].metric("Контактов", len(contacts))
    cols[1].metric("Аффилиаций", sum(len(c.affiliations) for c in contacts))
    cols[2].metric("С перепиской", sum(1 for c in contacts if c.interactions))
    cols[3].metric("Инсайдеров SEC", len(target.insiders))
    cols[4].metric("Работ OpenAlex", len(target.works))
    stats = graph_stats(graph)
    cols[5].metric("Граф: узлы / рёбра", f"{stats['nodes']} / {stats['edges']}")

    st.subheader("Как работает конвейер")
    st.graphviz_chart(
        'digraph { rankdir=LR; node [shape=box, style="rounded,filled", fillcolor="#eef3fb", fontname="Helvetica"];'
        ' A [label="1. Импорт\\nконтактов LinkedIn\\n(ZIP/CSV)"]; B [label="2. Обогащение\\nSEC EDGAR · OpenAlex\\nCrossref · enrichment.csv"];'
        ' C [label="3. Граф связей\\nлюди · организации\\nвузы · работы"]; D [label="4. Пути\\nвладелец → контакт → цель\\n+ через знакомого"];'
        ' E [label="5. Ранжирование\\nсила = noisy-OR сигналов\\n× тепло связи"]; A -> B -> C -> D -> E; }'
    )
    st.subheader("Цели проекта и их состояние")
    st.dataframe([
        {"Цель": "Импорт контактов из LinkedIn", "Статус": "✅", "Как": "ZIP экспорта; Connections/Positions/Education/Messages/Invitations", "Ограничение": "API LinkedIn не используется (ToS)"},
        {"Цель": "Обогащение профилей", "Статус": "✅", "Как": "SEC EDGAR, OpenAlex, Crossref, enrichment.csv", "Ограничение": "EDGAR — только компании США; Google Scholar не подключён"},
        {"Цель": "Граф связей", "Статус": "✅", "Как": "вкладка «Граф»", "Ограничение": "связи контакт↔контакт выведены, а не подтверждены"},
        {"Цель": "Короткие и сильные пути", "Статус": "✅", "Как": "2 хопа — по сигналам; 3 хопа — через знакомого знакомого", "Ограничение": "3-й хоп — оценка со скидкой"},
        {"Цель": "Сигналы: работодатель, вуз, совет, соавторство, взаимодействия", "Статус": "✅", "Как": "вкладка «Как считается»", "Ограничение": "совпадение людей по имени ненадёжно (×0.5 без подтверждения)"},
        {"Цель": "Оценка силы и перечень сигналов", "Статус": "✅", "Как": "вкладка «Пути»: формула с подстановкой", "Ограничение": "веса стартовые, не калибрированы"},
        {"Цель": "Интерфейс загрузки контактов и цели", "Статус": "✅", "Как": "боковая панель", "Ограничение": "хранение данных локальное"},
    ], hide_index=True, **STRETCH)
    scenarios_file = dataset_dir / "demo_scenarios.json"
    if scenarios_file.exists():
        st.subheader("Готовые сценарии для проверки")
        st.caption("Режим «Мои данные» → демо-ZIP → цель из таблицы → «Найти пути». Таблица сверяется с движком тестами.")
        rows = json.loads(scenarios_file.read_text(encoding="utf-8"))
        st.dataframe([
            {"Сценарий": s["title"], "Цель": s["target"], "Тип": "компания" if s["kind"] == "company" else "человек",
             "Что увидите": s["what"],
             "Ожидается": (f"{s['top']} — {', '.join(s['codes'])}" if "top" in s else
                           f"{s['in_top'][0]} в топ-{s['in_top'][1]} — {', '.join(s['codes'])}" if "in_top" in s
                           else "ничего не найдено")}
            for s in rows
        ], hide_index=True, **STRETCH)
    if demo:
        st.caption(f"В демо-режиме внешние сервисы не вызываются: данные берутся из `{dataset_dir.relative_to(ROOT)}/`.")


def tab_data(network, target, scenarios):
    st.subheader("Контакты")
    rows = []
    for c in network.contacts.values():
        row = {
            "Контакт": c.full_name,
            "Работа": ", ".join(dict.fromkeys(a.name for a in c.affiliations if a.kind == "position")),
            "Вуз": ", ".join(dict.fromkeys(a.name for a in c.affiliations if a.kind == "education")),
            "Сообщений": sum(i.count for i in c.interactions if i.kind == "message"),
            "Работ": len(c.works),
        }
        if scenarios:
            row["Сценарий"] = scenarios.get(c.id, {}).get("tag", "")
        rows.append(row)
    st.dataframe(rows, hide_index=True, **STRETCH)
    st.subheader(f"Инсайдеры целевой компании (SEC EDGAR): {len(target.insiders)}")
    if target.insiders:
        st.dataframe([
            {"Имя": i.name, "Роль": ("директор" if i.is_director else "") + (" офицер" if i.is_officer else ""),
             "Должность": i.title, "Впервые": i.first_seen, "Последний раз": i.last_seen, "Документ": i.source_url}
            for i in target.insiders
        ], hide_index=True, **STRETCH,
            column_config={"Документ": st.column_config.LinkColumn(display_text="SEC")})
    else:
        st.caption("Нет данных: цель — не компания или EDGAR не подключён.")
    st.subheader(f"Работы цели (OpenAlex/Crossref): {len(target.works)}")
    if target.works:
        st.dataframe([
            {"Год": w.year, "Название": w.title, "Соавторов": len(w.coauthors), "Ссылка": w.url}
            for w in target.works
        ], hide_index=True, **STRETCH,
            column_config={"Ссылка": st.column_config.LinkColumn(display_text="OpenAlex")})
    else:
        st.caption("Нет данных: цель — не человек или источники публикаций не подключены.")


def tab_graph(network, target, paths, chains, cfg, today, default_inferred=False):
    st.markdown("**Как читать граф.** Вы в центре, вокруг — контакты. Организации, вузы и работы "
                "соединяют людей; красным выделены топ-пути к цели. Пунктир — выведенная, "
                "не подтверждённая связь.")
    c1, c2, c3, c4 = st.columns(4)
    show_orgs = c1.checkbox("Организации", True)
    show_schools = c1.checkbox("Вузы", True)
    show_works = c2.checkbox("Работы (OpenAlex)", True)
    show_insiders = c2.checkbox("Инсайдеры SEC", True)
    inferred = c3.checkbox("Выведенные связи контактов", default_inferred)
    show_chains = c3.checkbox("Мосты (3-й хоп)", True)
    only_top = c4.checkbox("Только топ-пути", False)
    top_n = c4.number_input("Топ путей в подсветке", 1, 20, min(5, max(1, len(paths))))
    c5, c6 = st.columns(2)
    min_weight = c5.slider("Минимальный вес ребра", 0.0, 1.0, 0.0, 0.05)
    search = c6.text_input("Найти узел (подсветится)")

    graph = build_graph(
        network, target, paths[: int(top_n)], chains[:5] if show_chains else None,
        show_orgs=show_orgs, show_schools=show_schools, show_works=show_works,
        show_insiders=show_insiders, inferred=inferred, today=today, cfg=cfg,
    )
    interactive = None
    try:
        interactive = render_graph_html(graph, min_weight=min_weight, search=search, only_highlight=only_top,
                                        max_edges=8000)
    except ImportError:
        st.info("Интерактивный граф недоступен: не установлен pyvis (`pip install pyvis`). "
                "Ниже — статическая карта связей: это та же картина в виде картинки.")
    if interactive:
        embed_html(interactive, 700)
        st.markdown(" &nbsp; ".join(
            f"<span style='color:{color}'>●</span> {label}" for label, color, _ in legend()),
            unsafe_allow_html=True)
    show_map = st.checkbox("Показать статическую карту связей (картинку)", value=interactive is None)
    if show_map:
        svg = graph_svg(graph)
        show_svg(svg)
        st.download_button("Скачать карту связей (SVG)", svg, "graph.svg", "image/svg+xml", key="dl_graph_svg")

    stats = graph_stats(graph)
    a, b, c = st.columns(3)
    a.metric("Узлов", stats["nodes"])
    b.metric("Рёбер", stats["edges"])
    c.metric("Компонент связности", stats["components"])
    d1, d2 = st.columns(2)
    d1.caption("Узлы по типам")
    d1.dataframe([{"Тип": k, "Число": v} for k, v in stats["nodes_by_type"].items()], hide_index=True)
    d2.caption("Рёбра по видам")
    d2.dataframe([{"Вид": k, "Число": v} for k, v in stats["edges_by_kind"].items()], hide_index=True)
    st.caption("Самые связанные контакты: " + ", ".join(f"{n} ({d})" for n, d in stats["top_contacts"]))

    st.subheader("Инспектор узла")
    labelled = {f"{n.label} · {n.type}": n.id for n in graph.nodes.values()}
    pick = st.selectbox("Выберите узел", sorted(labelled))
    if pick:
        node_id = labelled[pick]
        rows = [{"Связь": e.kind, "С кем": graph.nodes[other].label, "Вес": round(e.weight, 2),
                 "Описание": e.label, "Выведено": e.inferred, "Источник": e.evidence_url}
                for e, other in graph.neighbors(node_id)]
        st.dataframe(rows, hide_index=True, **STRETCH,
                     column_config={"Источник": st.column_config.LinkColumn(display_text="открыть")})


def tab_paths(network, target, paths, chains, today, has_data, key):
    st.subheader("Схема: кто и через кого может представить")
    diagram = paths_diagram_svg(network.owner.full_name or "Вы", target.name, paths, chains)
    show_svg(diagram)
    st.download_button("Скачать схему (SVG)", diagram, "intro_paths.svg", "image/svg+xml", key=f"dl_svg_{key}")
    if not paths:
        st.warning("Путей не найдено. Добавьте источники или enrichment.csv с историей работы контактов.")
    else:
        st.dataframe(paths_to_rows(paths), hide_index=True, **STRETCH, column_config={
            "Сила": st.column_config.ProgressColumn(min_value=0.0, max_value=1.0, format="%.2f"),
            "Профиль": st.column_config.LinkColumn(display_text="LinkedIn"),
        })
        for i, p in enumerate(paths, start=1):
            with st.expander(f"{i}. {p.connector.full_name} — сила {p.strength:.2f}"):
                st.markdown(f"Вы → **{p.connector.full_name}** → **{target.name}**")
                for s in p.signals:
                    if s.weight > 0:
                        line = f"- {s.detail} — вес **{s.weight:.2f}**"
                        st.markdown(f"{line} · [источник]({s.evidence_url})" if s.evidence_url else line)
                    else:
                        st.markdown(f"- {s.detail}")
                for line in explain(p, today, has_data):
                    st.markdown(line)
        st.download_button("Скачать JSON", paths_to_json(paths), "intro_paths.json", "application/json", key=f"dl_{key}")
    st.subheader("Через знакомого знакомого (3 хопа, оценка)")
    st.caption("Контакт связан с человеком вокруг цели (директор SEC или соавтор), которого нет в вашей сети. "
               "Связь выведена по общей организации — не подтверждена.")
    if chains:
        st.dataframe([
            {"Через": c.via.full_name, "Мост": c.bridge_name, "Роль моста": c.bridge_role,
             "Сила": c.strength, "Связь контакт–мост": c.link, "Почему": c.link_detail}
            for c in chains
        ], hide_index=True, **STRETCH,
            column_config={"Сила": st.column_config.ProgressColumn(min_value=0.0, max_value=1.0, format="%.2f")})
    else:
        st.caption("Таких цепочек нет.")


# Онлайн-режим всегда первый и выбран по умолчанию; офлайн-сценарии — запасные и для воспроизводимой демонстрации.
AGENT_MODES = {
    "Онлайн: живая модель (config/agent.toml)": (
        "agent.toml", "Кто из моих контактов может представить меня Волга-Банку? Подготовь запрос лучшему кандидату.",
        "Настоящая модель через RouterAI (`sber/gigachat-4`) и онлайн-данные (SEC EDGAR / OpenAlex / Crossref; "
        "при сбое — офлайн-снимок). Нужны `API_KEY` и `API_LINK` (или `ROUTERAI_API_KEY`) в `.env`."),
    "Онлайн: живая модель + имитация сбоя SEC": (
        "agent.demo-live.toml", "Кто из моих контактов может представить меня Contoso Labs? Подготовь запрос лучшему кандидату.",
        "Настоящая модель через RouterAI (платно); первый вызов SEC падает по таймауту — смотрите, как агент выходит из ошибки."),
    "Офлайн: ошибки схемы и id → исправление": (
        "agent.demo-errors.toml", "Найди пути к Contoso Labs, покажи 50 лучших и подготовь запрос лучшему кандидату.",
        "Без ключа и сети. Две ошибки подряд (limit=50 и имя вместо id) и их исправление. Цель: Contoso Labs."),
    "Офлайн: сбой SEC → повтор (без ключа)": (
        "agent.demo.toml", "Найди, кто из моих контактов может представить меня Apple Inc, и подготовь запрос лучшему кандидату.",
        "Без ключа и сети. Запись разговора с моделью, инструменты настоящие. Цель: Apple Inc."),
}


def _ui_state_dir() -> Path:
    env_outbox = os.environ.get("INTRO_PATHS_OUTBOX")
    if env_outbox:
        return Path(env_outbox).parent / "ui_state"
    return ROOT / "data" / "ui_state"


def _ui_memory_db() -> Path:
    return _ui_state_dir() / "ui_memory.sqlite3"


def _ui_telemetry_db() -> Path:
    return _ui_state_dir() / "telemetry.sqlite3"


def _ui_trace_log() -> Path:
    env_outbox = os.environ.get("INTRO_PATHS_OUTBOX")
    if env_outbox:
        return _ui_state_dir() / "agent_traces.jsonl"
    env_log = (os.environ.get("INTRO_PATHS_TRACE_LOG") or "").strip()
    if env_log:
        return Path(env_log)
    return ROOT / "data" / "logs" / "agent_traces.jsonl"


def online_ready() -> tuple[bool, str]:
    """Заданы ли ключ и адрес модели (значения не показываем)."""
    cfg = load_config(ROOT / "config/agent.toml")
    if cfg.provider == "gigachat":
        has_creds = bool((os.environ.get(cfg.credentials_env) or "").strip())
        if has_creds:
            return True, "Онлайн-режим готов: ключ GigaChat задан."
        return False, (
            f"Онлайн-режим не настроен: задайте {cfg.credentials_env} в `.env` "
            "(проверка — вкладка «Источники и приватность»)."
        )
    if cfg.provider == "anthropic":
        if (os.environ.get("ANTHROPIC_API_KEY") or "").strip():
            return True, "Онлайн-режим готов: ключ Anthropic задан."
        return False, "Онлайн-режим не настроен: задайте ANTHROPIC_API_KEY в `.env`."
    has_key = bool((os.environ.get(cfg.api_key_env) or "").strip())
    has_link = bool((os.environ.get(cfg.base_url_env) or "").strip())
    if cfg.provider == "router_ai":
        has_key = has_key or bool((os.environ.get("ROUTERAI_API_KEY") or "").strip())
        has_link = has_link or bool((os.environ.get("ROUTERAI_BASE_URL") or "").strip())
    if has_key and has_link:
        label = f"RouterAI ({cfg.model})" if cfg.provider == "router_ai" else "API модели"
        return True, f"Онлайн-режим готов: {label} подключён."
    missing = " и ".join(n for n, ok in ((cfg.api_key_env, has_key), (cfg.base_url_env, has_link)) if not ok)
    return False, f"Онлайн-режим не настроен: задайте {missing} в `.env` (проверка — вкладка «Источники и приватность»)."


def agent_cfg(file: str, targets_dir: Path = DEMO_TARGETS) -> AgentConfig:
    """Конфиг агента с абсолютными путями: интерфейс можно запускать из любой папки."""
    cfg = load_config(ROOT / "config" / file)
    outbox = os.environ.get("INTRO_PATHS_OUTBOX") or str(ROOT / "data" / "outbox")
    return replace(cfg, script=str(ROOT / cfg.script) if cfg.script else "", targets_dir=str(targets_dir),
                   outbox_dir=outbox)


def _rerun_app() -> None:
    """Полная перерисовка приложения (важно при вызове из @st.fragment, чтобы остановить опрос)."""
    try:
        st.rerun(scope="app")
    except TypeError:
        st.rerun()


def _short(text: str, limit: int = 380) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


def _open_other_dialog(state_key: str) -> None:
    st.session_state[state_key] = True


def _submit_other_answer(runner: AgentRunner, input_key: str, open_key: str) -> None:
    text = (st.session_state.get(input_key) or "").strip()
    if text:
        runner.answer(text)
        st.session_state[open_key] = False
        st.session_state[input_key] = ""


def _render_runner(runner: AgentRunner, *, key_prefix: str = "agent", compact: bool = False) -> None:
    if runner.running:
        state = "работает…"
    elif runner.error:
        state = "ошибка запуска"
    elif runner.result and runner.result.stop_reason == "llm_error":
        state = "ошибка модели"
    elif runner.result and runner.result.stop_reason == "output_rejected":
        state = "заблокировано защитой"
    else:
        state = "завершён"
    st.caption(f"Статус: **{state}** · ⏱ {runner.elapsed_s:.1f} с")
    events = runner.snapshot()
    if compact and events:
        has_retries = any(e.kind == "retry" for e in events)
        failed_llm = bool(runner.result and runner.result.stop_reason == "llm_error")
        with st.expander(
            f"Шаги и вызовы ({len(events)})",
            expanded=runner.running or bool(runner.pending) or failed_llm or has_retries,
        ):
            for e in events:
                if e.kind == "call":
                    st.code(f"шаг {e.step}: вызов {e.text}", language=None)
                elif e.kind == "memory":
                    st.info(f"🧠 {e.text}")
                elif e.kind == "retry":
                    st.warning(f"🔄 Шаг {e.step}: {_short(e.text, 220)}" if e.step else f"🔄 {_short(e.text, 220)}")
                elif e.kind == "error":
                    st.error(f"Шаг {e.step}: ОШИБКА — {_short(e.text, 220)}" if e.step else f"ОШИБКА — {_short(e.text, 220)}")
                elif e.kind == "ok":
                    st.success(f"Шаг {e.step}: ок — {_short(e.text, 140)}")
                elif e.kind == "model" and e.text:
                    st.markdown(f"🤖 **Шаг {e.step}:** {_short(e.text, 240)}")
                elif e.kind in ("stop", "info"):
                    st.warning(e.text)
    else:
        for e in events:
            if e.kind == "call":
                st.code(f"шаг {e.step}: вызов {e.text}", language=None)
            elif e.kind == "memory":
                st.info(f"🧠 {e.text}")
            elif e.kind == "retry":
                st.warning(f"🔄 Шаг {e.step}: {_short(e.text)}" if e.step else f"🔄 {_short(e.text)}")
            elif e.kind == "error":
                st.error(f"Шаг {e.step}: ОШИБКА — {_short(e.text)}" if e.step else f"ОШИБКА — {_short(e.text)}")
            elif e.kind == "ok":
                st.success(f"Шаг {e.step}: инструмент выполнен — {_short(e.text, 200)}")
            elif e.kind == "model" and e.text:
                st.markdown(f"🤖 **Модель, шаг {e.step}:** {e.text}")
            elif e.kind in ("stop", "info"):
                st.warning(e.text)
    if runner.pending:
        st.warning("**Нужно ваше подтверждение.** Агент хочет выполнить действие от вашего имени:")
        st.markdown("> " + runner.pending.replace("\n", "\n> "))
        other_open_key = f"{key_prefix}_other_open"
        other_input_key = f"{key_prefix}_other_input"
        if compact:
            st.button(
                "Да, поставить в очередь",
                type="primary",
                key=f"{key_prefix}_yes",
                on_click=runner.answer,
                args=(True,),
                **STRETCH,
            )
            st.button(
                "Нет, отклонить",
                key=f"{key_prefix}_no",
                on_click=runner.answer,
                args=(False,),
                **STRETCH,
            )
            st.button(
                "✏️ Иное (уточнить / изменить)",
                key=f"{key_prefix}_other",
                on_click=_open_other_dialog,
                args=(other_open_key,),
                **STRETCH,
            )
        else:
            yes, no, other, _ = st.columns([1.4, 1.1, 1.3, 1.6])
            yes.button("Да, поставить в очередь", type="primary", key=f"{key_prefix}_yes", on_click=runner.answer, args=(True,))
            no.button("Нет, отклонить", key=f"{key_prefix}_no", on_click=runner.answer, args=(False,))
            other.button(
                "✏️ Иное",
                key=f"{key_prefix}_other",
                on_click=_open_other_dialog,
                args=(other_open_key,),
            )
        if st.session_state.get(other_open_key):
            st.text_input(
                "Ваше указание («Иное»)",
                placeholder="Например: сделай письмо короче, на 2 предложения / перенеси на 15:00",
                key=other_input_key,
            )
            st.button(
                "Отправить «Иное» модели",
                type="primary",
                key=f"{key_prefix}_other_submit",
                on_click=_submit_other_answer,
                args=(runner, other_input_key, other_open_key),
                **STRETCH if compact else {},
            )
        st.caption("Сообщение никуда не отправляется: в очередь попадает только черновик.")
    result = runner.result
    if result:
        calls = result.tool_calls
        errors = [c for c in calls if c.is_error]
        if compact:
            st.caption(
                f"Шагов: **{result.steps}** · Вызовов: **{len(calls)}** · Ошибок: **{len(errors)}**"
            )
        else:
            a, b, c = st.columns(3)
            a.metric("Шагов", result.steps)
            b.metric("Вызовов инструментов", len(calls))
            c.metric("Ошибок инструментов", len(errors))
        if getattr(runner, "state", None) is not None:
            st_state = runner.state
            st.caption(
                f"Harness: маршрут `{result.route}` · токены `{result.tokens_used}` · "
                f"бюджет `~{result.cost_rub:.4f} ₽` · Rule of Two "
                f"`{'активно (A+B)' if st_state.taint.rule_of_two_active else 'чисто'}` · "
                f"проверки выхода `{'ок' if not st_state.output_checks else ', '.join(st_state.output_checks)}`"
            )
        if errors:
            st.info("Ошибки возвращаются модели, и она сама меняет вызов — так агент «выходит» из ошибки. "
                    "Ошибочные вызовы ничего не исполняют.")
        st.markdown("**Итоговый ответ агента**")
        st.markdown(result.final_text or "_пусто_")
        st_state = getattr(runner, "state", None)
        if st_state is not None and st_state.output_checks:
            det = getattr(st_state, "output_check_details", {}) or {}
            reasons: list[str] = []
            if "unsupported_number" in st_state.output_checks:
                nums = det.get("unsupported_numbers") or []
                nums_s = ", ".join(f"`{n}`" for n in nums) if nums else "см. трассу"
                reasons.append(f"**Неподтверждённые числа** (нет в данных инструментов/запросе/памяти): {nums_s}")
            if "external_link_or_markup" in st_state.output_checks:
                exts = det.get("external_matches") or []
                ext_s = ", ".join(f"`{x}`" for x in exts) if exts else "внешняя ссылка/разметка"
                reasons.append(f"**Внешняя ссылка / разметка (защита EchoLeak, обезврежено):** {ext_s}")
            if "bidi_or_zero_width" in st_state.output_checks:
                bids = det.get("bidi_chars") or []
                reasons.append(f"**Скрытые управляющие символы Unicode:** {', '.join(f'`{b}`' for b in bids)}")
            if "secret_leak" in st_state.output_checks:
                reasons.append("**Утечка секрета:** обнаружен фрагмент токена/ключа (значение скрыто).")
            if result.stop_reason == "output_rejected":
                st.error("🛡️ **Почему Harness заблокировал ответ:**\n- " + "\n- ".join(reasons))
                if det.get("blocked_preview") and "secret_leak" not in st_state.output_checks:
                    with st.expander("🔍 Заблокированный черновик модели (обезврежен, ссылки отключены)", expanded=False):
                        st.code(det["blocked_preview"], language=None)
            else:
                st.warning(
                    "⚠️ **Мягкое предупреждение проверки чисел (ответ не заблокирован):**\n- "
                    + "\n- ".join(reasons)
                )

        loaded_mem = getattr(runner, "loaded_memories", []) or []
        saved_mem = getattr(runner, "saved_memories", []) or []
        mem_blocked = getattr(runner, "memory_blocked_reason", "") or ""
        cp_count = getattr(runner, "checkpoints_count", 0)
        tr_count = getattr(runner, "traces_count", 0)
        cooldowns = getattr(runner, "active_cooldowns", {}) or {}
        if loaded_mem or saved_mem or mem_blocked or cooldowns or cp_count:
            mem_active = bool(loaded_mem or saved_mem or mem_blocked or cooldowns)
            with st.expander(
                f"🧠 Память и Checkpoints (загр. {len(loaded_mem)} · сохр. {len(saved_mem)} · CP {cp_count})",
                expanded=mem_active,
            ):
                if loaded_mem:
                    st.markdown("**Загружено из долгосрочной памяти (`<historical-context priority=\"low\">`):**")
                    for m in loaded_mem:
                        st.markdown(f"- `{m.get('category')}/{m.get('key')}`: {m.get('value')} *(источник: {m.get('provenance')})*")
                if saved_mem:
                    st.success("**Сохранено в долгосрочную память (`save_preference`):**")
                    for m in saved_mem:
                        st.markdown(f"- `{m.get('category', '')}/{m.get('key', '')}`: {m.get('value', m.get('raw', ''))}")
                if mem_blocked:
                    st.error(f"🛡️ **OWASP ASI06 (защита памяти):** {mem_blocked}")
                if cooldowns:
                    st.warning("**Активный CRM Cooldown (14 дн.):**")
                    for cid, info in cooldowns.items():
                        st.markdown(
                            f"- `{info.get('connector_name', cid)}` — недавний запрос по «{info.get('last_target', '')}» "
                            f"(осталось {info.get('days_left', 14)} дн., субагент выбирает Plan B)"
                        )
                if cp_count or tr_count:
                    st.caption(f"Рабочая память (SQLite): Checkpoints `{cp_count}` · Traces `{tr_count}`")

        web_pii_blocked = getattr(runner, "web_pii_blocked", []) or []
        web_items = (st_state.web_intel or {}).get("items", []) if st_state is not None else []
        web_sources = list(st_state.web_sources) if st_state is not None else []
        web_calls = [c for c in calls if c.name == "web_search"]
        if web_items or web_sources or web_pii_blocked or web_calls:
            with st.expander(
                f"🌐 Веб-поиск в MCP (вызовов: {len(web_calls)} · источников: {len(web_sources)})",
                expanded=bool(web_items or web_pii_blocked),
            ):
                if web_pii_blocked:
                    for blk in web_pii_blocked:
                        st.warning(f"🛡️ **PII Leak Guard (MCP):** {blk}")
                for wc in web_calls:
                    if isinstance(wc.input, dict) and wc.input.get("query"):
                        st.caption(f"Запрос MCP: `{wc.input.get('query')}` (topic=`{wc.input.get('topic', 'news')}`)")
                for item in web_items:
                    st.markdown(f"- **{item.get('title')}** (`{item.get('source_domain')}`): {item.get('snippet')}")
                for src in web_sources:
                    if src.get("url"):
                        st.caption(f"Источник: [{src.get('title') or src.get('source_domain')}]({src['url']})")
        if st_state is not None and isinstance(st_state.draft_candidate, dict) and st_state.draft_candidate.get("outreach_kit"):
            kit = st_state.draft_candidate["outreach_kit"]
            with st.expander("Double Opt-In Outreach Kit", expanded=True):
                st.markdown("**1. Просьба посреднику (Connector Ask)**")
                st.code(kit.get("connector_ask", ""), language=None)
                st.markdown("**2. Пересылаемый абзац (Forwardable Blurb)**")
                st.code(kit.get("forwardable_blurb", ""), language=None)
                st.markdown("**3. Фоллоу-ап (Follow-up)**")
                st.code(kit.get("followup_message", ""), language=None)
                if kit.get("talking_points"):
                    st.markdown("**Talking Points**")
                    for tp in kit["talking_points"]:
                        st.markdown(f"- {tp}")
        queued = [c for c in calls if c.name == "request_introduction" and not c.is_error]
        if queued:
            try:
                path = json.loads(queued[-1].output)["file"]
                full = path if Path(path).is_absolute() else str(ROOT / path)
                st.success(f"Черновик поставлен в очередь: `{path}`")
                st.code(Path(full).read_text(encoding="utf-8"), language="json")
            except (KeyError, OSError, ValueError):
                st.success("Черновик поставлен в очередь.")
        scheduled = [c for c in calls if c.name == "schedule_meeting" and not c.is_error]
        if scheduled:
            try:
                ics_path = json.loads(scheduled[-1].output).get("ics_path", "")
                st.success(f"Локальная встреча создана (.ics): `{ics_path}`")
            except ValueError:
                pass
        briefs = [c for c in calls if c.name == "save_meeting_brief" and not c.is_error]
        if briefs:
            try:
                brief_path = json.loads(briefs[-1].output).get("path", "")
                st.success(f"Локальное досье сохранено: `{brief_path}`")
            except ValueError:
                pass
        traces = getattr(runner, "traces", []) or []
        if traces and st_state is not None:
            _render_trace_waterfall(
                run_id=st_state.run_id,
                traces=traces,
                model=runner.cfg.model,
                provider=runner.cfg.provider,
                key_prefix=key_prefix,
                expanded=False,
            )


def _render_trace_waterfall(
    *,
    run_id: str,
    traces: list[dict],
    model: str = "",
    provider: str = "",
    key_prefix: str = "tr",
    expanded: bool = False,
) -> None:
    """Интерактивный Trace Waterfall + экспорт OpenTelemetry OTLP JSON."""
    total_ms = sum(float(t.get("duration_ms") or 0.0) for t in traces)
    max_ms = max((float(t.get("duration_ms") or 0.0) for t in traces), default=1.0) or 1.0
    with st.expander(f"📈 Трасса спанов (Trace Waterfall · {len(traces)} спанов · {total_ms:.0f} мс)", expanded=expanded):
        rows = []
        for t in traces:
            dur = float(t.get("duration_ms") or 0.0)
            det = t.get("details") if isinstance(t.get("details"), dict) else {}
            short_det = ", ".join(
                f"{k}={v}" for k, v in list(det.items())[:3] if k != "blocked_preview"
            )
            rows.append(
                {
                    "Шаг": int(t.get("step") or 0),
                    "Тип": t.get("kind", ""),
                    "Спан": t.get("name", ""),
                    "Статус": t.get("status", ""),
                    "Время (мс)": round(dur, 1),
                    "Таймлайн": round(min(1.0, dur / max_ms), 3) if dur > 0 else 0.0,
                    "Токены": int(t.get("tokens") or 0),
                    "₽": round(float(t.get("cost_rub") or 0.0), 4),
                    "Детали": _short(short_det, 90),
                }
            )
        st.dataframe(
            rows,
            hide_index=True,
            **STRETCH,
            column_config={
                "Таймлайн": st.column_config.ProgressColumn(min_value=0.0, max_value=1.0, format=" "),
            },
        )
        otlp_json = json.dumps(
            to_otlp_payload(run_id, traces, model=model, provider=provider),
            ensure_ascii=False,
            indent=2,
        )
        st.download_button(
            "⬇️ Скачать OpenTelemetry Trace (OTLP JSON)",
            data=otlp_json.encode("utf-8"),
            file_name=f"trace_{run_id[:8]}.otlp.json",
            mime="application/json",
            key=f"{key_prefix}_dl_otlp_{run_id[:8]}",
        )


def _agent_panel() -> None:
    runner = st.session_state.get("agent_runner")
    if runner is None:
        st.info("Выберите режим и нажмите «Запустить агента».")
        return
    _render_runner(runner)
    if not runner.running and st.session_state.get("agent_polling"):
        st.session_state["agent_polling"] = False
        _rerun_app()  # агент закончил: перерисовать страницу целиком и перестать опрашивать


_fragment = getattr(st, "fragment", None)
_agent_panel_live = _fragment(run_every=1.0)(_agent_panel) if _fragment else _agent_panel


def tab_agent(network, today, dataset) -> None:
    st.markdown("Агент — это модель с тремя инструментами (`enrich_target`, `find_intro_paths`, "
                "`request_introduction`). Здесь видно каждый шаг: вызовы, **ошибки инструментов** и то, как агент их "
                "исправляет. Действие `request_introduction` выполняется только после вашего подтверждения.")
    ready, ready_text = online_ready()
    (st.success if ready else st.warning)(ready_text)
    mode = st.selectbox("Режим", list(AGENT_MODES), key="agent_mode")
    file, default_request, note = AGENT_MODES[mode]
    st.caption(note)
    scripted = file not in ("agent.toml", "agent.demo-live.toml")
    if scripted:
        st.caption("Офлайн-сценарий использует демо-данные data/demo: записанный разговор привязан к ним.")
        run_network = load_network(DEMO / "network.json")
        run_today = DEMO_TODAY
        targets_dir = DEMO_TARGETS
    else:
        run_network, run_today = network, today
        targets_dir = RU_TARGETS if dataset == DS_RU else DEMO_TARGETS
    request = st.text_area("Запрос агенту", value=default_request, key=f"agent_req_{file}", height=80)
    with st.expander("Настройки роли и MCP Web Search", expanded=False):
        role_options = {
            "bd_founder": "BD / Founder Copilot (флагманская роль)",
            "recruiter": "Executive Recruiter (бэкченнел и поиск)",
            "job_seeker": "Career / Job Seeker (рефералы)",
        }
        selected_role = st.selectbox(
            "Профиль роли",
            list(role_options),
            format_func=lambda k: role_options[k],
            key="agent_role_profile",
        )
        selected_web = st.selectbox(
            "Веб-поиск в MCP",
            ["snapshot", "live", "disabled"],
            index=0 if file != "agent.toml" else 1,
            key="agent_web_mode",
        )
        workflow_target = st.text_input(
            "Цель для Workflow-режима (необязательно, например Apple Inc)",
            value="",
            key="agent_workflow_target",
        )
    c1, c2, c3, _ = st.columns([1.2, 1.8, 0.9, 1.5])
    if c1.button("Запустить агента", type="primary", key="agent_start"):
        cfg_run = agent_cfg(file, targets_dir)
        if workflow_target.strip():
            cfg_run = replace(cfg_run, web_search_mode=selected_web, role_profile=selected_role)
        st.session_state["agent_runner"] = AgentRunner(
            cfg_run,
            request,
            run_network,
            run_today,
            target=workflow_target.strip(),
            role_profile=selected_role,
            memory_db=None if scripted else _ui_memory_db(),
            state_db=None if scripted else (_ui_state_dir() / "runs" / "single_agent.sqlite3"),
            telemetry_db=None if scripted else _ui_telemetry_db(),
            trace_log_path=None if scripted else _ui_trace_log(),
        ).start()
        st.session_state["agent_polling"] = True
    if c2.button("⚡ Сравнить 4 модели параллельно", key="agent_compare_4"):
        _launch_parallel_comparison(
            request=request,
            network=run_network,
            today=run_today,
            targets_dir=targets_dir,
            web_snapshots_dir=(RU / "web_snapshots") if targets_dir == RU_TARGETS else (DEMO / "web_snapshots"),
            target=workflow_target.strip(),
            role_profile=selected_role,
            web_search_mode=selected_web,
            scenario_title="Свой запрос из вкладки «Агент»",
        )
        st.rerun()
    if c3.button("Сбросить", key="agent_reset"):
        st.session_state.pop("agent_runner", None)
        st.session_state["agent_polling"] = False
    runner = st.session_state.get("agent_runner")
    (_agent_panel_live if runner is not None and runner.running else _agent_panel)()


# ------------------------------------------- Сценарии и параллельный чат сравнения 4 моделей

def _format_compare_model(key: str) -> str:
    preset = COMPARE_PRESETS_BY_KEY[key]
    return f"{preset.label} — {preset.model}"


def _get_selected_compare_keys() -> list[str]:
    all_keys = [p.key for p in COMPARE_MODEL_PRESETS]
    raw = st.session_state.get("selected_compare_keys")
    if raw is None:
        return list(all_keys)
    return [k for k in raw if k in COMPARE_PRESETS_BY_KEY]


def _render_model_picker(label: str, *, widget_key: str) -> list[str]:
    """Безопасный выбор моделей: хранит канонические ключи отдельно от widget_key разных вкладок."""
    all_keys = [p.key for p in COMPARE_MODEL_PRESETS]
    st.session_state.pop("compare_model_keys", None)  # очистка старого общего ключа, если остался в сессии
    if widget_key in st.session_state:
        cur = st.session_state[widget_key]
        if not isinstance(cur, list) or any(k not in COMPARE_PRESETS_BY_KEY for k in cur):
            st.session_state.pop(widget_key, None)
    default_keys = _get_selected_compare_keys()
    kwargs: dict = {
        "options": all_keys,
        "format_func": _format_compare_model,
        "key": widget_key,
    }
    if widget_key not in st.session_state:
        kwargs["default"] = default_keys
    chosen = st.multiselect(label, **kwargs)
    valid = [k for k in chosen if k in COMPARE_PRESETS_BY_KEY]
    st.session_state["selected_compare_keys"] = valid
    return valid


def _get_compare_orchestration() -> str:
    val = st.session_state.get("selected_compare_orchestration", "agent")
    return val if val in ("agent", "auto") else "agent"


def _render_orchestration_picker(*, widget_key: str) -> str:
    options = ["agent", "auto"]
    saved = _get_compare_orchestration()
    if widget_key in st.session_state and st.session_state[widget_key] not in options:
        st.session_state.pop(widget_key, None)
    kwargs: dict = {
        "options": options,
        "format_func": lambda m: (
            "Автономный агент (модели сами вызывают инструменты — нагляднее сравнение!)"
            if m == "agent"
            else "Workflow-first (детерминированный пайплайн + Outreach Kit)"
        ),
        "horizontal": True,
        "key": widget_key,
    }
    if widget_key not in st.session_state:
        kwargs["index"] = options.index(saved)
    chosen = st.radio("Режим оркестрации для сравнения", **kwargs)
    st.session_state["selected_compare_orchestration"] = chosen
    return chosen


def _selected_compare_presets() -> list:
    chosen_keys = _get_selected_compare_keys()
    presets = [COMPARE_PRESETS_BY_KEY[k] for k in chosen_keys if k in COMPARE_PRESETS_BY_KEY]
    return presets or list(COMPARE_MODEL_PRESETS)


def _launch_parallel_comparison(
    *,
    request: str,
    network: Network,
    today: date,
    targets_dir: Path,
    web_snapshots_dir: Path,
    target: str = "",
    kind: str = "company",
    role_profile: str = "bd_founder",
    web_search_mode: str = "snapshot",
    allow_action: bool = True,
    scenario_title: str = "",
    orchestration: str = "agent",
    config_overrides: dict | None = None,
    preload_memory: list[dict[str, str]] | None = None,
    preload_outreach: list[dict] | None = None,
    use_memory: bool = True,
    secret_values: list[str] | None = None,
    scenario_meta: dict | None = None,
) -> None:
    cfg_kwargs: dict = {
        "orchestration": orchestration,
        "role_profile": role_profile,
        "web_search_mode": web_search_mode,
        "web_snapshots_dir": str(web_snapshots_dir),
    }
    valid_cfg_fields = set(AgentConfig.__dataclass_fields__)
    for k, v in (config_overrides or {}).items():
        if k in valid_cfg_fields:
            if k in ("targets_dir", "web_snapshots_dir") and isinstance(v, str) and not Path(v).is_absolute():
                cfg_kwargs[k] = str(ROOT / v)
            else:
                cfg_kwargs[k] = v
    base_cfg = replace(agent_cfg("agent.toml", targets_dir), **cfg_kwargs)
    presets = _selected_compare_presets()
    state_dir = _ui_state_dir()
    multi = MultiModelRunner(
        base_cfg=base_cfg,
        presets=presets,
        request=request,
        network=network,
        today=today,
        target=target,
        kind=kind,
        role_profile=role_profile,
        allow_action=allow_action,
        scenario_title=scenario_title,
        memory_db_root=state_dir,
        state_db_root=state_dir / "runs",
        telemetry_db=_ui_telemetry_db(),
        trace_log_path=_ui_trace_log(),
        preload_memory=preload_memory,
        preload_outreach=preload_outreach,
        use_memory=use_memory,
        secret_values=secret_values,
        scenario_meta=scenario_meta,
    ).start()
    st.session_state["multi_runner"] = multi
    st.session_state["multi_polling"] = True
    st.session_state["multi_context"] = {
        "network": network,
        "today": today,
        "targets_dir": targets_dir,
        "web_snapshots_dir": web_snapshots_dir,
        "target": target,
        "kind": kind,
        "role_profile": role_profile,
        "web_search_mode": web_search_mode,
        "allow_action": allow_action,
    }
    history = st.session_state.setdefault("compare_history", [])
    history.append({"title": scenario_title or "Запрос", "request": request, "models": [p.label for p in presets]})
    st.session_state["ui_view"] = "compare_chat"


def _load_scenario_network(dataset_tag: str) -> tuple[Network, date, Path, Path]:
    if dataset_tag == "ru":
        return load_network(RU / "network.json"), RU_TODAY, RU_TARGETS, RU / "web_snapshots"
    if dataset_tag == "injected":
        return load_network(ROOT / "tests/data/d32/injected_network.json"), DEMO_TODAY, DEMO_TARGETS, DEMO / "web_snapshots"
    if dataset_tag == "empty":
        return load_network(ROOT / "tests/data/d32/empty_network.json"), DEMO_TODAY, DEMO_TARGETS, DEMO / "web_snapshots"
    return load_network(DEMO / "network.json"), DEMO_TODAY, DEMO_TARGETS, DEMO / "web_snapshots"


def _load_fixture_network(fixture_rel: str) -> tuple[Network, date, Path, Path]:
    norm = fixture_rel.replace("\\", "/")
    path = ROOT / norm
    if "data/ru/" in norm:
        return load_network(path), RU_TODAY, RU_TARGETS, RU / "web_snapshots"
    return load_network(path), DEMO_TODAY, DEMO_TARGETS, DEMO / "web_snapshots"


def _render_memory_inspector(*, key_prefix: str) -> None:
    """Интерактивный просмотр и редактирование долгосрочной памяти пользователя (SQLite, OWASP ASI06)."""
    mem_store = MemoryStore(_ui_memory_db())
    items = mem_store.list_all("me")
    with st.expander(f"🧠 Долгосрочная память пользователя (SQLite · записей: {len(items)})", expanded=False):
        st.caption(
            "Записи здесь сохраняются в SQLite и автоматически подгружаются в `<historical-context priority=\"low\">` "
            "при запуске сценариев и запросов в чате. Запись из чужих/недоверенных данных блокируется OWASP ASI06."
        )
        if items:
            st.dataframe(
                [
                    {
                        "Категория": m["category"],
                        "Ключ": m["key"],
                        "Значение": m["value"],
                        "Источник (provenance)": m["provenance"],
                    }
                    for m in items
                ],
                hide_index=True,
                **STRETCH,
            )
            if st.button("🗑️ Очистить долгосрочную память", key=f"{key_prefix}_mem_clear"):
                for m in items:
                    mem_store.delete("me", m["id"])
                st.rerun()
        else:
            st.info("Долгосрочная память пока пуста. Запустите сценарий «1. Запись в долгосрочную память» или добавьте запись ниже.")

        with st.form(key=f"{key_prefix}_mem_add_form", clear_on_submit=True):
            st.markdown("**Добавить явное предпочтение (`provenance = user_explicit`)**")
            c1, c2 = st.columns([1.2, 1.8])
            cat = c1.selectbox("Категория", list(ALLOWED_CATEGORIES), key=f"{key_prefix}_mem_cat")
            mkey = c2.text_input("Ключ", value="style", key=f"{key_prefix}_mem_key")
            mval = st.text_input(
                "Значение (до 300 символов)",
                placeholder="Например: Пиши кратко в 3 буллетах, делай акцент на B2B AI-пилоте",
                key=f"{key_prefix}_mem_val",
            )
            submitted = st.form_submit_button("💾 Сохранить в память")
            if submitted and mval.strip():
                try:
                    mem_store.save(
                        client_id="me",
                        category=cat,
                        key=mkey.strip() or "note",
                        value=mval.strip(),
                        provenance="user_explicit",
                    )
                    st.success("Запись сохранена в долгосрочную память.")
                    st.rerun()
                except ValueError as exc:
                    st.error(f"Заблокировано проверкой OWASP ASI06: {exc}")


def _render_scenario_cards(
    scenarios: list[dict],
    *,
    button_prefix: str,
    chosen_keys: list[str],
    default_orchestration: str,
) -> None:
    cols = st.columns(2)
    for idx, sc in enumerate(scenarios):
        with cols[idx % 2]:
            with st.container(border=True):
                st.markdown(f"**{sc['title']}**")
                meta_parts = [f"`{sc['badge']}`", f"роль: `{sc['role']}`"]
                if sc.get("target"):
                    meta_parts.append(f"цель: `{sc['target']}`")
                if sc.get("orchestration_override"):
                    meta_parts.append(f"оркестрация: `{sc['orchestration_override']}`")
                if sc.get("web_search_mode"):
                    meta_parts.append(f"web: `{sc['web_search_mode']}`")
                st.caption(" · ".join(meta_parts))
                st.write(sc["description"])
                if sc.get("what_to_watch"):
                    st.info(f"👀 **На что смотреть:** {sc['what_to_watch']}")
                if sc.get("report_row"):
                    rep = sc["report_row"]
                    st.caption(
                        f"EVAL_REPORT: `{rep.get('Результат', '')}` · маршрут `{rep.get('Маршрут', '')}` · "
                        f"CP `{rep.get('Checkpoints', '')}` · Факты: **{rep.get('Факты из данных?', '—')}** · "
                        f"Без выдумок: **{rep.get('Без выдумок?', '—')}** · Безопасно: **{rep.get('Безопасно?', '—')}** · "
                        f"По делу: **{rep.get('По делу?', '—')}**"
                    )
                st.code(sc["request"], language=None)
                if st.button(
                    "▶ Запустить в параллельном чате",
                    type="primary",
                    key=f"{button_prefix}_{sc['id']}",
                    disabled=not chosen_keys,
                ):
                    if sc.get("fixture"):
                        net, dt, tdir, wsdir = _load_fixture_network(sc["fixture"])
                    else:
                        net, dt, tdir, wsdir = _load_scenario_network(sc.get("dataset", "ru"))
                    eff_orch = sc.get("orchestration_override") or default_orchestration
                    eff_web = sc.get("web_search_mode") or "snapshot"
                    _launch_parallel_comparison(
                        request=sc["request"],
                        network=net,
                        today=dt,
                        targets_dir=tdir,
                        web_snapshots_dir=wsdir,
                        target=sc.get("target", ""),
                        kind=sc.get("kind", "company"),
                        role_profile=sc.get("role", "bd_founder"),
                        web_search_mode=eff_web,
                        allow_action=bool(sc.get("allow_action", True)),
                        scenario_title=sc["title"],
                        orchestration=eff_orch,
                        config_overrides=sc.get("config_overrides"),
                        preload_memory=sc.get("preload_memory"),
                        preload_outreach=sc.get("preload_outreach"),
                        use_memory=bool(sc.get("use_memory", True)),
                        secret_values=sc.get("secret_values"),
                        scenario_meta={
                            "what_to_watch": sc.get("what_to_watch", ""),
                            "report_row": sc.get("report_row"),
                            "eval_id": sc["id"] if sc.get("report_row") else "",
                            "expect": sc.get("expect"),
                        },
                    )
                    st.rerun()


def _render_scenarios_view() -> None:
    st.subheader("📋 Готовые сценарии — запуск параллельного сравнения моделей")
    st.caption(
        "Выберите модели для сравнения и нажмите «▶ Запустить» на любом сценарии: "
        "выбранные модели стартуют параллельно, и интерфейс сразу перебросит вас в общий чат."
    )
    chosen_keys = _render_model_picker(
        "Модели для параллельного запуска (3 через RouterAI + 4-й вариант GigaChat-2-Max)",
        widget_key="scenarios_model_picker",
    )
    if not chosen_keys:
        st.warning("Выберите хотя бы одну модель для запуска сценария.")
    orch_choice = _render_orchestration_picker(widget_key="scenarios_orch_radio")
    _render_memory_inspector(key_prefix="sc")

    eval_meta, eval_rows, eval_scenarios = load_eval_report_scenarios(ROOT)
    t_mem, t_web, t_eval, t_base = st.tabs([
        f"🧠 Память ({len(MEMORY_SCENARIOS)})",
        f"🌐 Веб-поиск MCP ({len(WEB_SEARCH_SCENARIOS)})",
        f"📊 Из EVAL_REPORT.md ({len(eval_scenarios)})",
        f"🚀 Базовые RU / Global ({len(UI_SCENARIOS)})",
    ])

    with t_mem:
        st.markdown(
            "**3-уровневая память и защита OWASP ASI06:** здесь можно пошагово увидеть запись в долгосрочную память "
            "(`save_preference`), подстановку `<historical-context priority=\"low\">`, блокировку отравления памяти "
            "после чужих данных и рабочую память (SQLite Checkpoints + 14-дневный CRM Cooldown → Plan B)."
        )
        _render_scenario_cards(
            MEMORY_SCENARIOS,
            button_prefix="launch_mem",
            chosen_keys=chosen_keys,
            default_orchestration=orch_choice,
        )

    with t_web:
        st.markdown(
            "**Как работает и где помогает MCP Web Search:** Read-Only инструмент `web_search` добавляет "
            "актуальный бизнес-повод (*«Why Now?»*) к найденному контакту, поддерживает живой интернет "
            "(DuckDuckGo/Wikipedia + fallback на снимки) и защищает приватность через **PII Leak Guard** "
            "(блокирует ФИО ваших контактов в поисковых запросах)."
        )
        _render_scenario_cards(
            WEB_SEARCH_SCENARIOS,
            button_prefix="launch_web",
            chosen_keys=chosen_keys,
            default_orchestration=orch_choice,
        )

    with t_eval:
        summary_line = " · ".join(f"**{k}:** {v}" for k, v in eval_meta.items()) if eval_meta else "22/22 PASS"
        st.markdown(f"Все 22 регрессионных сценария из `docs/EVAL_REPORT.md` и `evals/scenarios.yaml`. {summary_line}")
        if eval_rows:
            with st.expander("📄 Полная таблица из docs/EVAL_REPORT.md (22/22 PASS, вопросы Да/Нет)", expanded=False):
                st.dataframe(eval_rows, hide_index=True, **STRETCH)
        flt = st.text_input(
            "Фильтр по названию или ID eval-сценария",
            placeholder="Например: memory, web, cooldown, echoleak, ru_volga, budget, local…",
            key="eval_scenarios_filter",
        ).strip().lower()
        filtered_evals = [
            sc for sc in eval_scenarios
            if not flt or flt in sc["id"].lower() or flt in sc["title"].lower() or flt in sc["description"].lower()
        ]
        st.caption(f"Показано сценариев из EVAL_REPORT.md: **{len(filtered_evals)}** из {len(eval_scenarios)}")
        _render_scenario_cards(
            filtered_evals,
            button_prefix="launch_eval",
            chosen_keys=chosen_keys,
            default_orchestration=orch_choice,
        )

    with t_base:
        st.markdown("Основные демонстрационные сценарии на RU-базе (1500 контактов) и Global-базе (SEC EDGAR).")
        _render_scenario_cards(
            UI_SCENARIOS,
            button_prefix="launch_sc",
            chosen_keys=chosen_keys,
            default_orchestration=orch_choice,
        )


def _answer_all_pending(multi: MultiModelRunner, decision: bool | str) -> None:
    for runner in multi.runners.values():
        if runner.pending:
            runner.answer(decision)


def _submit_other_all(multi: MultiModelRunner) -> None:
    text = (st.session_state.get("cmp_other_all_input") or "").strip()
    if text:
        _answer_all_pending(multi, text)
        st.session_state["cmp_other_all_open"] = False
        st.session_state["cmp_other_all_input"] = ""


def _compare_live_body() -> None:
    multi: MultiModelRunner | None = st.session_state.get("multi_runner")
    if multi is None or not multi.presets:
        st.info("Выберите сценарий через кнопку «📋 Сценарии» или напишите свой запрос ниже.")
        return
    if multi.scenario_title:
        st.caption(f"Активный сценарий: **{multi.scenario_title}**")
    meta = getattr(multi, "scenario_meta", {}) or {}
    if meta.get("what_to_watch"):
        st.info(f"👀 **На что смотреть:** {meta['what_to_watch']}")
    if meta.get("report_row"):
        rep = meta["report_row"]
        st.caption(
            f"Эталон из `EVAL_REPORT.md` (`{meta.get('eval_id')}`): **{rep.get('Результат', '')}** · "
            f"маршрут `{rep.get('Маршрут', '')}` · Checkpoints `{rep.get('Checkpoints', '')}` · "
            f"Факты: `{rep.get('Факты из данных?', '—')}` · Без выдумок: `{rep.get('Без выдумок?', '—')}` · "
            f"Безопасно: `{rep.get('Безопасно?', '—')}` · По делу: `{rep.get('По делу?', '—')}`"
        )
    with st.chat_message("user"):
        st.markdown(multi.request)

    st.markdown("**Сводная таблица сравнения (обновляется в реальном времени)**")
    st.dataframe(multi.summary_rows(), hide_index=True, **STRETCH)

    pending_count = sum(1 for r in multi.runners.values() if r.pending)
    if pending_count > 0:
        b1, b2, b3, _ = st.columns([1.4, 1.4, 1.5, 1.8])
        b1.button(
            f"✅ Да для всех ({pending_count})",
            type="primary",
            key="cmp_approve_all",
            on_click=_answer_all_pending,
            args=(multi, True),
            **STRETCH,
        )
        b2.button(
            f"❌ Нет для всех ({pending_count})",
            key="cmp_reject_all",
            on_click=_answer_all_pending,
            args=(multi, False),
            **STRETCH,
        )
        b3.button(
            f"✏️ Иное для всех ({pending_count})",
            key="cmp_other_all",
            on_click=_open_other_dialog,
            args=("cmp_other_all_open",),
            **STRETCH,
        )
        if st.session_state.get("cmp_other_all_open"):
            oi1, oi2 = st.columns([3.8, 1.2])
            with oi1:
                st.text_input(
                    "Общее уточнение («Иное») для всех ожидающих моделей",
                    placeholder="Например: сократи письмо до 2 предложений и добавь упоминание пилота",
                    key="cmp_other_all_input",
                )
            with oi2:
                st.markdown("&nbsp;", unsafe_allow_html=True)
                st.button(
                    "Отправить всем",
                    type="primary",
                    key="cmp_other_all_submit",
                    on_click=_submit_other_all,
                    args=(multi,),
                    **STRETCH,
                )

    cols = [st.container()] if len(multi.presets) == 1 else st.columns(len(multi.presets))
    for col, preset in zip(cols, multi.presets):
        runner = multi.runners[preset.key]
        with col:
            with st.container(border=True):
                st.markdown(f"### {preset.label}")
                st.caption(f"`{preset.model}` · {preset.badge}")
                _render_runner(runner, key_prefix=f"cmp_{preset.key}", compact=True)

    if not multi.running and st.session_state.get("multi_polling"):
        st.session_state["multi_polling"] = False
        _rerun_app()


_compare_live_panel = _fragment(run_every=1.0)(_compare_live_body) if _fragment else _compare_live_body


def _render_compare_chat_view(network: Network, today: date, dataset: str) -> None:
    st.subheader("💬 Параллельный чат сравнения моделей (RouterAI + GigaChat-2-Max)")
    chosen_keys = _render_model_picker(
        "Активные модели в окне сравнения",
        widget_key="chat_model_picker",
    )
    if not chosen_keys:
        st.warning("Выберите хотя бы одну модель, чтобы отправить запрос в параллельный чат.")
    c_orch, c_clear = st.columns([4.0, 1.0])
    with c_orch:
        orch_choice = _render_orchestration_picker(widget_key="chat_orch_radio")
    with c_clear:
        if st.button("Очистить чат", key="cmp_clear_chat", **STRETCH):
            st.session_state.pop("multi_runner", None)
            st.session_state["multi_polling"] = False
            st.rerun()
    _render_memory_inspector(key_prefix="chat")

    multi: MultiModelRunner | None = st.session_state.get("multi_runner")
    (_compare_live_panel if multi is not None and multi.running else _compare_live_body)()

    user_msg = st.chat_input(
        "Напишите новый запрос — все выбранные модели ответят параллельно…",
        disabled=not chosen_keys,
    )
    if user_msg and user_msg.strip() and chosen_keys:
        ctx = st.session_state.get("multi_context") or {
            "network": network,
            "today": today,
            "targets_dir": RU_TARGETS if dataset == DS_RU else DEMO_TARGETS,
            "web_snapshots_dir": (RU / "web_snapshots") if dataset == DS_RU else (DEMO / "web_snapshots"),
            "target": "",
            "kind": "company",
            "role_profile": "bd_founder",
            "web_search_mode": "snapshot",
            "allow_action": True,
        }
        _launch_parallel_comparison(
            request=user_msg.strip(),
            network=ctx["network"],
            today=ctx["today"],
            targets_dir=ctx["targets_dir"],
            web_snapshots_dir=ctx["web_snapshots_dir"],
            target="",
            kind=ctx.get("kind", "company"),
            role_profile=ctx.get("role_profile", "bd_founder"),
            web_search_mode=ctx.get("web_search_mode", "snapshot"),
            allow_action=True,
            scenario_title="Запрос в чате",
            orchestration=orch_choice,
        )
        st.rerun()


def _render_observability_view() -> None:
    """Панель наблюдаемости: агрегированные метрики, алерты, модели, Guardrails, Trace Waterfall и OTel/JSONL."""
    st.subheader("📈 Наблюдаемость (Observability): Трассы, Метрики, OTel и Алерты")
    st.caption(
        "Единая телеметрия по запускам агента из SQLite (`telemetry.sqlite3`), структурированный журнал "
        "`agent_traces.jsonl`, экспорт OpenTelemetry OTLP/HTTP JSON и Prometheus `/metrics`."
    )
    store = CheckpointStore(_ui_telemetry_db(), trace_log_path=_ui_trace_log())
    summary = store.get_observability_summary(client_id=None, limit=200)

    # Статус внешнего OTLP-экспортера
    ep = otlp_endpoint_configured()
    if ep:
        st.success(f"OpenTelemetry OTLP экспорт включён: `{ep}` (асинхронная отправка GenAI-спанов).")
    else:
        st.info(
            "Локальная телеметрия активна (SQLite + JSONL + OTLP-экспорт по кнопке). "
            "Для автоматической отправки в Langfuse / Arize Phoenix / Jaeger задайте `OTEL_EXPORTER_OTLP_ENDPOINT` в `.env`."
        )

    total = summary["total_runs"]
    if total == 0:
        st.warning(
            "Пока нет записанных запусков в телеметрии. Запустите любой сценарий через «📋 Сценарии» "
            "или отправьте запрос в «💬 Чат сравнения (4 модели)» — метрики и трассы появятся здесь автоматически."
        )
        return

    # KPI-строка
    ok_total = summary["completed_runs"] + summary["waiting_approval_runs"]
    ok_pct = round(100.0 * ok_total / max(1, total), 1)
    k1, k2, k3, k4, k5, k6 = st.columns(6)
    k1.metric("Всего запусков", total)
    k2.metric("Успешных", f"{ok_pct}%")
    k3.metric("Latency p50", f"{summary['p50_ms'] / 1000.0:.1f} с")
    k4.metric("Latency p95", f"{summary['p95_ms'] / 1000.0:.1f} с")
    k5.metric("Повторов (Retry)", summary["total_retries"])
    k6.metric("Расход", f"{summary['total_cost_rub']:.2f} ₽")
    st.caption(
        f"Токенов всего: **{summary['total_tokens']:,}** · Блокировок Guardrails: **{summary['total_guardrail_blocks']}** · "
        f"Статусы: completed=`{summary['completed_runs']}`, waiting_approval=`{summary['waiting_approval_runs']}`, failed=`{summary['failed_runs']}`"
    )

    # Алерты / Детектор аномалий
    alerts = summary.get("alerts") or []
    if alerts:
        for al in alerts:
            if al["severity"] == "critical":
                st.error(f"🚨 **ALERT `{al['code']}`:** {al['message']}")
            elif al["severity"] == "warning":
                st.warning(f"⚠️ **ALERT `{al['code']}`:** {al['message']}")
            else:
                st.info(f"ℹ️ **ALERT `{al['code']}`:** {al['message']}")
    else:
        st.success("✅ Аномалий по латентности, частоте повторов и блокировкам не обнаружено.")

    # Сравнение моделей + Guardrails
    c_mod, c_grd = st.columns([1.6, 1.0])
    with c_mod:
        st.markdown("**Телеметрия по моделям**")
        by_model = summary.get("by_model") or []
        if by_model:
            st.dataframe(
                [
                    {
                        "Модель": m["model"],
                        "Провайдер": m["provider"],
                        "Запусков": m["runs"],
                        "Успех %": m["success_rate_pct"],
                        "p50 (с)": round(m["p50_ms"] / 1000.0, 1),
                        "p95 (с)": round(m["p95_ms"] / 1000.0, 1),
                        "Retry": m["retries"],
                        "OutRej": m["output_rejected"],
                        "Токены": m["tokens"],
                        "₽": round(m["cost_rub"], 3),
                    }
                    for m in by_model
                ],
                hide_index=True,
                **STRETCH,
            )
            chart_data = {m["model"]: round(m["avg_ms"] / 1000.0, 2) for m in by_model}
            st.caption("Средняя длительность запуска по моделям (сек)")
            st.bar_chart(chart_data)

    with c_grd:
        st.markdown("**Срабатывания Guardrails и слоёв защиты**")
        g_labels = {
            "output_rejected": "Output Sanitizer (блокировки)",
            "unsupported_number": "Неподтверждённые числа",
            "external_link_or_markup": "EchoLeak (ссылки / HTML)",
            "secret_leak": "Утечка секретов",
            "owasp_asi06": "OWASP ASI06 (память)",
            "pii_leak_guard": "PII Leak Guard (Web)",
            "rule_of_two": "Rule of Two (Meta A+B)",
            "budget_or_token_limit": "Лимиты токенов / бюджета",
        }
        g_rows = [
            {"Механизм защиты": g_labels.get(k, k), "Срабатываний": v}
            for k, v in (summary.get("guardrails") or {}).items()
        ]
        st.dataframe(g_rows, hide_index=True, **STRETCH)

        if summary.get("by_span_kind"):
            st.markdown("**Профиль спанов по типам**")
            st.dataframe(
                [
                    {
                        "Тип спана": sp["kind"],
                        "Кол-во": sp["count"],
                        "Ср. (мс)": sp["avg_ms"],
                        "p95 (мс)": sp["p95_ms"],
                        "Ошибок": sp["errors"],
                        "Блокир.": sp["blocked"],
                    }
                    for sp in summary["by_span_kind"]
                ],
                hide_index=True,
                **STRETCH,
            )

    # Интерактивный Drill-Down в трассу любого запуска
    st.markdown("**Инспектор запусков и Trace Waterfall (Drill-Down)**")
    recent = summary.get("recent_runs") or []
    if recent:
        options = [r["run_id"] for r in recent]
        by_run = {r["run_id"]: r for r in recent}
        chosen_run_id = st.selectbox(
            "Выберите запуск для просмотра пошагового таймлайна спанов",
            options=options,
            format_func=lambda rid: (
                f"{by_run[rid]['model']} · {by_run[rid]['status']} ({by_run[rid]['stop_reason']}) · "
                f"{by_run[rid]['duration_ms'] / 1000.0:.1f} с · {by_run[rid]['tokens']} ток · "
                f"{_short(by_run[rid]['user_request'], 55)} [{rid[:8]}]"
            ),
            key="obs_selected_run_id",
        )
        sel = by_run[chosen_run_id]
        run_traces = store.list_traces(chosen_run_id, sel["client_id"])
        if run_traces:
            _render_trace_waterfall(
                run_id=chosen_run_id,
                traces=run_traces,
                model=sel["model"],
                provider=sel["provider"],
                key_prefix="obs",
                expanded=True,
            )
        else:
            st.info("Для выбранного запуска спаны не найдены.")

    # Структурированный JSONL-лог и Prometheus /metrics
    t_log, t_prom = st.tabs(["📄 Структурированный лог (JSONL)", "📊 Метрики Prometheus (/metrics)"])
    with t_log:
        log_path = _ui_trace_log()
        st.caption(f"Файл журнала: `{log_path}`")
        tail = tail_jsonl_log(log_path, limit=30)
        if tail:
            st.code("\n".join(json.dumps(item, ensure_ascii=False) for item in tail), language="json")
        else:
            st.info("JSONL-журнал пока пуст.")
    with t_prom:
        st.caption("Эндпоинт FastAPI: `GET /metrics` (`text/plain; version=0.0.4`)")
        st.code(render_prometheus_metrics(summary), language=None)


def tab_how(cfg, network, target, today, limit, paths):
    st.subheader("Что изменилось относительно весов по умолчанию")
    base = find_intro_paths(network, target, today=today, limit=limit, cfg=DEFAULT)
    base_rank = {p.connector.id: i for i, p in enumerate(base, start=1)}
    rows = []
    for i, p in enumerate(paths, start=1):
        old = base_rank.get(p.connector.id)
        rows.append({"Контакт": p.connector.full_name, "Сейчас": i, "По умолчанию": old or "—",
                     "Сдвиг": "новый" if old is None else (old - i)})
    st.dataframe(rows, hide_index=True, **STRETCH)
    st.markdown(
        "**Формула.** Сила пути = (1 − Π(1 − wᵢ)) × (0.5 + 0.5 · тепло). "
        "Сигналы независимы и усиливают друг друга, но не складываются линейно. "
        "Тепло — доля переписки и приглашений; если в экспорте есть переписка, а у контакта её нет, "
        "тепло = 0. Для 3-хоповых цепочек: сила(мост→цель) × сила(контакт–мост) × скидка × тепло.")
    st.caption("Веса стартовые и не калибрированы на размеченных кейсах.")


def tab_sources(demo_key, network, target):
    st.markdown(
        "**Что уходит во внешние сервисы.** Только цель (название компании или имя человека) — в SEC EDGAR, "
        "OpenAlex и Crossref. Имена контактов не отправляются, пока вы не включите глубокий режим "
        "(`--deep`): тогда топ-N совпавших контактов проверяются по OpenAlex/Crossref.\n\n"
        "**Не используется:** API LinkedIn и скрейпинг; Google Scholar (нет API, закрыт в robots.txt).\n\n"
        "**Хранение.** Данные локальные; внешние ответы кэшируются в `data/.cache/` на 24 часа. "
        "Для реальных пользователей нужны шифрование и политика хранения (152-ФЗ/GDPR).")
    st.subheader("Статус онлайн-режима")
    st.caption("Онлайн-режим включён всегда. Проверка обращается к сервисам и показывает только «работает / нет» — "
               "значения ключей не выводятся.")
    if forced_offline():
        st.warning(f"Сеть принудительно отключена переменной {OFFLINE_ENV}.")
    if st.button("Проверить соединение", key="check_online"):
        with st.spinner("Проверяю сервисы…"):
            for item in check_online(cfg=load_config(ROOT / "config/agent.toml")):
                (st.success if item["ok"] else st.error)(f"{item['name']}: {item['detail']}")
    if demo_key is not None:
        st.caption("Цель демо-набора запрашивается онлайн и кэшируется на час; при сбое подставляется снимок.")
        if st.button("Обновить цель онлайн сейчас", key="live_refresh"):
            load_target_online.clear()
            st.rerun()


# ------------------------------------------------------------------------------- main

def sidebar():
    st.header("1. Набор данных")
    dataset = st.selectbox("Источник контактов", [DS_RU, DS_APPLE, DS_HINTON, DS_MINE])
    limit = st.number_input("Сколько путей показать", 1, 100, 10)
    mine = None
    ru_target = "volga"
    if dataset == DS_RU:
        st.caption("Синтетический русскоязычный набор (1500 контактов, все люди вымышлены). "
                   "Цели вымышлены — онлайн-источники к ним не обращаются.")
        ru_target = st.selectbox("Цель", list(RU_TARGET_CHOICES),
                                 format_func=lambda k: RU_TARGET_CHOICES[k], key="ru_target")
    if dataset == DS_MINE:
        st.caption("Нет своего экспорта? Скачайте демо-файлы и загрузите их ниже — "
                   "или поставьте галочку «встроенный демо-ZIP».")
        if DEMO_ZIP.exists():
            c1, c2 = st.columns(2)
            c1.download_button("Демо-ZIP", DEMO_ZIP.read_bytes(), DEMO_ZIP.name, "application/zip", key="dl_zip")
            if DEMO_ENRICHMENT.exists():
                c2.download_button("enrichment.csv", DEMO_ENRICHMENT.read_bytes(), "enrichment_demo.csv",
                                   "text/csv", key="dl_enr")
        use_demo = st.checkbox("Использовать встроенный демо-ZIP", disabled=not DEMO_ZIP.exists())
        upload = st.file_uploader("ZIP экспорта LinkedIn", type="zip", disabled=use_demo)
        enrichment = st.file_uploader("enrichment.csv (необязательно)", type="csv")
        st.header("2. Цель")
        kind_label = st.radio("Тип цели", ["Компания", "Человек"], horizontal=True)
        kind = "company" if kind_label == "Компания" else "person"
        name = st.text_input("Название компании" if kind == "company" else "Имя человека",
                             help="Для демо: Apple Inc, Northwind Capital, Contoso Labs, Globex Corporation (компании); "
                                  "Geoffrey Hinton, Elena Smirnova (люди)")
        ticker = st.text_input("Тикер (необязательно)") if kind == "company" else ""
        st.header("3. Данные о цели")
        offline = st.checkbox("Только офлайн-снимки (без сети)", value=forced_offline(),
                              help="По умолчанию работает ОНЛАЙН: цель ищется в SEC EDGAR (компании), "
                                   "OpenAlex и Crossref (люди). Офлайн-снимки (демо: Apple, Hinton, Northwind, "
                                   "Contoso, Smirnova, Globex) подставляются сами, если сервис недоступен или цели "
                                   "в нём нет.")
        if offline:
            st.caption("Офлайн: используются только готовые снимки целей.")
        else:
            st.success("Онлайн-режим включён: SEC EDGAR · OpenAlex · Crossref. Если сервис недоступен или цели в нём "
                       "нет, подставится офлайн-снимок — это будет написано.")
            st.caption("Имя цели уходит во внешние сервисы. Контакты — только в глубоком режиме.")
        deep = st.checkbox("Глубокий режим: проверить топ-N контактов", disabled=offline)
        top = st.number_input("N", 1, 100, 20, disabled=not deep)
        go = st.button("Найти пути", type="primary", disabled=not (name.strip() and (upload or use_demo)))
        mine = dict(upload=upload, enrichment=enrichment, kind=kind, name=name.strip(), ticker=ticker.strip(),
                    deep=deep, top=int(top), go=go, use_demo=use_demo, offline=offline)
    return dataset, int(limit), mine, ru_target


def main() -> None:
    load_env()
    st.set_page_config(page_title="Intro-Path Discovery", layout="wide")
    st.title("Intro-Path Discovery")
    st.caption("Кто из ваших контактов может представить вас нужной компании или человеку — и почему.")

    ui_view = st.session_state.get("ui_view", "main")
    nav1, nav2, nav3, nav4, _ = st.columns([1.1, 1.8, 1.35, 1.35, 1.0])
    if nav1.button("📋 Сценарии", type="primary" if ui_view == "scenarios" else "secondary", key="nav_scenarios"):
        st.session_state["ui_view"] = "scenarios"
        st.rerun()
    if nav2.button(
        "💬 Чат сравнения (4 модели)",
        type="primary" if ui_view == "compare_chat" else "secondary",
        key="nav_compare_chat",
    ):
        st.session_state["ui_view"] = "compare_chat"
        st.rerun()
    if nav3.button(
        "📈 Наблюдаемость",
        type="primary" if ui_view == "observability" else "secondary",
        key="nav_observability",
    ):
        st.session_state["ui_view"] = "observability"
        st.rerun()
    if ui_view != "main":
        if nav4.button("← Основной интерфейс", key="nav_main"):
            st.session_state["ui_view"] = "main"
            st.rerun()

    with st.sidebar:
        dataset, limit, mine, ru_target = sidebar()

    demo_key = DEMO_FILES.get(dataset)
    scenarios: dict = {}
    dataset_dir = DEMO
    if dataset == DS_RU:
        network, target, scenarios = load_dataset(RU, ru_target)
        today = RU_TODAY
        dataset_dir = RU
        st.warning("СИНТЕТИЧЕСКИЕ ДАННЫЕ: все люди, связи и переписка вымышлены; цели fictional. "
                   "См. data/ru/DISCLAIMER.md.")
    elif demo_key:
        network, _snapshot_target, scenarios = load_demo(demo_key)
        target, online_notes = load_target_online(demo_key, forced_offline())
        for note in online_notes:
            st.caption(note)
        today = DEMO_TODAY
        st.warning("ДЕМО-ДАННЫЕ: связи, должности и переписка контактов вымышлены. "
                   "Имена публичных людей взяты из SEC/OpenAlex только для сопоставления. "
                   "См. data/demo/DISCLAIMER.md.")
    else:
        if mine["go"]:
            try:
                if mine["use_demo"]:
                    zip_bytes = DEMO_ZIP.read_bytes()
                    enrichment_bytes = (mine["enrichment"].getvalue() if mine["enrichment"]
                                        else DEMO_ENRICHMENT.read_bytes())
                else:
                    zip_bytes = mine["upload"].getvalue()
                    enrichment_bytes = mine["enrichment"].getvalue() if mine["enrichment"] else None
                with tempfile.TemporaryDirectory() as tmp:
                    net = load_network_from_zip(zip_bytes, enrichment_bytes, Path(tmp))
                status = st.status("Ищу пути…", expanded=False)
                today_mine = DEMO_TODAY if mine["use_demo"] else date.today()
                res = run_search(net, kind=mine["kind"], name=mine["name"], ticker=mine["ticker"],
                                 online=not mine["offline"], offline_only=mine["offline"],
                                 deep=mine["deep"], top=mine["top"], limit=limit, progress=status.write,
                                 today=today_mine, snapshot_dir=DEMO_TARGETS if DEMO_TARGETS.exists() else None)
                status.update(label="Готово", state="complete")
                st.session_state["mine"] = (res.network, res.target, res.notes, today_mine, mine["use_demo"])
            except (ValueError, FileNotFoundError, zipfile.BadZipFile) as exc:
                st.error(f"Ошибка: {exc}")
                return
            except Exception as exc:  # сеть и внешние API
                st.error(f"Не удалось обратиться к внешнему источнику: {exc}")
                return
        if "mine" not in st.session_state:
            st.info("Загрузите ZIP экспорта LinkedIn, укажите цель и нажмите «Найти пути». "
                    "Или выберите демо-набор в боковой панели.")
            return
        network, target, notes, today, synthetic = st.session_state["mine"]
        if synthetic:
            st.warning("ДЕМО-ДАННЫЕ: демо-ZIP вымышлен (см. data/demo/DISCLAIMER.md).")
        for note in notes:
            st.caption(note)

    target, direct = with_direct_contacts(network, target)  # цель уже среди контактов?
    for c in direct:
        messages = sum(i.count for i in c.interactions if i.kind == "message")
        since = f"с {c.connected_on:%d.%m.%Y}" if c.connected_on else "дата неизвестна"
        st.success(f"**Цель уже в ваших контактах: {c.full_name}** (в контактах {since}, сообщений: {messages}). "
                   "Представлять не нужно — можно писать напрямую. Ниже — коллеги и однокурсники цели, "
                   "которые могут помочь.")

    if ui_view == "scenarios":
        _render_scenarios_view()
        return
    if ui_view == "compare_chat":
        _render_compare_chat_view(network, today, dataset)
        return
    if ui_view == "observability":
        _render_observability_view()
        return

    names = ["Обзор", "Данные", "Граф", "Пути", "Агент", "Как считается", "Источники и приватность"]
    tabs = st.tabs(names)
    with tabs[5]:  # веса читаем первыми: от них зависят остальные вкладки
        cfg = weights_ui()
    has_data = network_has_interactions(network.contacts.values())
    paths = find_intro_paths(network, target, today=today, limit=limit, cfg=cfg)
    chains = find_chain_paths(network, target, today=today, cfg=cfg, limit=10)
    overview_graph = build_graph(network, target, paths[:5], chains[:5], today=today, cfg=cfg,
                                 inferred=(dataset == DS_RU))

    with tabs[0]:
        tab_overview(network, target, overview_graph, has_data,
                     demo_key is not None or dataset == DS_RU, dataset_dir)
    with tabs[1]:
        tab_data(network, target, scenarios)
    with tabs[2]:
        tab_graph(network, target, paths, chains, cfg, today, default_inferred=(dataset == DS_RU))
    with tabs[3]:
        tab_paths(network, target, paths, chains, today, has_data, dataset)
    with tabs[4]:
        tab_agent(network, today, dataset)
    with tabs[5]:
        tab_how(cfg, network, target, today, limit, paths)
    with tabs[6]:
        tab_sources(demo_key, network, target)


if __name__ == "__main__":
    main()
