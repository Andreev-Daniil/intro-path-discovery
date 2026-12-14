"""Демо-экспорт LinkedIn, согласованный с публичными данными SEC EDGAR и OpenAlex.

ВСЁ, ЧТО СВЯЗАНО С ЛЮДЬМИ В ЭТОМ НАБОРЕ, ВЫМЫШЛЕНО. Имена публичных людей (директоры Apple,
соавторы Джеффри Хинтона) взяты из открытых снимков только затем, чтобы сопоставление с
живыми данными срабатывало. Должности, связи, переписка, даты — генерируются и не
отражают реальность. URL профилей — `/in/demo-…`, настоящих профилей по ним нет.

Генератор детерминирован: один и тот же seed и снимки дают одинаковые файлы.
"""

from __future__ import annotations

import csv
import json
import random
import re
import zipfile
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

from .models import Affiliation, Coauthor, Insider, Period, Target, Work
from .names import is_same_person
from .network import build_network
from .normalize import normalize_org, normalize_text
from .store import load_target, save_network, save_target

TODAY = date(2026, 11, 15)
OWNER = ("Alex", "Demo")

DISCLAIMER = """# ДЕМО-ДАННЫЕ

Этот набор создан генератором `intro-paths synth` для демонстрации и тестов.

- Все связи, должности, места учёбы, сообщения и приглашения **вымышлены**.
- Имена директоров/офицеров Apple и соавторов Geoffrey Hinton взяты из открытых источников
  (SEC EDGAR, OpenAlex) только для проверки сопоставления с живыми данными.
- У реальных людей подставлены вымышленные работодатели (Northwind Capital, Contoso Labs,
  Tailspin Toys), чтобы не утверждать фактов о них.
- Цели Northwind Capital, Contoso Labs, Elena Smirnova и Globex Corporation, их сотрудники,
  директора, статьи и соавторы вымышлены полностью (названия компаний взяты из учебных примеров).
- Ссылки на профили имеют вид `https://www.linkedin.com/in/demo-…` и не ведут на реальные профили.
- Не публикуйте этот набор как реальную сеть знакомств.
"""

FIRST = ["Mia", "Noah", "Liam", "Emma", "Oliver", "Ava", "Lucas", "Zoe", "Ethan", "Nora",
         "Leo", "Iris", "Max", "Ruby", "Finn", "Cora", "Theo", "Lena", "Hugo", "Maya",
         "Owen", "Ella", "Jack", "Ada", "Sam", "Eva", "Ian", "Uma", "Kai", "Lia"]
LAST = ["Ashford", "Bellamy", "Calloway", "Dunmore", "Eastwood", "Fairchild", "Galloway",
        "Hargrove", "Ingram", "Jessup", "Kensington", "Lockhart", "Marlowe", "Northcott",
        "Oakley", "Pemberton", "Quill", "Radcliffe", "Sterling", "Thornton", "Underhill",
        "Vandermeer", "Whitlock", "Yarrow", "Zeller"]

# (работодатель, сколько вымышленных людей)
EMPLOYERS = [("Apple Inc", 6), ("Google", 8), ("Meta", 5), ("University of Toronto", 7),
             ("Vector Institute", 6), ("MIT", 3), ("Northwind Capital", 6),
             ("Contoso Labs", 5), ("Tailspin Toys", 2), ("Fabrikam", 1), ("Litware", 1)]
SCHOOLS = ["University of Toronto", "MIT", "Stanford University", "Higher School of Economics"]

APPLE_OFFICERS = [("Kevan", "Parekh", "CFO", 6), ("Sabih", "Khan", "COO", 2),
                  ("Jennifer", "Newstead", "General Counsel", 0), ("Deirdre", "O'Brien", "SVP", 3),
                  ("Timothy", "Cook", "Executive Chair", 0), ("John", "Ternus", "CEO", 8)]
APPLE_DIRECTORS = [("Arthur", "Levinson", "Northwind Capital", 4), ("Susan", "Wagner", "Contoso Labs", 0),
                   ("Andrea", "Jung", "Contoso Labs", 1), ("Alex", "Gorsky", "Northwind Capital", 0)]
# (имя, фамилия, сценарий, место, сообщений, прикрепить общие работы)
HINTON_CAST = [
    ("Ilya", "Sutskever", "edu:University of Toronto", 5, False),
    ("Alex", "Krizhevsky", "edu:University of Toronto", 0, False),
    ("Zoubin", "Ghahramani", "edu:University of Toronto", 2, False),
    ("Yoshua", "Bengio", "edu:Université de Montréal", 1, False),
    ("Ruslan", "Salakhutdinov", "job:Northwind Capital", 3, True),
    ("George", "Dahl", "edu:University of Toronto", 0, True),
    ("Abdelrahman", "Mohamed", "job:Contoso Labs", 0, False),
]


def _slug(*parts: str) -> str:
    text = "-".join(parts).lower().replace("'", "")
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")


@dataclass
class Spec:
    first: str
    last: str
    company: str
    position: str
    tag: str
    note: str
    connected: date
    messages: int = 0
    last_msg: date | None = None
    invited: bool = True
    history: list[tuple] = field(default_factory=list)  # (kind, name, start, end, role)
    attach_works: bool = False
    works: list[Work] = field(default_factory=list)  # явно приложенные общие работы (как после deep)
    slug: str = ""


def _fmt(d: date | None, pattern: str) -> str:
    return d.strftime(pattern) if d else ""


def _snapshot(path: Path):
    if not Path(path).exists():
        raise FileNotFoundError(f"нет снимка {path}: выполните enrich-target и сохраните в data/demo/snapshots")
    return load_target(path)


def _require(names: list[str], pairs: list[tuple[str, str]], what: str) -> None:
    for first, last in pairs:
        if not any(is_same_person(f"{first} {last}", n) for n in names):
            raise ValueError(f"{what}: {first} {last} нет в снимке — обновите снимок или состав")


