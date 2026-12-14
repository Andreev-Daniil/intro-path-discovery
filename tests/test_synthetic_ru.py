"""Тесты RU-профиля синтетики: детерминизм, импорт, сценарии и задокументированные пробелы.

Зеркало test_synthetic.py для набора data/ru. Пробелы entity resolution (алиасы,
транслитерация) проверяются как ТЕКУЩЕЕ поведение: после починки матчинга эти тесты
нужно будет перевернуть (см. docs/audit-decomposition.html, §4).
"""

import json
from datetime import date
from pathlib import Path

import pytest

from intro_paths.graph import build_graph, find_chain_paths, graph_stats
from intro_paths.network import build_network
from intro_paths.paths import find_intro_paths
from intro_paths.store import load_network, load_target
from intro_paths.synthetic import RU_TODAY, generate

RU = Path(__file__).resolve().parents[1] / "data" / "ru"
SCENARIOS = json.loads((RU / "scenarios.json").read_text(encoding="utf-8"))
RU_CONTACTS = len(SCENARIOS)


@pytest.fixture(scope="module")
def net():
    return load_network(RU / "network.json")


def _target(key):
    return load_target(RU / "targets" / f"{key}.json")


def ranked(net, target):
    return {p.connector.id: p for p in find_intro_paths(net, target, today=RU_TODAY, limit=3000)}


def signal(path, code):
    return next(s for s in path.signals if s.code == code)