def _specs(rnd: random.Random, apple, hinton) -> list[Spec]:
    specs: list[Spec] = []
    real_last = {x[1].lower() for x in [*APPLE_OFFICERS, *APPLE_DIRECTORS]}
    real_last |= {x[1].lower() for x in HINTON_CAST} | {"khan"}

    def when(year_lo=2015, year_hi=2024) -> date:
        return date(rnd.randint(year_lo, year_hi), rnd.randint(1, 12), rnd.randint(1, 28))

    def warm(n: int) -> date | None:
        return date(2026, rnd.randint(7, 11), rnd.randint(1, 14)) if n >= 3 else (
            date(2024, rnd.randint(1, 12), rnd.randint(1, 28)) if n else None)

    insider_names = [i.name for i in apple.insiders]
    _require(insider_names, [(f, l) for f, l, *_ in APPLE_OFFICERS], "Apple")
    _require(insider_names, [(f, l) for f, l, *_ in APPLE_DIRECTORS], "Apple")
    coauthors = [c.name for w in hinton.works for c in w.coauthors]
    _require(coauthors, [(f, l) for f, l, *_ in HINTON_CAST], "Hinton")

    for first, last, title, msgs in APPLE_OFFICERS:
        specs.append(Spec(first, last, "Apple Inc", title, "insider_corroborated",
                          "офицер/директор Apple; место работы подтверждает совпадение имени",
                          when(2018, 2022), msgs, warm(msgs),
                          history=[("position", "Apple Inc", date(2012, 1, 1), None, title)]))
    for first, last, employer, msgs in APPLE_DIRECTORS:
        specs.append(Spec(first, last, employer, "Partner", "insider_name_only",
                          "директор Apple, но вымышленный работодатель: совпало только имя (×0.5)",
                          when(2016, 2022), msgs, warm(msgs),
                          history=[("position", employer, date(2014, 1, 1), None, "Partner")]))
    specs.append(Spec("Sabih", "Khan", "Tailspin Toys", "Engineer", "homonym",
                      "однофамилец реального офицера: ложное совпадение по имени",
                      when(2019, 2023), 0, None,
                      history=[("position", "Tailspin Toys", date(2019, 1, 1), None, "Engineer")]))

    for first, last, where, msgs, attach in HINTON_CAST:
        kind, _, place = where.partition(":")
        if kind == "edu":
            spec = Spec(first, last, "Vector Institute" if msgs else "Northwind Capital", "Researcher",
                        "coauthor_confirmed_institution" if not attach else "coauthor_confirmed_works",
                        f"соавтор Хинтона; подтверждён вузом {place}", when(2017, 2023), msgs, warm(msgs),
                        history=[("education", place, date(2004, 9, 1), date(2010, 6, 1), "PhD")],
                        attach_works=attach)
        else:
            spec = Spec(first, last, place, "Consultant",
                        "coauthor_confirmed_works" if attach else "coauthor_name_only",
                        "соавтор Хинтона; подтверждён общими работами (deep)" if attach
                        else "соавтор Хинтона без подтверждения: только имя (×0.5)",
                        when(2017, 2023), msgs, warm(msgs),
                        history=[("position", place, date(2015, 1, 1), None, "Consultant")],
                        attach_works=attach)
        specs.append(spec)

    used: set[tuple[str, str]] = set()
    for employer, count in EMPLOYERS:
        for _ in range(count):
            while True:
                first, last = rnd.choice(FIRST), rnd.choice(LAST)
                if (first, last) not in used and last.lower() not in real_last:
                    used.add((first, last))
                    break
            start = rnd.randint(2009, 2022)
            history = [("position", employer, date(start, rnd.randint(1, 12), 1), None, "Staff")]
            if rnd.random() < 0.6:
                school = rnd.choice(SCHOOLS)
                ys = rnd.randint(2003, 2014)
                history.append(("education", school, date(ys, 9, 1), date(ys + 4, 6, 1), "BSc"))
            if rnd.random() < 0.4:
                history.append(("position", rnd.choice([e for e, _ in EMPLOYERS]),
                                date(start - 4, 1, 1), date(start - 1, 12, 1), "Staff"))
            msgs = rnd.choice([0, 0, 0, 1, 2, 4, 6, 9])
            specs.append(Spec(first, last, employer, "Staff", "filler",
                              "вымышленный контакт для плотности графа", when(), msgs, warm(msgs),
                              invited=rnd.random() < 0.75, history=history))
    return specs


def _assign_slugs(specs: list[Spec]) -> None:
    seen: dict[str, int] = {}
    for s in specs:
        base = _slug(s.first, s.last)
        seen[base] = seen.get(base, 0) + 1
        s.slug = f"demo-{base}" + (f"-{seen[base]}" if seen[base] > 1 else "")


# ----------------------------------------------------------------------------------------
# Дополнение: «очевидные» сценарии на полностью вымышленных целях и больше контактов.
# Отдельный генератор случайных чисел — результаты Apple и Hinton не сдвигаются.

NEW_FIRST = ["Anton", "Bella", "Carlos", "Dina", "Egor", "Fatima", "Gleb", "Hana", "Igor", "Julia",
             "Karim", "Lara", "Misha", "Nina", "Oscar", "Polina", "Ravil", "Sofia", "Timur", "Ulla",
             "Vera", "Wei", "Xenia", "Yusuf", "Zara"]
NEW_LAST = ["Abramov", "Castillo", "Dragan", "Ek", "Fedorov", "Gruber", "Haddad", "Ivanchenko",
            "Jovanovic", "Kuznetsov", "Lund", "Mironov", "Nakamura", "Osei", "Petrenko", "Rahimi",
            "Sandoval", "Tanaka", "Urban", "Volkov", "Wojcik", "Yamada", "Zielinski"]
NEW_EMPLOYERS = [("Adventure Works", 7), ("Wingtip Toys", 5), ("Alpine Ski House", 5), ("Proseware", 4),
                 ("Woodgrove Bank", 5), ("Lucerne Publishing", 4), ("Northwind Capital", 3),
                 ("Contoso Labs", 3), ("Fabrikam", 3)]
ALL_SCHOOLS = [*SCHOOLS, "Université de Montréal", "Technical University of Munich"]

# Сценарии, которые можно проверить на глаз. Таблица самопроверяемая: тест сверяет её с движком.
DEMO_SCENARIOS = [
    {"id": "apple", "title": "Офицер Apple, с которым вы переписываетесь", "target": "Apple Inc", "kind": "company",
     "what": "директор или офицер из SEC и общий работодатель; переписка поднимает силу",
     "top": "John Ternus", "codes": ["insider_director", "same_employer"]},
    {"id": "hinton", "title": "Соавтор и общий работодатель", "target": "Geoffrey Hinton", "kind": "person",
     "what": "совместные работы из OpenAlex плюс общее место работы", "in_top": ("Ilya Sutskever", 3),
     "codes": ["coauthor", "same_employer"]},
    {"id": "northwind", "title": "Нынешние и бывшие коллеги", "target": "Northwind Capital", "kind": "company",
     "what": "руководитель компании в ваших контактах, коллеги из прошлого и настоящего",
     "top": "Marina Kovalenko", "codes": ["insider_officer", "same_employer"]},
    {"id": "contoso", "title": "Член совета директоров", "target": "Contoso Labs", "kind": "company",
     "what": "контакт сидит в совете директоров цели — самый весомый сигнал (0.9)",
     "top": "Ravi Menon", "codes": ["same_board"]},
    {"id": "smirnova", "title": "Однокурсница, коллега и соавтор", "target": "Elena Smirnova", "kind": "person",
     "what": "общий вуз и общие статьи: несколько сигналов складываются", "top": "Anna Orlova",
     "codes": ["same_school", "coauthor"]},
    {"id": "globex", "title": "Путей нет", "target": "Globex Corporation", "kind": "company",
     "what": "ни у кого из контактов нет связи с целью: система честно говорит «ничего не найдено»",
     "found": 0, "codes": []},
]


def _named(first, last, company, position, tag, note, msgs, last_msg, connected, history, **kw) -> Spec:
    return Spec(first, last, company, position, tag, note, connected, msgs, last_msg, history=history, **kw)


def _extra_specs(rnd: random.Random, existing: list[Spec]) -> tuple[list[Spec], dict[str, Target]]:
    """Очевидные сценарии на вымышленных целях + дополнительные контакты для плотности графа."""
    def d(y, m=1, day=1) -> date:
        return date(y, m, day)

    recent = d(2026, 11, 10)
    stale = d(2024, 5, 20)
    toronto = ("education", "University of Toronto", d(2010, 9, 1), d(2014, 6, 1), "BSc")
    specs: list[Spec] = [
        # --- Northwind Capital: руководитель, нынешние и бывшие коллеги ---
        _named("Marina", "Kovalenko", "Northwind Capital", "CEO", "obvious_insider_current",
               "руководитель цели и ваш контакт: место работы подтверждает имя", 7, recent, d(2019, 3, 14),
               [("position", "Northwind Capital", d(2012, 1, 1), None, "CEO")]),
        _named("Dmitri", "Sokolov", "Northwind Capital", "Analyst", "obvious_current_colleague",
               "работает в цели сейчас, регулярно переписываетесь", 9, recent, d(2020, 6, 2),
               [("position", "Northwind Capital", d(2019, 1, 1), None, "Analyst")]),
        _named("Olga", "Volkova", "Adventure Works", "Product Lead", "obvious_former_colleague",
               "работала в цели в те же годы, что и вы; сейчас в другой компании", 6, recent, d(2021, 2, 11),
               [("position", "Northwind Capital", d(2016, 1, 1), d(2020, 12, 1), "Analyst"),
                ("position", "Adventure Works", d(2021, 1, 1), None, "Product Lead")]),
        _named("Sven", "Aldrich", "Northwind Capital", "Associate", "obvious_cold_colleague",
               "работает в цели, но вы почти не общались: сила ниже из-за холодной связи", 0, None, d(2018, 9, 5),
               [("position", "Northwind Capital", d(2017, 1, 1), None, "Associate")]),
        _named("Irina", "Belova", "Adventure Works", "Consultant", "obvious_name_only",
               "тёзка директора цели: совпало только имя, вес ×0.5", 3, d(2026, 8, 3), d(2022, 4, 18),
               [("position", "Adventure Works", d(2020, 1, 1), None, "Consultant")]),
        # --- Contoso Labs: совет директоров ---
        _named("Ravi", "Menon", "Woodgrove Bank", "Managing Director", "obvious_board_member",
               "сидит в совете директоров цели: самый сильный сигнал (0.9)", 8, recent, d(2017, 5, 9),
               [("position", "Woodgrove Bank", d(2014, 1, 1), None, "Managing Director"),
                ("board", "Contoso Labs", d(2019, 1, 1), None, "Член совета директоров")]),
        _named("Hannah", "Brooks", "Lucerne Publishing", "Editor", "obvious_former_board",
               "была в совете директоров цели в 2013–2017", 4, d(2026, 9, 1), d(2018, 7, 21),
               [("position", "Lucerne Publishing", d(2017, 6, 1), None, "Editor"),
                ("board", "Contoso Labs", d(2013, 1, 1), d(2017, 12, 1), "Член совета директоров")]),
        # --- Elena Smirnova: однокурсники, коллеги, соавторы ---
        _named("Anna", "Orlova", "Alpine Ski House", "Data Scientist", "obvious_classmate_coauthor",
               "училась с целью в Торонто и написала с ней две статьи", 8, recent, d(2015, 10, 3),
               [toronto, ("position", "Alpine Ski House", d(2019, 1, 1), None, "Data Scientist")]),
        _named("Victor", "Hale", "Contoso Labs", "Researcher", "obvious_colleague_coauthor",
               "коллега цели в Contoso Labs и соавтор; общие работы приложены (как после deep)", 4, d(2026, 9, 9),
               d(2019, 11, 4), [("position", "Contoso Labs", d(2018, 6, 1), None, "Researcher")],
               works=[Work("DEMO-W1", "Ranking introduction paths in professional networks", 2023),
                      Work("DEMO-W3", "Warm introductions at scale", 2022)]),
        _named("Priya", "Nair", "Proseware", "ML Engineer", "obvious_classmate_coauthor",
               "однокурсница цели и соавтор одной статьи", 2, stale, d(2016, 2, 8),
               [toronto, ("position", "Proseware", d(2018, 1, 1), None, "ML Engineer")]),
        _named("Leo", "Brandt", "Wingtip Toys", "Analyst", "obvious_coauthor_name_only",
               "соавтор из списка статей, но места работы и вуза не совпадают: только имя, ×0.5", 1, stale,
               d(2021, 8, 30), [("position", "Wingtip Toys", d(2020, 1, 1), None, "Analyst")]),
        _named("Katya", "Morozova", "Woodgrove Bank", "Risk Analyst", "obvious_classmate",
               "однокурсница цели: общий вуз и годы учёбы", 5, d(2026, 10, 2), d(2016, 9, 12),
               [toronto, ("position", "Woodgrove Bank", d(2016, 1, 1), None, "Risk Analyst")]),
        _named("Timur", "Haddad", "Adventure Works", "Engineer", "obvious_classmate",
               "однокурсник цели", 0, None, d(2017, 3, 3),
               [toronto, ("position", "Adventure Works", d(2015, 1, 1), None, "Engineer")]),
    ]
    people = {(s.first, s.last) for s in [*existing, *specs]}
    for employer, count in NEW_EMPLOYERS:
        for _ in range(count):
            while True:
                first, last = rnd.choice(NEW_FIRST), rnd.choice(NEW_LAST)
                if (first, last) not in people:
                    people.add((first, last))
                    break
            start = rnd.randint(2010, 2023)
            history = [("position", employer, d(start, rnd.randint(1, 12), 1), None, "Staff")]
            if rnd.random() < 0.55:
                school = rnd.choice(ALL_SCHOOLS)
                ys = rnd.randint(2003, 2016)
                history.append(("education", school, d(ys, 9, 1), d(ys + 4, 6, 1), "BSc"))
            if rnd.random() < 0.35:
                history.append(("position", rnd.choice([e for e, _ in NEW_EMPLOYERS]),
                                d(start - 4, 1, 1), d(start - 1, 12, 1), "Staff"))
            msgs = rnd.choice([0, 0, 0, 1, 2, 4, 6, 9])
            last_msg = (date(2026, rnd.randint(7, 11), rnd.randint(1, 14)) if msgs >= 3
                        else date(2024, rnd.randint(1, 12), rnd.randint(1, 28)) if msgs else None)
            specs.append(Spec(first, last, employer, "Staff", "filler",
                              "вымышленный контакт для плотности графа",
                              date(rnd.randint(2015, 2024), rnd.randint(1, 12), rnd.randint(1, 28)),
                              msgs, last_msg, invited=rnd.random() < 0.75, history=history))

    open_end = Period(d(2009, 1, 1), None)

    def pos(name, start=None):
        return Affiliation("position", name, normalize_org(name), Period(start, None), "")

    def person_work(id_, title, year, *authors):
        return Work(id_, title, year, "", "", tuple(Coauthor(n, "", tuple(i)) for n, i in authors))

    northwind = Target("Northwind Capital", [Affiliation("position", "Northwind Capital", normalize_org("Northwind Capital"), open_end, "")],
                       kind="company", insiders=[
        Insider("Marina Kovalenko", False, True, "CEO", d(2019, 1, 10), d(2026, 6, 2)),
        Insider("Peter Lindqvist", False, True, "CFO", d(2019, 1, 10), d(2026, 6, 2)),
        Insider("Irina Belova", True, False, "", d(2020, 3, 1), d(2026, 3, 15)),
        Insider("Tomas Reyes", True, False, "", d(2021, 5, 1), d(2026, 3, 15)),
    ])
    contoso = Target("Contoso Labs", [
        Affiliation("position", "Contoso Labs", normalize_org("Contoso Labs"), Period(d(2011, 1, 1), None), ""),
        Affiliation("board", "Contoso Labs", normalize_org("Contoso Labs"), Period(d(2011, 1, 1), None), "")],
        kind="company")
    smirnova = Target("Elena Smirnova", [
        Affiliation("education", "University of Toronto", normalize_org("University of Toronto"),
                    Period(d(2010, 9, 1), d(2014, 6, 1)), "BSc"),
        Affiliation("position", "Contoso Labs", normalize_org("Contoso Labs"), Period(d(2018, 6, 1), None), "CTO")],
        kind="person", works=[
        person_work("DEMO-W1", "Ranking introduction paths in professional networks", 2023,
                    ("Anna Orlova", ["University of Toronto"]), ("Victor Hale", ["Contoso Labs"]),
                    ("Priya Nair", ["University of Toronto"])),
        person_work("DEMO-W2", "Noisy-OR for weak social ties", 2024,
                    ("Anna Orlova", ["University of Toronto"]), ("Leo Brandt", [])),
        person_work("DEMO-W3", "Warm introductions at scale", 2022,
                    ("Victor Hale", ["Contoso Labs"]), ("Samuel Okoye", ["Contoso Labs"])),
    ])
    globex = Target("Globex Corporation", [pos("Globex Corporation")], kind="company")
    targets = {"northwind": northwind, "contoso": contoso, "smirnova": smirnova, "globex": globex}
    for t in targets.values():
        t.fictional = True  # онлайн-источники не используются: имя совпало бы с реальным человеком или компанией
    return specs, targets