def test_generation_is_deterministic_and_matches_committed(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    generate(a, seed=7, profile="ru")
    generate(b, seed=7, profile="ru")
    files = sorted(p.relative_to(a) for p in a.rglob("*") if p.is_file())
    assert files and files == sorted(p.relative_to(b) for p in b.rglob("*") if p.is_file())
    for rel in files:
        assert (a / rel).read_bytes() == (b / rel).read_bytes(), rel
        committed = RU / rel  # закоммиченный набор не должен отставать от генератора
        assert committed.exists() and committed.read_bytes() == (a / rel).read_bytes(), rel


def test_different_seed_changes_filler_only(tmp_path):
    generate(tmp_path, seed=8, profile="ru")
    other = load_network(tmp_path / "network.json")
    assert other.contacts["ru-marina-kovalenko"].full_name == "Марина Коваленко"
    assert (tmp_path / "export" / "Connections.csv").read_bytes() != (RU / "export" / "Connections.csv").read_bytes()


def test_contacts_parameter_scales_fillers(tmp_path):
    generate(tmp_path, seed=7, profile="ru", contacts=300)
    small = load_network(tmp_path / "network.json")
    assert len(small.contacts) == 300
    assert "ru-marina-kovalenko" in small.contacts  # сценарные контакты сохраняются


def test_export_goes_through_regular_import():
    network = build_network(RU / "export", RU / "enrichment.csv")
    assert len(network.contacts) == RU_CONTACTS >= 1000
    assert network.owner.full_name == "Алексей Демо"
    assert any(c.interactions for c in network.contacts.values())
    assert all(c.profile_url.startswith("https://www.linkedin.com/in/ru-") for c in network.contacts.values())
    assert "вымышлены" in (RU / "DISCLAIMER.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("scenario", json.loads((RU / "demo_scenarios.json").read_text(encoding="utf-8")),
                         ids=lambda s: s["id"])
def test_scenario_table_matches_what_the_engine_returns(net, scenario):
    paths = list(ranked(net, _target(scenario["id"])).values())
    paths.sort(key=lambda p: (-p.strength, p.connector.full_name))
    if "found" in scenario:
        assert len(paths) == scenario["found"]
        return
    best = paths[0]
    assert best.connector.full_name == scenario["top"], [p.connector.full_name for p in paths[:3]]
    codes = {s.code for s in best.signals}
    assert set(scenario["codes"]) <= codes, (best.connector.full_name, codes)


def test_insider_corroborated_beats_homonym_name_only(net):
    paths = ranked(net, _target("volga"))
    corroborated = signal(paths["ru-irina-belova-2"], "insider_director")
    name_only = signal(paths["ru-irina-belova"], "insider_director")
    assert corroborated.weight == 0.9 and "подтверждено" in corroborated.detail
    assert name_only.weight == 0.45 and "только имя" in name_only.detail
    assert paths["ru-irina-belova-2"].strength > paths["ru-irina-belova"].strength


def test_top_volga_is_warm_insider(net):
    paths = ranked(net, _target("volga"))
    marina = paths["ru-marina-kovalenko"]
    assert signal(marina, "insider_officer").weight == 0.7
    assert signal(marina, "same_employer").weight == 0.6
    assert marina.strength == round(0.88 * 1.0, 4)
    top = [p.connector.id for p in find_intro_paths(net, _target("volga"), today=RU_TODAY, limit=1)]
    assert top == ["ru-marina-kovalenko"]


def test_cold_contact_is_penalised(net):
    paths = ranked(net, _target("volga"))
    cold = paths["ru-semen-aldashin"]
    assert not [i for i in net.contacts["ru-semen-aldashin"].interactions if i.kind == "message"]
    assert cold.strength < paths["ru-dmitrii-sokolov"].strength
    assert cold.strength == round(0.6 * (0.5 + 0.5 * 0.09), 4)


def test_board_member_is_strongest(net):
    paths = ranked(net, _target("techno"))
    assert signal(paths["ru-roman-melnikov"], "same_board").weight == 0.9
    assert paths["ru-roman-melnikov"].strength == 0.9
    assert signal(paths["ru-anna-brodskaia"], "same_board").weight == 0.9  # бывший член совета


def test_coauthor_confirmed_vs_name_only(net):
    paths = ranked(net, _target("sokolova"))
    orlova = signal(paths["ru-anna-orlova"], "coauthor")
    brandt = signal(paths["ru-leonid-brandt"], "coauthor")
    assert "подтверждено" in orlova.detail and orlova.weight == 0.6
    assert "только имя" in brandt.detail and brandt.weight == 0.25
    assert paths["ru-anna-orlova"].strength > paths["ru-leonid-brandt"].strength
    assert signal(paths["ru-viktor-galeev"], "coauthor").weight == 0.6  # подтверждено общими работами


def test_legal_form_alias_matches(net):
    paths = ranked(net, _target("volga"))
    legalov = paths["ru-petr-legalov"]
    assert signal(legalov, "same_employer").weight == 0.6  # «ПАО Волга-Банк» → «волга банк»


# --- Задокументированные пробелы entity resolution (текущее поведение) ---

def test_known_gap_org_alias_not_matched(net):
    paths = ranked(net, _target("volga"))
    assert "ru-alisa-sinonomova" not in paths  # «Волгабанк» ≠ «Волга-Банк»


def test_known_gap_translit_and_school_alias_not_matched(net):
    paths = ranked(net, _target("sokolova"))
    assert "ru-anna-orlova-2" not in paths  # «Anna Orlova» + «HSE University» не совпадают


def test_known_gap_translit_profiles_not_merged(net):
    assert net.contacts["ru-ivan-petrov"].full_name == "Иван Петров"
    assert net.contacts["ru-ivan-petrov-2"].full_name == "Ivan Petrov"  # два разных контакта


def test_graph_and_chains_for_volga(net):
    target = _target("volga")
    paths = find_intro_paths(net, target, today=RU_TODAY, limit=5)
    chains = find_chain_paths(net, target, today=RU_TODAY, limit=5)
    g = build_graph(net, target, paths, chains, today=RU_TODAY)
    stats = graph_stats(g)
    assert stats["nodes_by_type"]["contact"] == RU_CONTACTS
    assert chains and chains[0].strength > 0


def test_graph_is_realistic_community_structure(net):
    """Граф калиброван под реальные графы (SNAP com-DBLP / ca-GrQc / email-Eu-core):
    сообщества, кластеризация ~0.5-0.6, small-world, а не звезда из гигантских хабов."""
    from collections import defaultdict, deque

    g = build_graph(net, _target("volga"), today=RU_TODAY, inferred=True)
    adj = defaultdict(set)
    for e in g.edges:
        if e.kind in ("colleague", "classmate") and e.src.startswith("c:") and e.dst.startswith("c:"):
            adj[e.src].add(e.dst)
            adj[e.dst].add(e.src)
    contacts = [n for n in g.nodes if g.nodes[n].type == "contact"]
    with_edges = [n for n in contacts if adj[n]]
    assert len(with_edges) >= 1200  # почти все контакты в связной структуре
    assert sum(len(adj[n]) for n in contacts) // 2 >= 5000  # много рёбер контакт↔контакт
    avg_deg = sum(len(adj[n]) for n in with_edges) / len(with_edges)
    assert avg_deg >= 8  # не звезда (степень 1-4)

    # одна гигантская компонента (small-world)
    seen, comps = set(), []
    for n in with_edges:
        if n in seen:
            continue
        q, c = deque([n]), 0
        seen.add(n)
        while q:
            x = q.popleft()
            c += 1
            for y in adj[x]:
                if y not in seen:
                    seen.add(y)
                    q.append(y)
        comps.append(c)
    assert max(comps) / len(with_edges) >= 0.9

    # локальная кластеризация в диапазоне реальных графов соавторства/соцсетей
    clust = []
    for n in with_edges:
        nb = adj[n]
        k = len(nb)
        if k < 2:
            continue
        links = sum(1 for a in nb for b in adj[a] if b in nb and a < b)
        clust.append(2 * links / (k * (k - 1)))
    avg_clust = sum(clust) / len(clust)
    assert 0.4 < avg_clust < 0.85, avg_clust

    # много небольших организаций-сообществ, а не 22 гигантских хаба
    orgs = {n for n in g.nodes if g.nodes[n].type == "org"}
    assert len(orgs) >= 50


def test_load_mode_smoke(tmp_path):
    generate(tmp_path, seed=7, profile="ru", contacts=3000)
    network = build_network(tmp_path / "export", tmp_path / "enrichment.csv")
    assert len(network.contacts) == 3000
    paths = find_intro_paths(network, _target("volga"), today=RU_TODAY, limit=10)
    assert 0 < len(paths) <= 10