def _write_csv(path: Path, header: list[str], rows: list[list], preamble: str = "") -> None:
    with open(path, "w", encoding="utf-8", newline="") as f:
        if preamble:
            f.write(preamble)
        w = csv.writer(f, lineterminator="\n")  # LF на любой ОС: файлы побайтово воспроизводимы
        w.writerow(header)
        w.writerows(rows)


def _write_export_zip(export: Path, zip_path: Path) -> None:
    """ZIP в том виде, в каком его отдаёт LinkedIn: файлы лежат во вложенной папке.

    Без сжатия и с фиксированной датой: архив побайтово воспроизводим на любой ОС.
    """
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
        for path in sorted(export.glob("*.csv")):
            info = zipfile.ZipInfo(f"Basic_LinkedInDataExport/{path.name}", date_time=(2026, 11, 15, 0, 0, 0))
            info.create_system = 0  # Fixed ZIP metadata across Windows/macOS/Linux.
            info.compress_type = zipfile.ZIP_STORED
            info.external_attr = 0o644 << 16
            zf.writestr(info, path.read_bytes())


def generate(out_dir: Path, *, seed: int = 7, snapshots_dir: Path | None = None,
             profile: str = "demo", contacts: int | None = None) -> dict:
    if profile == "ru":
        return _generate_ru(Path(out_dir), seed=seed, contacts=contacts or RU_CONTACTS)
    if profile != "demo":
        raise ValueError(f"неизвестный профиль генерации: {profile!r} (demo | ru)")
    out = Path(out_dir)
    snaps = Path(snapshots_dir) if snapshots_dir else out / "snapshots"
    apple, hinton = _snapshot(snaps / "apple_target.json"), _snapshot(snaps / "hinton_target.json")
    rnd = random.Random(seed)
    specs = _specs(rnd, apple, hinton)
    extra, extra_targets = _extra_specs(random.Random(seed * 1000 + 1), specs)
    specs += extra
    _assign_slugs(specs)

    export = out / "export"
    export.mkdir(parents=True, exist_ok=True)
    (out / "targets").mkdir(exist_ok=True)
    owner_url = f"https://www.linkedin.com/in/demo-{_slug(*OWNER)}"
    url = lambda s: f"https://www.linkedin.com/in/{s.slug}/"  # noqa: E731

    _write_csv(export / "Profile.csv",
               ["First Name", "Last Name", "Maiden Name", "Address", "Birth Date", "Headline",
                "Summary", "Industry", "Zip Code", "Geo Location", "Twitter Handles", "Websites",
                "Instant Messengers"],
               [[OWNER[0], OWNER[1], "", "", "", "Research Engineer", "ДЕМО-профиль (вымышленный)",
                 "Information Technology", "", "Toronto", "", "", ""]])
    _write_csv(export / "Positions.csv",
               ["Company Name", "Title", "Description", "Location", "Started On", "Finished On"],
               [["Northwind Capital", "Analyst", "", "Toronto", "Jan 2016", "Dec 2020"],
                ["Vector Institute", "Research Engineer", "", "Toronto", "Jan 2021", ""]])
    _write_csv(export / "Education.csv",
               ["School Name", "Start Date", "End Date", "Notes", "Degree Name", "Activities"],
               [["University of Toronto", "2010", "2014", "", "BSc", ""]])
    _write_csv(export / "Connections.csv",
               ["First Name", "Last Name", "URL", "Email Address", "Company", "Position", "Connected On"],
               [[s.first, s.last, url(s), "", s.company, s.position, _fmt(s.connected, "%d %b %Y")]
                for s in specs],
               preamble='Notes:\n"Демо-экспорт: все данные вымышлены."\n\n')

    messages, invites = [], []
    for s in specs:
        for k in range(s.messages):
            sent = date(2026, 11, 14) if s.last_msg and s.last_msg.year == 2026 else s.last_msg
            d = date(sent.year, max(1, sent.month - (k % 3)), max(1, sent.day - k % 7)) if sent else TODAY
            mine = k % 2 == 0
            messages.append([f"conv-{s.slug}", "", OWNER[0] if mine else s.first,
                             owner_url if mine else url(s), s.first if mine else OWNER[0],
                             url(s) if mine else owner_url, d.strftime("%Y-%m-%d 10:00:00 UTC"),
                             "", "(демо-сообщение)", "INBOX"])
        if s.invited:
            invites.append([OWNER[0], s.first, s.connected.strftime("%Y-%m-%d"), "", "OUTGOING",
                            owner_url, url(s)])
    _write_csv(export / "Messages.csv",
               ["CONVERSATION ID", "CONVERSATION TITLE", "FROM", "SENDER PROFILE URL", "TO",
                "RECIPIENT PROFILE URLS", "DATE", "SUBJECT", "CONTENT", "FOLDER"], messages)
    _write_csv(export / "Invitations.csv",
               ["From", "To", "Sent At", "Message", "Direction", "inviterProfileUrl", "inviteeProfileUrl"],
               invites)

    enrich_rows = [[s.slug, kind, name, _fmt(a, "%Y-%m"), _fmt(b, "%Y-%m"), role]
                   for s in specs for kind, name, a, b, role in s.history]
    _write_csv(out / "enrichment.csv", ["person_id", "kind", "name", "start", "end", "role"], enrich_rows)

    # цели: Apple как есть; Hinton — публичные аффилиации
    save_target(apple, out / "targets" / "apple.json")
    for name, start, end in [("University of Toronto", 1987, None), ("Google", 2013, 2023),
                             ("Vector Institute", 2017, None)]:
        hinton.affiliations.append(Affiliation(
            "position", name, normalize_org(name),
            Period(date(start, 1, 1), date(end, 12, 31) if end else None), ""))
    save_target(hinton, out / "targets" / "hinton.json")
    for key, target in extra_targets.items():  # вымышленные цели: очевидные сценарии
        save_target(target, out / "targets" / f"{key}.json")
    (out / "demo_scenarios.json").write_text(
        json.dumps(DEMO_SCENARIOS, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")

    _write_export_zip(export, out / "linkedin_export_demo.zip")

    network = build_network(export, out / "enrichment.csv")
    by_slug = {s.slug: s for s in specs}
    for contact in network.contacts.values():
        spec = by_slug[contact.id]
        if spec.works:
            contact.works = list(spec.works)
        if spec.attach_works:
            contact.works = [
                Work(w.id, w.title, w.year, w.doi, w.url)
                for w in hinton.works if any(is_same_person(spec.first + " " + spec.last, c.name)
                                             for c in w.coauthors)
            ]
    save_network(network, out / "network.json")

    scenarios = {s.slug: {"tag": s.tag, "note": s.note} for s in specs}
    (out / "scenarios.json").write_text(
        json.dumps(scenarios, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
    (out / "DISCLAIMER.md").write_text(DISCLAIMER, encoding="utf-8", newline="\n")
    return {"contacts": len(specs), "messages": len(messages), "invitations": len(invites),
            "scenarios": sorted({s.tag for s in specs})}


# =========================================================================================
# RU-профиль: русскоязычный синтетический набор + масштабирование.
# Все люди и связи вымышлены; цели fictional=True (в онлайн-источниках их искать нельзя).
# Детерминирован: один seed и contacts дают побайтово одинаковые файлы. Не требует снимков
# SEC/OpenAlex — все цели вымышлены. Дефолтный набор проекта (data/ru).

RU_TODAY = date(2026, 12, 1)
RU_CONTACTS = 1500
RU_OWNER = ("Алексей", "Демо")

RU_DISCLAIMER = """# СИНТЕТИЧЕСКИЕ ДАННЫЕ (RU-профиль)

Этот набор создан генератором `intro-paths synth --profile ru` для демонстрации, тестов
и нагрузочных прогонов.

- Все люди, связи, должности, места учёбы, сообщения и приглашения **вымышлены**.
- Цели (Волга-Банк, ТехноСфера, Мария Соколова, Глобекс Корпорация) и их инсайдеры/работы
  вымышлены полностью и помечены `fictional=True`: онлайн-источники (SEC EDGAR, OpenAlex)
  к ним не обращаются.
- Названия реальных компаний (Сбер, Яндекс, Газпром и т.п.) использованы только как
  работодатели вымышленных людей и не утверждают фактов о реальных сотрудниках.
- Ссылки на профили имеют вид `https://www.linkedin.com/in/ru-…` и не ведут на реальные профили.
- Набор содержит намеренные edge-кейсы (тёзки, транслитерация, алиасы организаций,
  холодные и устаревшие связи) — см. scenarios.json и тесты test_synthetic_ru.py.
- Не публикуйте этот набор как реальную сеть знакомств.
"""

_TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh",
    "з": "z", "и": "i", "й": "i", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o",
    "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "kh", "ц": "ts",
    "ч": "ch", "ш": "sh", "щ": "shch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "iu", "я": "ia",
}


def _translit(text: str) -> str:
    return "".join(_TRANSLIT.get(ch, ch) for ch in text.lower())


def _ru_slug(first: str, last: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", f"{_translit(first)}-{_translit(last)}").strip("-")
    return f"ru-{base}"


RU_FIRST_M = ["Александр", "Дмитрий", "Максим", "Сергей", "Андрей", "Алексей", "Иван", "Михаил",
              "Никита", "Артём", "Илья", "Кирилл", "Роман", "Виктор", "Павел", "Егор", "Тимур",
              "Денис", "Антон", "Глеб", "Олег", "Владимир", "Константин", "Семён", "Леонид", "Пётр",
              "Борис", "Вадим", "Георгий", "Захар", "Игнат", "Лев", "Марк", "Матвей", "Платон",
              "Руслан", "Савелий", "Степан", "Фёдор", "Эдуард", "Юрий", "Ярослав"]
RU_FIRST_F = ["Анна", "Мария", "Елена", "Ольга", "Наталья", "Ирина", "Екатерина", "Татьяна",
              "Полина", "Алиса", "Дарья", "Ксения", "София", "Вера", "Людмила", "Галина",
              "Марина", "Юлия", "Кристина", "Надежда", "Светлана", "Оксана", "Лариса", "Нина",
              "Алёна", "Валерия", "Виктория", "Диана", "Ева", "Жанна", "Злата", "Инна", "Кира",
              "Лидия", "Милана", "Регина", "Снежана", "Таисия", "Ульяна", "Элина"]
RU_LAST_M = ["Соколов", "Петров", "Иванов", "Кузнецов", "Морозов", "Волков", "Орлов", "Лебедев",
             "Козлов", "Новиков", "Смирнов", "Фёдоров", "Попов", "Егоров", "Николаев", "Степанов",
             "Захаров", "Борисов", "Королёв", "Гусев", "Киселёв", "Максимов", "Поляков", "Сорокин",
             "Виноградов", "Мельников", "Белов", "Комаров", "Овчинников", "Селезнёв", "Панов",
             "Рыбаков", "Абрамов", "Воронов", "Мухин", "Беляев", "Тарасов", "Громов", "Филатов", "Давыдов",
             "Богданов", "Воробьёв", "Гаврилов", "Денисов", "Ефимов", "Жуков", "Зайцев", "Игнатов",
             "Калинин", "Лазарев", "Медведев", "Назаров", "Осипов", "Прохоров", "Родионов", "Савельев",
             "Титов", "Уваров", "Фомин", "Хохлов", "Царёв", "Чернов", "Шестаков", "Щербаков", "Юдин", "Яковлев"]


def _female_last(last: str) -> str:
    if last.endswith("ский"):
        return last[:-4] + "ская"
    if last.endswith(("ов", "ев", "ин")):
        return last + "а"
    return last + "а"


# Работодатели вымышленных людей: реальные бренды как фон + вымышленные компании сценариев.
RU_EMPLOYERS = [
    ("Сбер", 110), ("Яндекс", 95), ("Газпром", 70), ("VK", 55), ("Ozon", 55), ("МТС", 45),
    ("Ростелеком", 35), ("Лукойл", 35), ("Тинькофф", 45), ("Wildberries", 45), ("Росатом", 25),
    ("Сколтех", 20), ("Волга-Банк", 70), ("ТехноСфера", 60), ("Нева-Софт", 50),
    ("Север-Логистика", 35), ("Гринвич-Медиа", 30), ("Проза-Пресс", 25), ("Лесной Банк", 40),
    ("Онега-Ритейл", 30), ("Ладога-Телеком", 25),
]
RU_SCHOOLS = ["НИУ ВШЭ", "МГУ", "МФТИ", "СПбГУ", "ИТМО", "НГУ", "УрФУ", "КФУ",
              "МГТУ им. Баумана", "РЭУ им. Плеханова"]

# Дополнительные вузы и генератор вымышленных компаний: много НЕБОЛЬШИХ сообществ (≤25),
# чтобы граф имел реалистичную кластеризацию и сообщества, а не звезду из гигантских хабов.
RU_EXTRA_SCHOOLS = ["НИЯУ МИФИ", "МАИ", "МЭИ", "МИСиС", "РУДН", "Финансовый университет",
                    "РАНХиГС", "Сеченовский университет", "МГЮА", "ГУУ", "МИРЭА",
                    "Московский Политех", "Станкин", "МГСУ", "МАДИ", "Университет Иннополис",
                    "ЮФУ", "ДВФУ", "СФУ", "БФУ", "ННГУ", "ЮУрГУ", "ТГУ", "ТПУ", "ОмГУ",
                    "РГУ нефти и газа", "ВАВТ", "МГАВМиБ", "Казанский НИТУ", "УГАТУ"]
RU_ORG_PREFIXES = ["Нева", "Онега", "Ладога", "Волга", "Север", "Гринвич", "Проза", "Лесной",
                   "Балт", "Кама", "Вятка", "Дон", "Кубань", "Урал", "Сибирь", "Таврида",
                   "Сокол", "Заря", "Импульс", "Квант", "Вектор", "Орион", "Титан", "Аргус",
                   "Борей", "Гелиос", "Вега", "Альтаир", "Дельта", "Омега"]
RU_ORG_SUFFIXES = ["Софт", "Ритейл", "Телеком", "Медиа", "Банк", "Консалтинг", "Логистика",
                   "Энерго", "Строй", "Торг", "Пром", "Тех", "Лаб", "Групп", "Холдинг",
                   "Сервис", "Системы", "Решения", "Капитал", "Инвест"]
RU_SCENARIO_ORGS = ["Волга-Банк", "ТехноСфера", "Нева-Софт", "Север-Логистика", "Гринвич-Медиа",
                    "Проза-Пресс", "Лесной Банк", "Онега-Ритейл", "Ладога-Телеком"]
RU_REAL_BRANDS = ["Сбер", "Яндекс", "Газпром", "VK", "Ozon", "МТС", "Ростелеком", "Лукойл",
                  "Тинькофф", "Wildberries", "Росатом", "Сколтех"]
COMMUNITY_CAP = 25  # больше — и inferred-рёбра контакт↔контакт не строятся (MAX_GROUP_FOR_INFERRED)

RU_SCENARIOS = [
    {"id": "volga", "title": "Руководитель цели и тёплые коллеги", "target": "Волга-Банк", "kind": "company",
     "what": "офицер цели из инсайдеров плюс общий работодатель; переписка поднимает силу",
     "top": "Марина Коваленко", "codes": ["insider_officer", "same_employer"]},
    {"id": "techno", "title": "Член совета директоров", "target": "ТехноСфера", "kind": "company",
     "what": "контакт сидит в совете директоров цели — самый весомый сигнал (0.9)",
     "top": "Роман Мельников", "codes": ["same_board"]},
    {"id": "sokolova", "title": "Однокурсница и соавтор", "target": "Мария Соколова", "kind": "person",
     "what": "общий вуз и общие статьи: несколько сигналов складываются",
     "top": "Анна Орлова", "codes": ["same_school", "coauthor"]},
    {"id": "globex_ru", "title": "Путей нет", "target": "Глобекс Корпорация", "kind": "company",
     "what": "ни у кого из контактов нет связи с целью: система честно говорит «ничего не найдено»",
     "found": 0, "codes": []},
]


def _ru_named(first, last, company, position, tag, note, msgs, last_msg, connected, history, **kw) -> Spec:
    return Spec(first, last, company, position, tag, note, connected, msgs, last_msg, history=history, **kw)


def _ru_specs(rnd: random.Random, contacts: int) -> tuple[list[Spec], dict[str, Target]]:
    def d(y, m=1, day=1) -> date:
        return date(y, m, day)

    recent = d(2026, 11, 10)
    stale = d(2024, 5, 20)
    hse = ("education", "НИУ ВШЭ", d(2010, 9, 1), d(2014, 6, 1), "BSc")

    specs: list[Spec] = [
        # --- Волга-Банк: руководитель, коллеги, тёзки ---
        _ru_named("Марина", "Коваленко", "Волга-Банк", "CEO", "obvious_insider_current",
                  "руководитель цели и ваш контакт: место работы подтверждает имя", 7, recent, d(2019, 3, 14),
                  [("position", "Волга-Банк", d(2012, 1, 1), None, "CEO")]),
        _ru_named("Дмитрий", "Соколов", "Волга-Банк", "Analyst", "obvious_current_colleague",
                  "работает в цели сейчас, регулярно переписываетесь", 9, recent, d(2020, 6, 2),
                  [("position", "Волга-Банк", d(2019, 1, 1), None, "Analyst")]),
        _ru_named("Ольга", "Волкова", "Нева-Софт", "Product Lead", "obvious_former_colleague",
                  "работала в цели в те же годы; сейчас в другой компании", 6, recent, d(2021, 2, 11),
                  [("position", "Волга-Банк", d(2016, 1, 1), d(2020, 12, 1), "Analyst"),
                   ("position", "Нева-Софт", d(2021, 1, 1), None, "Product Lead")]),
        _ru_named("Семён", "Алдашин", "Волга-Банк", "Associate", "obvious_cold_colleague",
                  "работает в цели, но вы почти не общались: сила ниже из-за холодной связи", 0, None, d(2018, 9, 5),
                  [("position", "Волга-Банк", d(2017, 1, 1), None, "Associate")]),
        _ru_named("Ирина", "Белова", "Нева-Софт", "Consultant", "obvious_name_only",
                  "тёзка директора цели: совпало только имя, вес ×0.5", 3, d(2026, 8, 3), d(2022, 4, 18),
                  [("position", "Нева-Софт", d(2020, 1, 1), None, "Consultant")]),
        _ru_named("Ирина", "Белова", "Волга-Банк", "Risk Manager", "obvious_homonym_corroborated",
                  "однофамилица директора цели, но работает в цели: имя подтверждено местом работы", 0, None,
                  d(2017, 5, 1), [("position", "Волга-Банк", d(2016, 1, 1), None, "Risk Manager")]),
        # --- алиасы организаций ---
        _ru_named("Пётр", "Легалов", "ПАО Волга-Банк", "Manager", "ru_alias_legal_form",
                  "правовая форма «ПАО» нормализуется: работодатель совпадает с целью", 4, d(2026, 10, 1),
                  d(2019, 7, 1), [("position", "ПАО Волга-Банк", d(2018, 1, 1), None, "Manager")]),
        _ru_named("Алиса", "Синономова", "Волгабанк", "Analyst", "ru_alias_gap",
                  "алиас «Волгабанк» без дефиса НЕ склеивается с «Волга-Банк»: сигнал не находится (пробел entity resolution)",
                  5, recent, d(2020, 1, 1), [("position", "Волгабанк", d(2019, 1, 1), None, "Analyst")]),
        # --- транслитерация: один человек в двух профилях ---
        _ru_named("Иван", "Петров", "ТехноСфера", "Engineer", "ru_translit_cyrillic",
                  "кириллический профиль; латинский двойник ниже не склеивается с ним", 2, d(2026, 9, 1),
                  d(2019, 4, 1), [("position", "ТехноСфера", d(2018, 1, 1), None, "Engineer")]),
        _ru_named("Ivan", "Petrov", "ТехноСфера", "Engineer", "ru_translit_latin",
                  "латинский двойник кириллического профиля: система видит двух разных людей (пробел)", 2,
                  d(2026, 9, 1), d(2019, 4, 1), [("position", "ТехноСфера", d(2018, 1, 1), None, "Engineer")]),
        # --- Мария Соколова: однокурсники, коллеги, соавторы ---
        _ru_named("Анна", "Орлова", "Нева-Софт", "Data Scientist", "obvious_classmate_coauthor",
                  "училась с целью в НИУ ВШЭ и написала с ней две статьи", 8, recent, d(2015, 10, 3),
                  [hse, ("position", "Нева-Софт", d(2019, 1, 1), None, "Data Scientist")],
                  works=[Work("RU-W1", "Ранжирование путей знакомства в профессиональных сетях", 2023),
                         Work("RU-W2", "Noisy-OR для слабых социальных связей", 2024)]),
        _ru_named("Anna", "Orlova", "Нева-Софт", "Data Scientist", "ru_translit_alias_gap",
                  "латинский двойник Анны Орловой с вузом «HSE University»: ни имя, ни алиас вуза не совпадают (пробел)",
                  3, recent, d(2016, 3, 1),
                  [("education", "HSE University", d(2010, 9, 1), d(2014, 6, 1), "BSc"),
                   ("position", "Нева-Софт", d(2019, 1, 1), None, "Data Scientist")]),
        _ru_named("Виктор", "Галеев", "ТехноСфера", "Researcher", "obvious_colleague_coauthor",
                  "коллега цели в ТехноСфере и соавтор; общие работы приложены", 4, d(2026, 9, 9), d(2019, 11, 4),
                  [("position", "ТехноСфера", d(2018, 6, 1), None, "Researcher")],
                  works=[Work("RU-W1", "Ранжирование путей знакомства в профессиональных сетях", 2023),
                         Work("RU-W3", "Тёплые знакомства в масштабе", 2022)]),
        _ru_named("Полина", "Нечаева", "Проза-Пресс", "ML Engineer", "obvious_classmate_coauthor",
                  "однокурсница цели и соавтор одной статьи (подтверждено вузом)", 2, stale, d(2016, 2, 8),
                  [hse, ("position", "Проза-Пресс", d(2018, 1, 1), None, "ML Engineer")]),
        _ru_named("Леонид", "Брандт", "Онега-Ритейл", "Analyst", "obvious_coauthor_name_only",
                  "соавтор из списка статей, но места работы и вуза не совпадают: только имя, ×0.5", 1,
                  d(2024, 6, 1), d(2021, 8, 30), [("position", "Онега-Ритейл", d(2020, 1, 1), None, "Analyst")]),
        _ru_named("Екатерина", "Морозова", "Лесной Банк", "Risk Analyst", "obvious_classmate",
                  "однокурсница цели: общий вуз и годы учёбы", 5, d(2026, 10, 2), d(2016, 9, 12),
                  [hse, ("position", "Лесной Банк", d(2016, 1, 1), None, "Risk Analyst")]),
        _ru_named("Тимур", "Хадаев", "Север-Логистика", "Engineer", "obvious_classmate",
                  "однокурсник цели", 0, None, d(2017, 3, 3),
                  [hse, ("position", "Север-Логистика", d(2015, 1, 1), None, "Engineer")]),
        # --- ТехноСфера: совет директоров ---
        _ru_named("Роман", "Мельников", "Лесной Банк", "Managing Director", "obvious_board_member",
                  "сидит в совете директоров цели: самый сильный сигнал (0.9)", 8, recent, d(2017, 5, 9),
                  [("position", "Лесной Банк", d(2014, 1, 1), None, "Managing Director"),
                   ("board", "ТехноСфера", d(2019, 1, 1), None, "Член совета директоров")]),
        _ru_named("Анна", "Бродская", "Проза-Пресс", "Editor", "obvious_former_board",
                  "была в совете директоров цели в 2013–2017", 4, d(2026, 9, 1), d(2018, 7, 21),
                  [("position", "Проза-Пресс", d(2017, 6, 1), None, "Editor"),
                   ("board", "ТехноСфера", d(2013, 1, 1), d(2017, 12, 1), "Член совета директоров")]),
    ]

    # Фамилии сценарных людей исключаем из filler-пула, чтобы не создать случайных
    # совпадений с инсайдерами/соавторами целей.
    exclude_last: set[str] = set()
    for s in specs:
        exclude_last.add(normalize_text(s.last))
        exclude_last.add(normalize_text(_female_last(s.last)))
    for name in ("Марина Коваленко", "Пётр Линдквист", "Ирина Белова", "Томас Рейес",
                 "Анна Орлова", "Виктор Галеев", "Полина Нечаева", "Леонид Брандт", "Семён Окунев",
                 "Мария Соколова"):
        exclude_last.add(normalize_text(name.split()[-1]))

    people = {(s.first, s.last) for s in specs}
    fillers = max(0, contacts - len(specs))

    # Сообщества = небольшие организации/вузы (≤ COMMUNITY_CAP). Много сообществ +
    # пересечение членства (триадическое замыкание) дают реалистичные кластеризацию,
    # сообщества и small-world — калибровка под SNAP com-DBLP / email-Eu-core.
    fictional_orgs = [f"{p}-{s}" for p in RU_ORG_PREFIXES for s in RU_ORG_SUFFIXES
                      if f"{p}-{s}" not in RU_SCENARIO_ORGS][:120]
    org_pool = RU_SCENARIO_ORGS + RU_REAL_BRANDS + fictional_orgs
    school_pool = RU_SCHOOLS + RU_EXTRA_SCHOOLS
    org_disp = {normalize_org(n): n for n in org_pool}
    school_disp = {normalize_org(n): n for n in school_pool}
    org_count: dict[str, int] = {n: 0 for n in org_disp}
    school_count: dict[str, int] = {n: 0 for n in school_disp}
    for s in specs:  # резервируем ёмкость под сценарных людей
        for kind, name, _a, _b, _role in s.history:
            if kind in ("position", "board"):
                k = normalize_org(name)
                if k in org_count:
                    org_count[k] += 1
            elif kind == "education":
                k = normalize_org(name)
                if k in school_count:
                    school_count[k] += 1
    techno_norm = normalize_org("ТехноСфера")
    hse_norm = normalize_org("НИУ ВШЭ")

    def pick(counts, chosen, exclude=()):
        cands = [n for n in counts if counts[n] < COMMUNITY_CAP and n not in chosen and n not in exclude]
        if not cands:
            return None
        weights = [counts[n] + 1 for n in cands]  # предпочтительное присоединение (rich-get-richer)
        return rnd.choices(cands, weights=weights, k=1)[0]

    for _ in range(fillers):
        # Уникальность имени стараемся сохранить, но при больших масштабах пул исчерпывается:
        # после 100 попыток допускаем тёзку (slug разрулит дедуп). Запрет сценарных фамилий — всегда.
        for _attempt in range(100):
            female = rnd.random() < 0.5
            first = rnd.choice(RU_FIRST_F if female else RU_FIRST_M)
            last_m = rnd.choice(RU_LAST_M)
            last = _female_last(last_m) if female else last_m
            if normalize_text(last) in exclude_last:
                continue
            if (first, last) not in people or _attempt == 99:
                people.add((first, last))
                break

        # 1–3 организации: текущая + прошлые (мостики между сообществами)
        n_org = 1 + (rnd.random() < 0.5) + (rnd.random() < 0.2)
        orgs: list[str] = []
        for _ in range(n_org):
            k = pick(org_count, set(orgs))
            if k is None:
                break
            org_count[k] += 1
            orgs.append(k)
        if not orgs:
            orgs = [min(org_count, key=lambda n: org_count[n])]
            org_count[orgs[0]] += 1
        employer = org_disp[orgs[0]]
        start = rnd.randint(2010, 2023)
        # Текущая компания уже в Connections.csv — в enrichment кладём только прошлые места и вузы,
        # иначе аффилиация дублируется и размер сообщества в графе удваивается (> cap → нет рёбер).
        history = []
        for k in orgs[1:]:
            history.append(("position", org_disp[k], d(start - 4, 1, 1), d(start - 1, 12, 1), "Специалист"))

        # 0–2 вуза; ТехноСфера + НИУ ВШЭ одновременно не даём (иначе filler конкурирует с топом Соколовой)
        n_school = (rnd.random() < 0.65) + (rnd.random() < 0.2)
        schools: list[str] = []
        excl = (hse_norm,) if techno_norm in orgs else ()
        for _ in range(n_school):
            k = pick(school_count, set(schools), exclude=excl)
            if k is None:
                break
            school_count[k] += 1
            schools.append(k)
        for k in schools:
            school = school_disp[k]
            if school == "НИУ ВШЭ" and rnd.random() < 0.15:
                school = "Высшая школа экономики"  # алиас: с «НИУ ВШЭ» не склеится
            ys = rnd.randint(2003, 2016)
            history.append(("education", school, d(ys, 9, 1), d(ys + 4, 6, 1), "BSc"))

        msgs = rnd.choice([0, 0, 0, 1, 2, 4, 6, 9])
        last_msg = (date(2026, rnd.randint(7, 11), rnd.randint(1, 14)) if msgs >= 3
                    else date(2024, rnd.randint(1, 12), rnd.randint(1, 28)) if msgs else None)
        specs.append(Spec(first, last, employer, "Специалист", "filler",
                          "вымышленный контакт: сообщество организаций/вузов",
                          date(rnd.randint(2015, 2025), rnd.randint(1, 12), rnd.randint(1, 28)),
                          msgs, last_msg, invited=rnd.random() < 0.75, history=history))

    def pos(name, start=None):
        return Affiliation("position", name, normalize_org(name), Period(start, None), "")

    def person_work(id_, title, year, *authors):
        return Work(id_, title, year, "", "", tuple(Coauthor(n, "", tuple(i)) for n, i in authors))

    volga = Target("Волга-Банк", [pos("Волга-Банк", d(2009, 1, 1))], kind="company", insiders=[
        Insider("Марина Коваленко", False, True, "CEO", d(2019, 1, 10), d(2026, 6, 2)),
        Insider("Пётр Линдквист", False, True, "CFO", d(2019, 1, 10), d(2026, 6, 2)),
        Insider("Ирина Белова", True, False, "", d(2020, 3, 1), d(2026, 3, 15)),
        Insider("Томас Рейес", True, False, "", d(2021, 5, 1), d(2026, 3, 15)),
    ])
    techno = Target("ТехноСфера", [
        pos("ТехноСфера", d(2011, 1, 1)),
        Affiliation("board", "ТехноСфера", normalize_org("ТехноСфера"), Period(d(2011, 1, 1), None), "")],
        kind="company")
    sokolova = Target("Мария Соколова", [
        Affiliation("education", "НИУ ВШЭ", normalize_org("НИУ ВШЭ"), Period(d(2010, 9, 1), d(2014, 6, 1)), "BSc"),
        Affiliation("position", "ТехноСфера", normalize_org("ТехноСфера"), Period(d(2018, 6, 1), None), "CTO")],
        kind="person", works=[
        person_work("RU-W1", "Ранжирование путей знакомства в профессиональных сетях", 2023,
                    ("Анна Орлова", ["НИУ ВШЭ"]), ("Виктор Галеев", ["ТехноСфера"]), ("Полина Нечаева", ["НИУ ВШЭ"])),
        person_work("RU-W2", "Noisy-OR для слабых социальных связей", 2024,
                    ("Анна Орлова", ["НИУ ВШЭ"]), ("Леонид Брандт", [])),
        person_work("RU-W3", "Тёплые знакомства в масштабе", 2022,
                    ("Виктор Галеев", ["ТехноСфера"]), ("Семён Окунев", ["ТехноСфера"])),
    ])
    globex = Target("Глобекс Корпорация", [pos("Глобекс Корпорация", d(2009, 1, 1))], kind="company")
    targets = {"volga": volga, "techno": techno, "sokolova": sokolova, "globex_ru": globex}
    for t in targets.values():
        t.fictional = True
    return specs, targets


def _assign_ru_slugs(specs: list[Spec]) -> None:
    seen: dict[str, int] = {}
    for s in specs:
        base = _ru_slug(s.first, s.last)
        seen[base] = seen.get(base, 0) + 1
        s.slug = base + (f"-{seen[base]}" if seen[base] > 1 else "")


def _generate_ru(out: Path, *, seed: int, contacts: int) -> dict:
    rnd = random.Random(seed)
    specs, targets = _ru_specs(random.Random(seed * 1000 + 1), contacts)
    _assign_ru_slugs(specs)

    export = out / "export"
    export.mkdir(parents=True, exist_ok=True)
    (out / "targets").mkdir(exist_ok=True)
    owner_url = f"https://www.linkedin.com/in/{_ru_slug(*RU_OWNER)}/"
    url = lambda s: f"https://www.linkedin.com/in/{s.slug}/"  # noqa: E731

    _write_csv(export / "Profile.csv",
               ["First Name", "Last Name", "Maiden Name", "Address", "Birth Date", "Headline",
                "Summary", "Industry", "Zip Code", "Geo Location", "Twitter Handles", "Websites",
                "Instant Messengers"],
               [[RU_OWNER[0], RU_OWNER[1], "", "", "", "Research Engineer", "СИНТЕТИЧЕСКИЙ профиль (вымышлен)",
                 "Information Technology", "", "Москва", "", "", ""]])
    _write_csv(export / "Positions.csv",
               ["Company Name", "Title", "Description", "Location", "Started On", "Finished On"],
               [["Волга-Банк", "Analyst", "", "Москва", "Jan 2016", "Dec 2020"],
                ["ТехноСфера", "Research Engineer", "", "Москва", "Jan 2021", ""]])
    _write_csv(export / "Education.csv",
               ["School Name", "Start Date", "End Date", "Notes", "Degree Name", "Activities"],
               [["НИУ ВШЭ", "2010", "2014", "", "BSc", ""]])
    _write_csv(export / "Connections.csv",
               ["First Name", "Last Name", "URL", "Email Address", "Company", "Position", "Connected On"],
               [[s.first, s.last, url(s), "", s.company, s.position, _fmt(s.connected, "%d %b %Y")]
                for s in specs],
               preamble='Notes:\n"Синтетический экспорт: все данные вымышлены."\n\n')

    messages, invites = [], []
    for s in specs:
        for k in range(s.messages):
            sent = (RU_TODAY - timedelta(days=1)
                    if s.last_msg and s.last_msg.year == RU_TODAY.year else s.last_msg)
            d = date(sent.year, max(1, sent.month - (k % 3)), max(1, sent.day - k % 7)) if sent else RU_TODAY
            mine = k % 2 == 0
            messages.append([f"conv-{s.slug}", "", RU_OWNER[0] if mine else s.first,
                             owner_url if mine else url(s), s.first if mine else RU_OWNER[0],
                             url(s) if mine else owner_url, d.strftime("%Y-%m-%d 10:00:00 UTC"),
                             "", "(синтетическое сообщение)", "INBOX"])
        if s.invited:
            invites.append([RU_OWNER[0], s.first, s.connected.strftime("%Y-%m-%d"), "", "OUTGOING",
                            owner_url, url(s)])
    _write_csv(export / "Messages.csv",
               ["CONVERSATION ID", "CONVERSATION TITLE", "FROM", "SENDER PROFILE URL", "TO",
                "RECIPIENT PROFILE URLS", "DATE", "SUBJECT", "CONTENT", "FOLDER"], messages)
    _write_csv(export / "Invitations.csv",
               ["From", "To", "Sent At", "Message", "Direction", "inviterProfileUrl", "inviteeProfileUrl"],
               invites)

    enrich_rows = [[s.slug, kind, name, _fmt(a, "%Y-%m"), _fmt(b, "%Y-%m"), role]
                   for s in specs for kind, name, a, b, role in s.history]
    _write_csv(out / "enrichment.csv", ["person_id", "kind", "name", "start", "end", "role"], enrich_rows)

    for key, target in targets.items():
        save_target(target, out / "targets" / f"{key}.json")
    (out / "demo_scenarios.json").write_text(
        json.dumps(RU_SCENARIOS, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
    _write_export_zip(export, out / "linkedin_export_ru.zip")

    network = build_network(export, out / "enrichment.csv")
    by_slug = {s.slug: s for s in specs}
    for contact in network.contacts.values():
        spec = by_slug[contact.id]
        if spec.works:
            contact.works = list(spec.works)
    save_network(network, out / "network.json")

    scenarios = {s.slug: {"tag": s.tag, "note": s.note} for s in specs}
    (out / "scenarios.json").write_text(
        json.dumps(scenarios, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
    (out / "DISCLAIMER.md").write_text(RU_DISCLAIMER, encoding="utf-8", newline="\n")
    return {"contacts": len(specs), "messages": len(messages), "invitations": len(invites),
            "scenarios": sorted({s.tag for s in specs}), "profile": "ru"}
