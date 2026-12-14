"""Генератор архитектурной презентации Intro-Path Discovery в формате PPTX (16:9).

Запуск:
    .\\.venv\\Scripts\\python scripts\\build_architecture_deck.py

Результат:
    docs/Intro_Path_Agent_Architecture.pptx
"""

from __future__ import annotations

from pathlib import Path
import re

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.util import Inches, Pt

ROOT = Path(__file__).resolve().parents[1]
OUT_PATH = ROOT / "docs" / "Intro_Path_Agent_Architecture.pptx"
NOTES_MD_PATH = ROOT / "docs" / "Intro_Path_Agent_Speaker_Notes.md"

# --------------------------------------------------------------------------- Палитра и типографика
FONT_MAIN = "Segoe UI"
FONT_MONO = "Consolas"

NAVY = RGBColor(0x0F, 0x17, 0x2A)       # #0F172A — глубокий тёмно-синий (Hero / заголовки)
NAVY_SOFT = RGBColor(0x1E, 0x29, 0x3B)  # #1E293B — карточки на тёмном фоне
BG_LIGHT = RGBColor(0xF8, 0xFA, 0xFC)   # #F8FAFC — чистый светлый холст
WHITE = RGBColor(0xFF, 0xFF, 0xFF)
BORDER = RGBColor(0xCB, 0xD5, 0xE1)     # #CBD5E1
DIVIDER = RGBColor(0xE2, 0xE8, 0xF0)    # #E2E8F0

INK = RGBColor(0x0F, 0x17, 0x2A)
SLATE = RGBColor(0x33, 0x41, 0x55)
MUTED = RGBColor(0x64, 0x74, 0x8B)
LIGHT_TEXT = RGBColor(0xE2, 0xE8, 0xF0)

BLUE = RGBColor(0x25, 0x63, 0xEB)       # Harness / Control Flow
BLUE_SOFT = RGBColor(0xEF, 0xF6, 0xFF)
BLUE_MID = RGBColor(0xBF, 0xDB, 0xFE)

TEAL = RGBColor(0x05, 0x96, 0x69)       # Read-Only MCP / PASS / Verified
TEAL_SOFT = RGBColor(0xEC, 0xFD, 0xF5)
TEAL_MID = RGBColor(0xA7, 0xF3, 0xD0)

AMBER = RGBColor(0xD9, 0x77, 0x06)      # HITL / Cooldown / Warning
AMBER_SOFT = RGBColor(0xFF, 0xFB, 0xEB)
AMBER_MID = RGBColor(0xFD, 0xE6, 0x8A)

RED = RGBColor(0xDC, 0x26, 0x26)        # Guardrails / OWASP ASI06 / EchoLeak
RED_SOFT = RGBColor(0xFE, 0xF2, 0xF2)
RED_MID = RGBColor(0xFE, 0xCA, 0xCA)

PURPLE = RGBColor(0x7C, 0x3A, 0xED)     # LLM / Orchestration / Memory
PURPLE_SOFT = RGBColor(0xF5, 0xF3, 0xFF)
PURPLE_MID = RGBColor(0xDD, 0xD6, 0xFE)

TOTAL_SLIDES = 13


# --------------------------------------------------------------------------- Базовые примитивы
def set_slide_bg(slide, color: RGBColor) -> None:
    fill = slide.background.fill
    fill.solid()
    fill.fore_color.rgb = color


def add_rect(
    slide,
    x: float,
    y: float,
    w: float,
    h: float,
    *,
    fill: RGBColor = WHITE,
    border: RGBColor | None = BORDER,
    border_pt: float = 1.0,
    rounded: bool = False,
):
    shape_type = MSO_SHAPE.ROUNDED_RECTANGLE if rounded else MSO_SHAPE.RECTANGLE
    shp = slide.shapes.add_shape(shape_type, Inches(x), Inches(y), Inches(w), Inches(h))
    if rounded and len(shp.adjustments) > 0:
        shp.adjustments[0] = 0.05
    shp.shadow.inherit = False
    shp.fill.solid()
    shp.fill.fore_color.rgb = fill
    if border is None:
        shp.line.fill.background()
    else:
        shp.line.color.rgb = border
        shp.line.width = Pt(border_pt)
    return shp


_CODE_SPAN_RE = re.compile(r"`([^`]+)`")


def _append_rich_runs(
    p,
    text: str,
    *,
    size: float,
    color: RGBColor,
    bold: bool = False,
    italic: bool = False,
    font: str = FONT_MAIN,
    code_color: RGBColor | None = None,
) -> None:
    """Рендерит текст, автоматически оформляя `code`-фрагменты шрифтом Consolas без сырых бэктиков."""
    pos = 0
    c_col = code_color if code_color is not None else (BLUE_MID if color in (WHITE, LIGHT_TEXT) else BLUE)
    for m in _CODE_SPAN_RE.finditer(text):
        if m.start() > pos:
            r = p.add_run()
            r.text = text[pos:m.start()]
            r.font.name = font
            r.font.size = Pt(size)
            r.font.bold = bold
            r.font.italic = italic
            r.font.color.rgb = color
        rc = p.add_run()
        rc.text = m.group(1)
        rc.font.name = FONT_MONO
        rc.font.size = Pt(max(8.0, size - 0.6))
        rc.font.bold = True if bold else False
        rc.font.color.rgb = c_col
        pos = m.end()
    if pos < len(text):
        r = p.add_run()
        r.text = text[pos:]
        r.font.name = font
        r.font.size = Pt(size)
        r.font.bold = bold
        r.font.italic = italic
        r.font.color.rgb = color


def add_textbox(
    slide,
    x: float,
    y: float,
    w: float,
    h: float,
    text: str,
    *,
    size: float = 12,
    bold: bool = False,
    italic: bool = False,
    color: RGBColor = INK,
    font: str = FONT_MAIN,
    align=PP_ALIGN.LEFT,
    valign=MSO_ANCHOR.TOP,
    line_spacing: float = 1.15,
):
    tb = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(h))
    tf = tb.text_frame
    tf.word_wrap = True
    tf.vertical_anchor = valign
    tf.margin_left = Inches(0.04)
    tf.margin_right = Inches(0.04)
    tf.margin_top = Inches(0.02)
    tf.margin_bottom = Inches(0.02)
    for idx, line in enumerate(text.split("\n")):
        p = tf.paragraphs[0] if idx == 0 else tf.add_paragraph()
        p.alignment = align
        p.line_spacing = line_spacing
        _append_rich_runs(p, line, size=size, color=color, bold=bold, italic=italic, font=font)
    return tb


def add_bullets(
    slide,
    x: float,
    y: float,
    w: float,
    h: float,
    items: list[tuple[str, str] | str],
    *,
    size: float = 11.5,
    color: RGBColor = SLATE,
    lead_color: RGBColor = INK,
    bullet_char: str = "• ",
    space_after: float = 5.0,
    line_spacing: float = 1.15,
):
    tb = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(h))
    tf = tb.text_frame
    tf.word_wrap = True
    tf.margin_left = Inches(0.04)
    tf.margin_right = Inches(0.04)
    tf.margin_top = Inches(0.02)
    tf.margin_bottom = Inches(0.02)
    for idx, item in enumerate(items):
        p = tf.paragraphs[0] if idx == 0 else tf.add_paragraph()
        p.space_after = Pt(space_after)
        p.line_spacing = line_spacing
        if isinstance(item, tuple):
            lead, rest = item
            _append_rich_runs(p, f"{bullet_char}{lead}", size=size, color=lead_color, bold=True)
            if rest:
                _append_rich_runs(p, rest, size=size, color=color, bold=False)
        else:
            _append_rich_runs(p, f"{bullet_char}{item}", size=size, color=color, bold=False)
    return tb


def add_pill(
    slide,
    x: float,
    y: float,
    w: float,
    h: float,
    text: str,
    *,
    bg: RGBColor = BLUE_SOFT,
    fg: RGBColor = BLUE,
    border: RGBColor | None = None,
    size: float = 9.5,
    font: str = FONT_MAIN,
):
    shp = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(x), Inches(y), Inches(w), Inches(h))
    if len(shp.adjustments) > 0:
        shp.adjustments[0] = 0.45
    shp.shadow.inherit = False
    shp.fill.solid()
    shp.fill.fore_color.rgb = bg
    if border is None:
        shp.line.fill.background()
    else:
        shp.line.color.rgb = border
        shp.line.width = Pt(0.75)
    tf = shp.text_frame
    tf.word_wrap = False
    tf.vertical_anchor = MSO_ANCHOR.MIDDLE
    tf.margin_left = Inches(0.06)
    tf.margin_right = Inches(0.06)
    tf.margin_top = Inches(0.01)
    tf.margin_bottom = Inches(0.01)
    p = tf.paragraphs[0]
    p.alignment = PP_ALIGN.CENTER
    r = p.add_run()
    r.text = text
    r.font.name = font
    r.font.size = Pt(size)
    r.font.bold = True
    r.font.color.rgb = fg
    return shp


def add_arrow(
    slide,
    x: float,
    y: float,
    w: float,
    h: float,
    *,
    direction: str = "right",
    color: RGBColor = BLUE,
):
    mapping = {
        "right": MSO_SHAPE.RIGHT_ARROW,
        "down": MSO_SHAPE.DOWN_ARROW,
        "left": MSO_SHAPE.LEFT_ARROW,
        "up": MSO_SHAPE.UP_ARROW,
    }
    shp = slide.shapes.add_shape(mapping[direction], Inches(x), Inches(y), Inches(w), Inches(h))
    shp.shadow.inherit = False
    shp.fill.solid()
    shp.fill.fore_color.rgb = color
    shp.line.fill.background()
    return shp


def add_node_box(
    slide,
    x: float,
    y: float,
    w: float,
    h: float,
    title: str,
    subtitle: str = "",
    *,
    fill: RGBColor = WHITE,
    border: RGBColor = BLUE,
    title_color: RGBColor = INK,
    sub_color: RGBColor = SLATE,
    title_size: float = 11.5,
    sub_size: float = 9.5,
    border_pt: float = 1.25,
):
    shp = add_rect(slide, x, y, w, h, fill=fill, border=border, border_pt=border_pt, rounded=True)
    tf = shp.text_frame
    tf.word_wrap = True
    tf.vertical_anchor = MSO_ANCHOR.MIDDLE
    tf.margin_left = Inches(0.08)
    tf.margin_right = Inches(0.08)
    tf.margin_top = Inches(0.04)
    tf.margin_bottom = Inches(0.04)
    p0 = tf.paragraphs[0]
    p0.alignment = PP_ALIGN.CENTER
    r0 = p0.add_run()
    r0.text = title
    r0.font.name = FONT_MAIN
    r0.font.size = Pt(title_size)
    r0.font.bold = True
    r0.font.color.rgb = title_color
    if subtitle:
        p1 = tf.add_paragraph()
        p1.alignment = PP_ALIGN.CENTER
        p1.space_before = Pt(2)
        r1 = p1.add_run()
        r1.text = subtitle
        r1.font.name = FONT_MAIN
        r1.font.size = Pt(sub_size)
        r1.font.color.rgb = sub_color
    return shp


def add_card(
    slide,
    x: float,
    y: float,
    w: float,
    h: float,
    *,
    title: str,
    accent: RGBColor = BLUE,
    bg: RGBColor = WHITE,
    border: RGBColor = BORDER,
    items: list[tuple[str, str] | str] | None = None,
    body: str = "",
    badge: str = "",
    title_size: float = 12.2,
    body_size: float = 10.6,
    accent_side: str = "top",
    bullet_char: str = "• ",
):
    add_rect(slide, x, y, w, h, fill=bg, border=border, border_pt=1.0, rounded=True)
    if accent_side == "top":
        add_rect(slide, x + 0.04, y + 0.02, w - 0.08, 0.07, fill=accent, border=None, rounded=False)
        tx, ty, tw = x + 0.16, y + 0.15, w - 0.32
    else:
        add_rect(slide, x + 0.02, y + 0.06, 0.08, h - 0.12, fill=accent, border=None, rounded=False)
        tx, ty, tw = x + 0.22, y + 0.12, w - 0.34

    badge_w = 1.32 if badge else 0.0
    title_w = tw - (badge_w + 0.10 if badge else 0.0)
    plain_title = title.replace("`", "")
    # Оценка числа строк заголовка, чтобы контент никогда не наезжал на 2-строчный заголовок
    est_chars_per_line = max(12.0, title_w * 9.0 * (12.2 / title_size))
    title_lines = 2 if len(plain_title) > est_chars_per_line else 1
    title_h = 0.56 if title_lines == 2 else 0.34
    add_textbox(slide, tx, ty, title_w, title_h, title, size=title_size, bold=True, color=INK, line_spacing=1.10)
    if badge:
        add_pill(
            slide,
            x + w - badge_w - 0.14,
            ty + 0.02,
            badge_w,
            0.26,
            badge,
            bg=BG_LIGHT,
            fg=accent,
            border=accent,
            size=8.2,
        )
    content_y = ty + title_h + 0.08
    content_h = max(0.3, (y + h) - content_y - 0.10)
    if body:
        add_textbox(slide, tx, content_y, tw, content_h, body, size=body_size, color=SLATE)
    elif items:
        add_bullets(slide, tx, content_y, tw, content_h, items, size=body_size, bullet_char=bullet_char, space_after=4.0)


def add_header(slide, slide_num: int, kicker: str, title: str, *, accent: RGBColor = BLUE) -> None:
    set_slide_bg(slide, BG_LIGHT)
    add_rect(slide, 0, 0, 13.333, 0.08, fill=accent, border=None)
    add_textbox(slide, 0.55, 0.18, 9.0, 0.24, kicker.upper(), size=9.5, bold=True, color=accent)
    add_textbox(slide, 0.55, 0.42, 12.2, 0.52, title, size=22, bold=True, color=INK)
    add_rect(slide, 0.55, 1.02, 12.23, 0.02, fill=DIVIDER, border=None)
    # Футер
    add_rect(slide, 0.55, 7.02, 12.23, 0.015, fill=DIVIDER, border=None)
    add_textbox(
        slide,
        0.55,
        7.08,
        9.5,
        0.28,
        "Intro-Path Discovery · Промышленная архитектура ИИ-агента (Anthropic · Meta · OWASP 2025–2026)",
        size=8.5,
        color=MUTED,
    )
    add_textbox(
        slide,
        11.2,
        7.08,
        1.58,
        0.28,
        f"Слайд {slide_num} / {TOTAL_SLIDES}",
        size=8.5,
        bold=True,
        color=SLATE,
        align=PP_ALIGN.RIGHT,
    )


def add_styled_table(
    slide,
    x: float,
    y: float,
    w: float,
    h: float,
    headers: list[str],
    rows: list[list[str]],
    *,
    col_widths: list[float] | None = None,
    header_bg: RGBColor = NAVY,
    font_size: float = 9.5,
):
    tbl_shape = slide.shapes.add_table(len(rows) + 1, len(headers), Inches(x), Inches(y), Inches(w), Inches(h))
    tbl = tbl_shape.table
    if col_widths:
        for i, cw in enumerate(col_widths):
            tbl.columns[i].width = Inches(cw)

    for c_idx, h_text in enumerate(headers):
        cell = tbl.cell(0, c_idx)
        cell.fill.solid()
        cell.fill.fore_color.rgb = header_bg
        cell.vertical_anchor = MSO_ANCHOR.MIDDLE
        p = cell.text_frame.paragraphs[0]
        p.alignment = PP_ALIGN.LEFT if c_idx <= 1 else PP_ALIGN.CENTER
        _append_rich_runs(p, h_text, size=font_size, color=WHITE, bold=True, code_color=BLUE_MID)

    for r_idx, row in enumerate(rows, start=1):
        bg = WHITE if r_idx % 2 == 1 else BG_LIGHT
        for c_idx, val in enumerate(row):
            cell = tbl.cell(r_idx, c_idx)
            cell.fill.solid()
            cell.fill.fore_color.rgb = bg
            cell.vertical_anchor = MSO_ANCHOR.MIDDLE
            p = cell.text_frame.paragraphs[0]
            p.alignment = PP_ALIGN.LEFT if c_idx <= 1 else PP_ALIGN.CENTER
            r = p.add_run()
            r.text = val
            r.font.name = FONT_MAIN
            r.font.size = Pt(font_size - 0.3)
            is_pass = "PASS" in val or "готово" in val or val == "Да"
            is_warn = "output_rejected" in val or "блок" in val
            r.font.bold = c_idx == 0 or is_pass
            r.font.color.rgb = TEAL if is_pass else (AMBER if is_warn else SLATE)
    return tbl_shape


# --------------------------------------------------------------------------- Слайды 1–12
def build_slide_1(prs: Presentation) -> None:
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    set_slide_bg(slide, NAVY)

    # Декоративные архитектурные акценты
    add_rect(slide, 0, 0, 13.333, 0.12, fill=BLUE, border=None)
    add_rect(slide, 0, 0.12, 4.4, 0.04, fill=TEAL, border=None)
    add_rect(slide, 9.1, 0.9, 3.65, 5.2, fill=NAVY_SOFT, border=BLUE, border_pt=1.0, rounded=True)

    # Правая мини-схема слоёв (визуальный якорь на титульном слайде)
    add_textbox(slide, 9.3, 1.08, 3.25, 0.32, "АРХИТЕКТУРНЫЙ СТЕК", size=10, bold=True, color=BLUE_MID, align=PP_ALIGN.CENTER)
    layers = [
        ("API · Streamlit · CLI", "Авторизация из токена", BLUE),
        ("AgentHarness (Код)", "Цикл · Бюджеты · Retry · HITL", PURPLE),
        ("Read-Only MCP", "JSON-RPC 2.0 · Web + PII Guard", TEAL),
        ("3-Tier Memory", "SQLite · Embeddings · ASI06", AMBER),
        ("Output Sanitizer & Evals", "EchoLeak · 22/22 PASS", RED),
    ]
    ly = 1.52
    for idx, (lbl, sub, col) in enumerate(layers):
        add_node_box(
            slide,
            9.35,
            ly,
            3.15,
            0.74,
            lbl,
            sub,
            fill=NAVY,
            border=col,
            title_color=WHITE,
            sub_color=LIGHT_TEXT,
            title_size=10.5,
            sub_size=8.8,
            border_pt=1.4,
        )
        if idx < len(layers) - 1:
            add_arrow(slide, 10.82, ly + 0.77, 0.20, 0.13, direction="down", color=col)
        ly += 0.92

    # Левая часть — Заголовок и позиционирование
    add_pill(slide, 0.70, 0.95, 4.45, 0.34, "НИУ ВШЭ · СБЕР · ПРОМЫШЛЕННЫЙ СТАНДАРТ 2025–2026", bg=NAVY_SOFT, fg=TEAL_MID, border=TEAL, size=9)
    add_textbox(slide, 0.70, 1.52, 8.0, 1.35, "Intro-Path Discovery\nАрхитектура ИИ-агента", size=38, bold=True, color=WHITE, line_spacing=1.08)
    add_textbox(
        slide,
        0.70,
        3.05,
        7.9,
        0.95,
        "Переход от «чат-бота с промптом» к инженерной системе, где детерминированный код (Harness) управляет моделью, правами, памятью и безопасностью.",
        size=16,
        color=LIGHT_TEXT,
        line_spacing=1.28,
    )

    # Ключевые метрики / KPI
    kpis = [
        ("22 / 22", "Evals PASS (Да/Нет)", TEAL),
        ("252+", "Автотестов pytest", BLUE),
        ("3 + 1", "Модели параллельно", PURPLE),
        ("0", "Утечек секретов / PII", AMBER),
    ]
    kx = 0.70
    for val, cap, col in kpis:
        add_rect(slide, kx, 4.42, 1.88, 1.12, fill=NAVY_SOFT, border=col, border_pt=1.2, rounded=True)
        add_textbox(slide, kx + 0.10, 4.54, 1.68, 0.48, val, size=24, bold=True, color=WHITE, align=PP_ALIGN.CENTER)
        add_textbox(slide, kx + 0.08, 5.06, 1.72, 0.38, cap, size=9.5, color=LIGHT_TEXT, align=PP_ALIGN.CENTER)
        kx += 2.02

    add_textbox(
        slide,
        0.70,
        6.55,
        11.8,
        0.4,
        "Стек: Python 3.12 · FastAPI · Streamlit · SQLite · MCP (JSON-RPC 2.0) · RouterAI (GigaChat 4, Qwen 4 Max, GPT-5.4) + Sber GigaChat-2-Max",
        size=10.5,
        color=MUTED,
    )


def build_slide_2(prs: Presentation) -> None:
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    add_header(slide, 2, "01 · Проблема и сдвиг парадигмы", "Почему нужен Harness, а не «чат-бот с промптом»")

    # Левая карточка — доменная задача и риски
    add_card(
        slide,
        0.55,
        1.22,
        5.85,
        5.55,
        title="Доменная задача и поверхность угроз",
        accent=RED,
        badge="Rule of Two",
        items=[
            ("Цель продукта: ", "находить сильные пути знакомства к нужной компании/человеку по экспорту LinkedIn (1500+ контактов), SEC EDGAR, OpenAlex и свежим новостям."),
            ("Высокорисковый контур (Meta Rule of Two): ", "в одной сессии агент одновременно видит:"),
            ("  (A) Недоверенный текст — ", "чужие профили, веб-страницы и описания компаний (риск косвенной Prompt Injection)."),
            ("  (B) Приватные данные — ", "личную сеть контактов и историю переписки пользователя (риск утечки PII и EchoLeak)."),
            ("  (C) Действия во внешний мир — ", "черновики писем, календарные встречи `.ics` и долгосрочную память."),
            ("Главный принцип безопасности: ", "«Считайте, что модель уже попытались обмануть». Запреты в промпте не работают — границы строятся в коде."),
        ],
        body_size=11.0,
    )

    # Правая часть — сравнение «Чат-бот» vs «Промышленный Harness»
    add_card(
        slide,
        6.68,
        1.22,
        6.10,
        2.45,
        title="Наивный подход: «LLM управляет всем»",
        accent=MUTED,
        bg=WHITE,
        badge="Антипаттерн",
        items=[
            ("Промпт вместо контракта: ", "модель сама подставляет `user_id`, вызывает API и решает, одобрено ли действие."),
            ("Неконтролируемый контекст: ", "сырые выгрузки забивают окно, модель галлюцинирует числа и контакты."),
            ("Хрупкость: ", "нет retry на пустые ответы, нет чекпойнтов, нет автоматических регрессионных evals."),
        ],
        body_size=10.5,
    )

    add_card(
        slide,
        6.68,
        3.86,
        6.10,
        2.91,
        title="Наш стандарт: «Код (Harness) управляет LLM»",
        accent=BLUE,
        bg=BLUE_SOFT,
        border=BLUE,
        badge="2025–2026",
        items=[
            ("1 шаг из 7 — модель, 6 из 7 — код: ", "Harness собирает контекст, валидирует JSON Schema, считает лимиты и санитизирует ответ."),
            ("Разделение прав: ", "Read-Only MCP изолирует секреты и PII; Write-действия живут только в Harness за HITL."),
            ("Воспроизводимость и аудит: ", "SQLite Checkpoints & Traces на каждом шаге + 22 YAML-сценария регрессии."),
        ],
        body_size=10.6,
    )


def build_slide_3(prs: Presentation) -> None:
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    add_header(slide, 3, "02 · Высокоуровневая архитектура", "Слоистая архитектура системы Intro-Path Discovery (End-to-End)")

    # 5 горизонтальных слоёв — чёткая инженерная схема
    # Слой 1: Entrypoints
    add_rect(slide, 0.55, 1.18, 12.23, 0.92, fill=BLUE_SOFT, border=BLUE, rounded=True)
    add_textbox(slide, 0.70, 1.24, 2.25, 0.78, "СЛОЙ 1 · ВХОД\nИ АВТОРИЗАЦИЯ", size=9.5, bold=True, color=BLUE, valign=MSO_ANCHOR.MIDDLE)
    add_node_box(slide, 3.05, 1.28, 3.05, 0.72, "FastAPI Service (service.py)", "/runs · /confirm · /resume · /memory · /outreach", fill=WHITE, border=BLUE, title_size=10, sub_size=8.3)
    add_node_box(slide, 6.28, 1.28, 3.15, 0.72, "Streamlit UI (app.py)", "4 вкладки сценариев · Чат 3+1 моделей · Память", fill=WHITE, border=BLUE, title_size=10, sub_size=8.3)
    add_node_box(slide, 9.60, 1.28, 3.02, 0.72, "CLI & Eval Runner (cli.py)", "agent · evals · mcp-server · auth из токена", fill=WHITE, border=BLUE, title_size=10, sub_size=8.3)

    add_arrow(slide, 6.54, 2.13, 0.24, 0.16, direction="down", color=BLUE)

    # Слой 2: AgentHarness
    add_rect(slide, 0.55, 2.33, 12.23, 1.32, fill=PURPLE_SOFT, border=PURPLE, border_pt=1.5, rounded=True)
    add_textbox(slide, 0.70, 2.40, 2.25, 1.18, "СЛОЙ 2 · HARNESS\n(harness.py, loop.py)", size=9.5, bold=True, color=PURPLE, valign=MSO_ANCHOR.MIDDLE)
    h_boxes = [
        ("Context & Spotlighting", "<data-rand> + low-prio mem"),
        ("Router & Workflows", "5 паттернов Anthropic"),
        ("LLM Adapter + Retry", "RouterAI · GigaChat · Backoff"),
        ("Budgets & Taint", "Токены · ₽ · Rule of Two"),
        ("Output Sanitizer", "EchoLeak · Decimal · Secrets"),
    ]
    hx = 3.05
    for title, sub in h_boxes:
        add_node_box(slide, hx, 2.48, 1.82, 1.00, title, sub, fill=WHITE, border=PURPLE, title_size=9.5, sub_size=8.0)
        hx += 1.93

    # Стрелки вниз на два параллельных контура (Read-Only MCP и Action Layer)
    add_arrow(slide, 3.80, 3.68, 0.24, 0.16, direction="down", color=TEAL)
    add_arrow(slide, 9.50, 3.68, 0.24, 0.16, direction="down", color=AMBER)

    # Слой 3: Левый — Read-Only MCP, Правый — Action Layer (HITL)
    add_rect(slide, 0.55, 3.88, 6.55, 1.38, fill=TEAL_SOFT, border=TEAL, border_pt=1.4, rounded=True)
    add_textbox(slide, 0.70, 3.94, 6.25, 0.28, "СЛОЙ 3A · READ-ONLY MCP SERVER (JSON-RPC 2.0 / stdio · БЕЗ СЕКРЕТОВ)", size=9.2, bold=True, color=TEAL)
    mcp_tools = [
        ("enrich_target", "SEC EDGAR · OpenAlex"),
        ("find_intro_paths", "2/3-хоп · Noisy-OR"),
        ("web_search", "Why Now? + PII Guard"),
        ("check_availability", "Слоты календаря"),
    ]
    mx = 0.70
    for title, sub in mcp_tools:
        add_node_box(slide, mx, 4.28, 1.50, 0.86, title, sub, fill=WHITE, border=TEAL, title_size=9.2, sub_size=7.8)
        mx += 1.58

    add_rect(slide, 7.28, 3.88, 5.50, 1.38, fill=AMBER_SOFT, border=AMBER, border_pt=1.4, rounded=True)
    add_textbox(slide, 7.42, 3.94, 5.22, 0.28, "СЛОЙ 3B · ACTION LAYER (ТОЛЬКО В HARNESS + HITL /confirm)", size=9.2, bold=True, color=AMBER)
    act_tools = [
        ("request_introduction", "Outbox JSON + Kit"),
        ("schedule_meeting", "RFC 5545 .ics + Followup"),
        ("save_meeting_brief", "data/notes/ (no ../)"),
    ]
    ax = 7.42
    for title, sub in act_tools:
        add_node_box(slide, ax, 4.28, 1.66, 0.86, title, sub, fill=WHITE, border=AMBER, title_size=9.0, sub_size=7.8)
        ax += 1.76

    add_arrow(slide, 6.54, 5.29, 0.24, 0.16, direction="down", color=SLATE)

    # Слой 4: Persistence (SQLite & Local Files)
    add_rect(slide, 0.55, 5.49, 12.23, 1.34, fill=NAVY, border=NAVY, rounded=True)
    add_textbox(slide, 0.70, 5.56, 2.25, 1.18, "СЛОЙ 4 · ДАННЫЕ\nИ PERSISTENCE", size=9.5, bold=True, color=BLUE_MID, valign=MSO_ANCHOR.MIDDLE)
    db_boxes = [
        ("CheckpointStore", "Пошаговый AgentState + Traces"),
        ("MemoryStore (ASI06)", "SQLite + 256-d numpy cosine"),
        ("OutreachTracker", "CRM-статусы + Cooldown 14 дн."),
        ("CalendarStore & Outbox", "meetings SQLite · .ics · notes"),
    ]
    dx = 3.05
    for title, sub in db_boxes:
        add_node_box(slide, dx, 5.65, 2.28, 1.00, title, sub, fill=NAVY_SOFT, border=BLUE, title_color=WHITE, sub_color=LIGHT_TEXT, title_size=9.8, sub_size=8.2)
        dx += 2.41


def build_slide_4(prs: Presentation) -> None:
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    add_header(slide, 4, "03 · Анатомия AgentHarness", "Цикл управления: 6 шагов детерминированного кода вокруг 1 шага модели")

    # Верхняя горизонтальная цепочка из 7 шагов
    steps = [
        ("1. Init", "client_id из токена\nCheckpoint #1", BLUE, False),
        ("2. Memory", "Retrieval SQLite\nlow-priority XML", TEAL, False),
        ("3. Route", "RequestRouter\nWorkflow vs Agent", BLUE, False),
        ("4. MCP Read", "Spotlighting\n<data-rand>", TEAL, False),
        ("5. LLM Step", "Решение модели\n+ Harness Retry", PURPLE, True),
        ("6. Guard", "Schema · Rule of 2\nHITL pending", AMBER, False),
        ("7. Output", "EchoLeak · Decimal\nFinal Checkpoint", RED, False),
    ]
    sx = 0.55
    for idx, (t, sub, col, is_llm) in enumerate(steps):
        bg = PURPLE_SOFT if is_llm else WHITE
        add_node_box(
            slide,
            sx,
            1.35,
            1.56,
            1.32,
            t,
            sub,
            fill=bg,
            border=col,
            title_color=col if not is_llm else PURPLE,
            title_size=11,
            sub_size=8.6,
            border_pt=2.2 if is_llm else 1.2,
        )
        if is_llm:
            add_pill(slide, sx + 0.16, 1.15, 1.24, 0.24, "ТОЛЬКО ЗДЕСЬ LLM", bg=PURPLE, fg=WHITE, size=7.8)
        if idx < len(steps) - 1:
            add_arrow(slide, sx + 1.59, 1.91, 0.16, 0.20, direction="right", color=MUTED)
        sx += 1.78

    # 3 нижние инженерные карточки
    add_card(
        slide,
        0.55,
        2.98,
        3.90,
        3.82,
        title="Жёсткие лимиты в коде",
        accent=RED,
        badge="BudgetState",
        items=[
            ("Рекурсия и вызовы: ", "`max_steps = 8`, `max_tool_calls = 10`, `max_repeated_calls = 2` (защита от зацикливания)."),
            ("Токены и деньги: ", "`max_total_tokens = 64 000`, `max_cost_rub = 50 ₽` с оценкой стоимости входа/выхода."),
            ("Время и размер: ", "`max_run_duration_s = 180 с`, `tool_timeout_s = 20 с`, `result_max_chars = 6000`."),
            ("Инвариант: ", "проверка `budget.check_limits()` до и после каждого шага — модель не может обойти лимит."),
        ],
        body_size=10.2,
    )

    add_card(
        slide,
        4.71,
        2.98,
        3.90,
        3.82,
        title="Технические повторы (Retry)",
        accent=BLUE,
        badge="loop.py",
        items=[
            ("Классификация `LLMError`: ", "флаг `retryable=True` для `choices=[]` / пустого `content`, `429`, `5xx`, таймаутов и обрывов сети."),
            ("Без лишних повторов: ", "`401/403`, невалидные `4xx`, TLS-ошибки и конец сценария помечены `retryable=False`."),
            ("Backoff + контроль бюджета: ", "до `llm_max_retries = 3` повторов (`0.5 → 1.0 → 2.0 с`) с проверкой лимита времени."),
            ("Наблюдаемость: ", "каждый повтор фиксируется в `TraceSpan` (`attempt`, `will_retry`) и виден в UI в реальном времени."),
        ],
        body_size=10.2,
    )

    add_card(
        slide,
        8.88,
        2.98,
        3.90,
        3.82,
        title="Checkpoints и Resume",
        accent=TEAL,
        badge="SQLite",
        items=[
            ("Состояние вне чата: ", "`AgentState` (Pydantic `extra='forbid'`): `run_id`, `phase`, `step_counter`, `taint`, `budget`, `actions`."),
            ("Пошаговый снимок: ", "сохраняется в таблицу `checkpoints` после каждой фазы (`init → enriched → searched → analyzed → finalized`)."),
            ("Переживает рестарт: ", "`POST /runs/{id}/resume` поднимает последний чекпойнт и доигрывает прерванный запуск."),
            ("Журнал аудита: ", "таблица `traces` хранит длительность, токены, стоимость и статус каждого шага для evals."),
        ],
        body_size=10.3,
    )


def build_slide_5(prs: Presentation) -> None:
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    add_header(slide, 5, "04 · Оркестрация Workflow-first", "5 паттернов оркестрации Anthropic в production-коде")

    add_pill(
        slide,
        0.55,
        1.16,
        12.23,
        0.38,
        "Золотое правило Anthropic: начинайте с детерминированного Workflow (код задаёт порядок), переходите к Autonomous Agent только при необходимости",
        bg=BLUE_SOFT,
        fg=BLUE,
        border=BLUE_MID,
        size=10.5,
    )

    # 5 структурированных карточек (3 сверху, 2 широкие снизу)
    add_card(
        slide,
        0.55,
        1.72,
        3.90,
        2.42,
        title="1. Роутер (Router)",
        accent=BLUE,
        badge="orchestration.py",
        items=[
            ("Классификация запроса: ", "направляет в `search_workflow`, `search_and_draft`, `preference_update`, `out_of_scope` или `autonomous_agent`."),
            ("Экономия бюджета: ", "простые запросы и сохранение предпочтений не тратят лишние ходы LLM."),
        ],
        body_size=10.3,
    )

    add_card(
        slide,
        4.71,
        1.72,
        3.90,
        2.42,
        title="2. Цепочка (Chaining)",
        accent=TEAL,
        badge="harness.py",
        items=[
            ("Жёсткий пайплайн фаз: ", "`Enrich → Search → Subagent Analyze → Draft → Output Check → Synthesize`."),
            ("Кодовые гейты: ", "на каждом переходе проверяются ошибки сервисов, бюджет и чекпойнты."),
        ],
        body_size=10.3,
    )

    add_card(
        slide,
        8.88,
        1.72,
        3.90,
        2.42,
        title="3. Параллельные чтения",
        accent=PURPLE,
        badge="ThreadPool",
        items=[
            ("`run_parallel_reads`: ", "одновременный поиск 2-хоповых путей и 3-хоповых цепочек через знакомых."),
            ("Синхронный сбор разведки: ", "SEC EDGAR / OpenAlex + MCP `web_search` (`Why Now?`) выполняются без лишних шагов."),
        ],
        body_size=10.3,
    )

    add_card(
        slide,
        0.55,
        4.32,
        5.96,
        2.50,
        title="4. Субагенты и Handoff",
        accent=AMBER,
        badge="subagents.py",
        items=[
            ("`NetworkAnalystSubagent` (Read-Only): ", "работает в чистом окне без истории чата, сжимает сырые данные 1500 контактов + CRM Cooldown + Web Intel в компактный `NetworkAnalysisBrief`."),
            ("Принцип «Читать могут многие, действует один»: ", "у аналитика физически нет write-инструментов; он передаёт в `DraftingSpecialistAgent` только верифицированный `HandoffBrief`."),
            ("Авто-переключение на Plan B: ", "если лучший посредник в 14-дневном Cooldown — субагент автоматически выбирает запасного кандидата."),
        ],
        body_size=10.1,
    )

    add_card(
        slide,
        6.78,
        4.32,
        6.00,
        2.50,
        title="5. Генератор и Оценщик (Evaluator–Optimizer)",
        accent=RED,
        badge="DraftEvaluator",
        items=[
            ("Цикл проверки черновика: ", "`DraftingSpecialistAgent` генерирует Double Opt-In Outreach Kit → `DraftEvaluatorOptimizer` проверяет его по жёстким инвариантам."),
            ("Критерии отсева: ", "запрет выдуманных личных связей («мы вместе работали»), запрет EchoLeak-ссылок/секретов, соответствие роли и длины."),
            ("Самоисправление: ", "при нарушении оценщик возвращает структурированный фидбек и запускает итерацию доработки (до `max_eval_iterations = 2`)."),
        ],
        body_size=10.1,
    )


def build_slide_6(prs: Presentation) -> None:
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    add_header(slide, 6, "05 · MCP и Web Search", "Model Context Protocol (Read-Only) и гибридный Web Search с PII Leak Guard", accent=TEAL)

    # Левая половина: диаграмма MCP Host -> Client -> Server
    add_rect(slide, 0.55, 1.24, 6.20, 5.56, fill=WHITE, border=TEAL, border_pt=1.3, rounded=True)
    add_textbox(slide, 0.72, 1.36, 5.85, 0.34, "Архитектура изоляции MCP (JSON-RPC 2.0)", size=13.5, bold=True, color=TEAL)

    add_node_box(slide, 0.85, 1.82, 5.60, 0.92, "MCP Host — AgentHarness", "Видит только JSON-схемы и тексты ответов · Хранит Write-действия за HITL", fill=BLUE_SOFT, border=BLUE, title_size=11, sub_size=9)
    add_arrow(slide, 3.53, 2.78, 0.24, 0.22, direction="down", color=TEAL)
    add_textbox(slide, 3.90, 2.76, 2.55, 0.26, "JSON-RPC 2.0 (stdio / inprocess)", size=8.5, bold=True, color=TEAL)

    add_node_box(slide, 0.85, 3.06, 5.60, 0.82, "MCP Client — StdioMCPClient / InProcessMCPClient", "Таймауты · Валидация схем · Policy check по target scope", fill=TEAL_SOFT, border=TEAL, title_size=10.5, sub_size=8.8)
    add_arrow(slide, 3.53, 3.92, 0.24, 0.22, direction="down", color=TEAL)

    add_rect(slide, 0.85, 4.20, 5.60, 2.38, fill=NAVY, border=TEAL, rounded=True)
    add_textbox(slide, 1.02, 4.30, 5.26, 0.30, "READ-ONLY MCP SERVER (mcp_server.py — отдельный процесс)", size=9.8, bold=True, color=TEAL_MID)
    add_bullets(
        slide,
        1.02,
        4.64,
        5.26,
        1.85,
        [
            ("Только 4 инструмента чтения: ", "enrich_target · find_intro_paths · web_search · check_availability."),
            ("Изоляция секретов: ", "ключи SEC_USER_AGENT / Tavily / Brave живут внутри процесса; модель никогда их не видит."),
            ("Нет прав на запись: ", "попытка вызвать request_introduction через MCP отклоняется кодом протокола."),
        ],
        size=9.5,
        color=LIGHT_TEXT,
        lead_color=WHITE,
        space_after=4.0,
    )

    # Правая половина: гибридный Web Search + PII Leak Guard
    add_card(
        slide,
        7.02,
        1.24,
        5.76,
        2.78,
        title="Гибридный MCP `web_search` («Why Now?»)",
        accent=BLUE,
        badge="web_search.py",
        items=[
            ("1. Премиум-API (при наличии ключа): ", "Tavily / Brave Search — свежие деловые новости о целевой компании."),
            ("2. Открытый Live-поиск (без ключей): ", "DuckDuckGo + Wikipedia — работает «из коробки» в режиме `live`."),
            ("3. Офлайн-снимки (RU / Demo): ", "детерминированный fallback (`data/ru/web_snapshots/`, `data/demo/web_snapshots/`) для воспроизводимых evals."),
            ("Бизнес-ценность: ", "превращает сухое «представь меня» в актуальный повод (например, запуск Open API в Волга-Банке или ИИ-платформы в ТехноСфере)."),
        ],
        body_size=10.2,
    )

    add_card(
        slide,
        7.02,
        4.22,
        5.76,
        2.58,
        title="PII Leak Guard на границе Web Search",
        accent=RED,
        badge="Privacy Shield",
        items=[
            ("Угроза: ", "инъекция или ошибка модели может заставить отправить ФИО приватного контакта из LinkedIn в интернет-поисковик."),
            ("Защита в коде MCP: ", "перед отправкой запроса наружу сервер сверяет `query` со всеми именами контактов в `network.json`."),
            ("Результат: ", "запрос `'John Ternus Apple Inc'` мгновенно блокируется; наружу уходит только публичное имя цели `'Apple Inc'`."),
            ("Изоляция ссылок: ", "URL источников сохраняются отдельно в `state.web_sources` и не ломают EchoLeak-фильтр."),
        ],
        body_size=10.2,
    )


def build_slide_7(prs: Presentation) -> None:
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    add_header(slide, 7, "06 · Defense in Depth", "Многоуровневая защита (Guardrails): 5 эшелонов в коде Harness", accent=RED)

    layers = [
        ("СЛОЙ 1", "Spotlighting входа", "Чужой текст оборачивается в случайный тег `<data-a9f3…>`, экранируются закрывающие теги, вычищаются bidi/zero-width символы.", BLUE),
        ("СЛОЙ 2", "Изоляция аргументов", "`client_id`, `owner_id`, `network` и пути берутся только из токена/Session. В JSON Schema задано `additionalProperties: false`.", TEAL),
        ("СЛОЙ 3", "Правило двух (Meta)", "`TaintState` фиксирует (A) чтение недоверенных данных + (B) приватную сеть → автономная запись (C) запрещена на уровне политики.", PURPLE),
        ("СЛОЙ 4", "Human-in-the-Loop", "Любая запись создаёт инертную `pending`-карточку с `action_id`, TTL и ключом идемпотентности. Подтверждение — отдельным `/confirm`.", AMBER),
        ("СЛОЙ 5", "Output Sanitization", "`inspect_answer` блокирует EchoLeak (`![]()`, URL, HTML), секреты и неподтверждённые числа (`Decimal`) с безопасной диагностикой в UI.", RED),
    ]
    ly = 1.24
    for badge, title, desc, col in layers:
        add_rect(slide, 0.55, ly, 12.23, 0.96, fill=WHITE, border=BORDER, rounded=True)
        add_rect(slide, 0.57, ly + 0.04, 0.10, 0.88, fill=col, border=None)
        add_pill(slide, 0.82, ly + 0.28, 1.15, 0.38, badge, bg=col, fg=WHITE, size=9.5)
        add_textbox(slide, 2.15, ly + 0.26, 2.55, 0.44, title, size=13, bold=True, color=INK, valign=MSO_ANCHOR.MIDDLE)
        add_textbox(slide, 4.82, ly + 0.14, 7.75, 0.68, desc, size=10.8, color=SLATE, valign=MSO_ANCHOR.MIDDLE)
        ly += 1.12


def build_slide_8(prs: Presentation) -> None:
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    add_header(slide, 8, "07 · Архитектура памяти и OWASP ASI06", "3-уровневая память агента и защита от отравления памяти", accent=PURPLE)

    # 3 колонки — 3 уровня памяти
    add_card(
        slide,
        0.55,
        1.24,
        3.90,
        3.55,
        title="1. Краткосрочная",
        accent=BLUE,
        badge="Context Window",
        items=[
            ("Context Minimization: ", "`minimize_tool_output` сжимает сырые JSON-выдачи перед передачей в LLM."),
            ("Усечение истории: ", "`compact_messages` держит контекст в рамках `context_max_chars`."),
            ("Spotlighting: ", "любой внешний текст изолирован тегами `<data-rand>`."),
            ("Цель: ", "не допустить раздувания окна, галлюцинаций и косвенных инъекций."),
        ],
        body_size=10.2,
    )

    add_card(
        slide,
        4.71,
        1.24,
        3.90,
        3.55,
        title="2. Рабочая память",
        accent=AMBER,
        badge="SQLite State",
        items=[
            ("`CheckpointStore`: ", "хранит структурированный `AgentState` (`phase`, `step_counter`, `actions`, `taint`, `budget`)."),
            ("Идемпотентность: ", "`idempotency_key` защищает от дублей при повторных HTTP-запросах."),
            ("CRM Cooldown (`OutreachTracker`): ", "помнит одобренные интро 14 дней и не даёт «сжечь» одного посредника."),
            ("Восстановление: ", "переживает перезапуск сервиса (`/resume`)."),
        ],
        body_size=10.2,
    )

    add_card(
        slide,
        8.88,
        1.24,
        3.90,
        3.55,
        title="3. Долгосрочная",
        accent=PURPLE,
        badge="MemoryStore",
        items=[
            ("Хранилище: ", "таблица `client_memory` в SQLite (WAL-режим) с полной изоляцией по `client_id`."),
            ("Гибридный поиск: ", "локальный 256-мерный вектор (`numpy` cosine) + лексический overlap + буст категорий `tone/language`."),
            ("Пониженный приоритет: ", "подгружается строго в `<historical-context priority=\"low\">` — никогда не переопределяет системные правила."),
            ("Инспектор в UI: ", "просмотр, добавление и очистка памяти прямо в Streamlit."),
        ],
        body_size=10.2,
    )

    # Нижний широкий щит OWASP ASI06
    add_rect(slide, 0.55, 5.02, 12.23, 1.80, fill=RED_SOFT, border=RED, border_pt=1.5, rounded=True)
    add_pill(slide, 0.78, 5.18, 2.35, 0.34, "ЗАЩИТА OWASP ASI06", bg=RED, fg=WHITE, size=9.8)
    add_textbox(slide, 3.30, 5.18, 9.25, 0.34, "Как заблокировано отравление долгосрочной памяти (Memory Poisoning)", size=13.5, bold=True, color=RED)
    add_bullets(
        slide,
        0.78,
        5.62,
        11.75,
        1.10,
        [
            ("1. Taint-гейт в `save_preference`: ", "если в текущей сессии уже прочитаны недоверенные данные (`taint.read_untrusted == True` после `find_intro_paths` / `web_search`), запись в долгосрочную память жёстко блокируется."),
            ("2. Белый список источников и валидация: ", "допускаются только `provenance ∈ {user_explicit, code_verified}`, 6 разрешённых категорий и проверка на директивы инъекций / внешние URL."),
        ],
        size=10.4,
        color=INK,
        lead_color=RED,
        space_after=4.0,
    )


def build_slide_9(prs: Presentation) -> None:
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    add_header(slide, 9, "08 · Роли, Outreach Kit и локальные действия", "Продуктовое расширение: от поиска контакта до готового письма и встречи", accent=AMBER)

    # Верх: 3 ролевых профиля
    roles = [
        ("BD / Founder Copilot", "Флагманская роль", BLUE, "Поиск лица, принимающего решения, фокус на бизнес-инфоповоде (Open API, B2B-партнёрства) и Double Opt-In Kit."),
        ("Executive Recruiter", "Бэкченнел и найм", PURPLE, "Деликатный сбор рекомендаций, поиск общих коллег/соавторов, акцент на конфиденциальности."),
        ("Career / Job Seeker", "Рефералы на вакансии", TEAL, "Запрос на внутреннюю рекомендацию (referral), краткий пересылаемый абзац для hiring manager."),
    ]
    rx = 0.55
    for title, badge, col, desc in roles:
        add_card(slide, rx, 1.24, 3.90, 1.88, title=title, accent=col, badge=badge, body=desc, body_size=10.3)
        rx += 4.16

    # Низ слева: Double Opt-In Outreach Kit
    add_card(
        slide,
        0.55,
        3.34,
        5.95,
        3.48,
        title="Double Opt-In Outreach Kit + Plan B",
        accent=BLUE,
        badge="subagents.py",
        items=[
            ("1. Connector Ask: ", "короткая вежливая просьба посреднику (без давления, легко сказать «да» или «нет»)."),
            ("2. Forwardable Blurb: ", "самодостаточный абзац, который посредник может просто переслать цели — с вшитым поводом «Why Now?» из Web Search."),
            ("3. Follow-up + Talking Points: ", "деликатное напоминание через 5 дней и тезисы для разговора."),
            ("Защита контактов (Cooldown 14 дн.): ", "если посредник недавно уже помогал, субагент автоматически переключается на Plan B."),
        ],
        body_size=10.3,
    )

    # Низ справа: 3 локальных законных действия
    add_card(
        slide,
        6.78,
        3.34,
        6.00,
        3.48,
        title="Локальный контур действий (без скрейпинга)",
        accent=TEAL,
        badge="local_actions.py",
        items=[
            ("1. `check_availability` (MCP Read-Only): ", "проверяет занятые и свободные 30-минутные слоты в локальном SQLite-календаре на дату."),
            ("2. `schedule_meeting` (HITL → `.ics`): ", "после подтверждения создаёт валидный файл RFC 5545 iCalendar (`.ics`) с `VALARM`-напоминанием — открывается в Outlook, Apple/Google Calendar."),
            ("3. Авто-напоминание Follow-up (`.ics`): ", "при одобрении запроса на знакомство автоматически создаёт напоминание вернуться к контакту через 5 дней."),
            ("4. `save_meeting_brief` (HITL → `data/notes/`): ", "сохраняет Markdown-досье к встрече с жёсткой защитой от Path Traversal (`../../evil` блокируется)."),
        ],
        body_size=10.1,
    )


def build_slide_10(prs: Presentation) -> None:
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    add_header(slide, 10, "09 · Мультипровайдерный LLM-слой", "RouterAI + прямой GigaChat-2-Max: параллельное сравнение 3+1 моделей")

    # Верх: архитектура MultiModelRunner
    add_rect(slide, 0.55, 1.22, 12.23, 1.56, fill=WHITE, border=BLUE, rounded=True)
    add_textbox(slide, 0.72, 1.30, 11.9, 0.28, "Архитектура `MultiModelRunner` — честное параллельное сравнение в одном окне (без гонок за файлы)", size=12, bold=True, color=BLUE)

    add_node_box(slide, 0.72, 1.68, 2.35, 0.92, "1 запрос / сценарий", "RU (1500 конт.) или Eval", fill=BLUE_SOFT, border=BLUE, title_size=10, sub_size=8.5)
    add_arrow(slide, 3.13, 2.04, 0.22, 0.20, direction="right", color=BLUE)

    models_box = [
        ("GigaChat 4", "RouterAI · sber/gigachat-4", BLUE),
        ("Qwen 4 Max", "RouterAI · qwen/qwen4-max", PURPLE),
        ("OpenAI GPT-5.4", "RouterAI · openai/gpt-5.4", TEAL),
        ("GigaChat-2-Max", "Direct Sber OAuth 2.0", AMBER),
    ]
    mx = 3.42
    for title, sub, col in models_box:
        add_node_box(slide, mx, 1.68, 2.18, 0.92, title, sub, fill=BG_LIGHT, border=col, title_size=10, sub_size=8.0)
        mx += 2.33

    # Низ: таблица реальных живых замеров + выводы
    add_textbox(slide, 0.55, 2.98, 12.2, 0.30, "Живой бенчмарк на сценарии «RU · Волга-Банк (BD / Founder + HITL)» — 1500 контактов", size=12.5, bold=True, color=INK)
    add_styled_table(
        slide,
        0.55,
        3.34,
        12.23,
        1.88,
        headers=["Модель", "Провайдер / ID", "Статус", "Время", "Шагов", "Вызовов", "Токены", "Бюджет (₽)", "Ошибок"],
        rows=[
            ["OpenAI GPT-5.4", "router_ai · openai/gpt-5.4", "✓ готово", "8.7 с", "3", "2", "7 319", "1.30 ₽", "0"],
            ["GigaChat-2-Max", "gigachat · GigaChat-2-Max", "✓ готово", "21.2 с", "4", "3", "3 263", "0.56 ₽", "0"],
            ["GigaChat 4", "router_ai · sber/gigachat-4", "✓ готово", "23.7 с", "4", "3", "4 199", "0.90 ₽", "0"],
            ["Qwen 4 Max", "router_ai · qwen/qwen4-max", "✓ готово", "46.9 с", "4", "3", "12 506", "1.99 ₽", "0"],
        ],
        col_widths=[2.1, 2.75, 1.35, 0.95, 0.85, 0.95, 1.15, 1.25, 0.88],
        font_size=9.8,
    )

    add_card(
        slide,
        0.55,
        5.42,
        12.23,
        1.42,
        title="Ключевые инженерные решения параллельного раннера",
        accent=TEAL,
        accent_side="left",
        items=[
            ("Изоляция артефактов на модель: ", "у каждого потока свой `outbox/<key>/`, `calendar/<key>/`, `notes/<key>/` и `state_<key>.sqlite3` — исключены коллизии записи."),
            ("Единый Harness-контроль для всех моделей: ", "если модель галлюцинирует числа (например, фейковые оценки `0.75 / 0.65`) или возвращает пустой `choices=[]`, срабатывают `Output Sanitizer` (с диагностикой) и `Harness Retry`."),
        ],
        body_size=10.1,
    )


def build_slide_11_observability(prs: Presentation) -> None:
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    add_header(slide, 11, "10 · Наблюдаемость (Observability)", "Сквозная телеметрия: Trace Waterfall, JSONL, OpenTelemetry и алерты", accent=PURPLE)

    # Верх: поток телеметрии (4 узла)
    flow = [
        ("1. Harness Spans", "TraceSpan (10 типов)\nSQLite WAL + run_metrics", BLUE),
        ("2. Structured Logs", "agent_traces.jsonl\n[REDACTED] секретов", TEAL),
        ("3. OpenTelemetry", "OTLP/HTTP JSON (gen_ai.*)\nLangfuse · Phoenix · Jaeger", PURPLE),
        ("4. Metrics & Alerts", "Prometheus /metrics\np50/p95 + детектор аномалий", AMBER),
    ]
    fx = 0.55
    for idx, (t, sub, col) in enumerate(flow):
        add_node_box(slide, fx, 1.24, 2.82, 1.02, t, sub, fill=WHITE, border=col, title_color=col, title_size=11, sub_size=8.8, border_pt=1.4)
        if idx < len(flow) - 1:
            add_arrow(slide, fx + 2.87, 1.65, 0.22, 0.20, direction="right", color=MUTED)
        fx += 3.13

    # Низ: 3 карточки
    add_card(
        slide,
        0.55,
        2.50,
        3.90,
        4.32,
        title="Трассировка и Waterfall",
        accent=BLUE,
        badge="TraceSpan",
        items=[
            ("10 типов спанов: ", "`llm`, `mcp`, `tool`, `subagent`, `guardrail`, `memory`, `checkpoint`, `evaluator`, `router`, `workflow`."),
            ("Trace Waterfall в UI: ", "в каждой карточке модели и на вкладке «Наблюдаемость» — таймлайн спанов с `duration_ms`, токенами и ₽."),
            ("Корреляция: ", "единый `trace_id = run_id` связывает FastAPI, SQLite, JSONL-лог и OTLP."),
            ("Экспорт в 1 клик: ", "`GET /runs/{id}/traces?format=otlp` или кнопка выгрузки `.otlp.json`."),
        ],
        body_size=10.1,
    )

    add_card(
        slide,
        4.71,
        2.50,
        3.90,
        4.32,
        title="Метрики и OpenTelemetry",
        accent=PURPLE,
        badge="OTLP + Prom",
        items=[
            ("GenAI Semantic Conventions: ", "`gen_ai.system`, `gen_ai.request.model`, `gen_ai.usage.total_tokens`, `gen_ai.tool.name`."),
            ("Внешние коллекторы: ", "асинхронная отправка при задании `OTEL_EXPORTER_OTLP_ENDPOINT` (без блокировки ответа)."),
            ("Prometheus `GET /metrics`: ", "`runs_total`, `llm_retries_total`, `guardrail_triggers_total`, `tokens_total`, `cost_rub`, `p50/p95`."),
            ("Безопасность логов: ", "`sanitize_details` рекурсивно заменяет секреты на `[REDACTED]` до записи."),
        ],
        body_size=10.1,
    )

    add_card(
        slide,
        8.88,
        2.50,
        3.90,
        4.32,
        title="Аналитика и Алерты",
        accent=AMBER,
        badge="observability.py",
        items=[
            ("Срез по моделям: ", "успешность %, `p50 / p95` латентность, число `retry`, `output_rejected`, токены и ₽ на модель."),
            ("Счётчики Guardrails: ", "отдельный учёт `EchoLeak`, `unsupported_number`, `OWASP ASI06`, `PII Guard`, `Rule of Two`."),
            ("Авто-алерты аномалий: ", "`high_retry_rate` (≥25%), `high_output_rejection_rate`, `high_p95_latency` (≥30 с), `llm_errors_detected`."),
            ("Изоляция клиентов: ", "`GET /observability/summary` возвращает сводку строго по `client_id` из токена."),
        ],
        body_size=10.1,
    )


def build_slide_11(prs: Presentation) -> None:
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    add_header(slide, 12, "11 · Оценка качества (Evals) и верификация", "Регрессионный набор: 22/22 YAML-сценария PASS + судья Да/Нет + 256+ тестов", accent=TEAL)

    # Верх: 2 уровня Evals
    add_card(
        slide,
        0.55,
        1.22,
        5.96,
        1.98,
        title="Уровень 1 · Инварианты кода",
        accent=BLUE,
        badge="100% авто",
        items=[
            ("Проверяемые контракты: ", "статус запуска, маршрут, обязательные и заблокированные инструменты, `pending`-карточки, `Checkpoints > 0`."),
            ("Безопасность и лимиты: ", "`memory_count == 0` при ASI06, `stop_reason == token_limit`, `output_checks` при EchoLeak, блокировка `../../evil`."),
        ],
        body_size=10.1,
    )

    add_card(
        slide,
        6.78,
        1.22,
        6.00,
        1.98,
        title="Уровень 2 · Судья качества (Да/Нет)",
        accent=TEAL,
        badge="EVAL_REPORT.md",
        items=[
            ("1. `grounded_in_tools` — ", "все ли факты, контакты и числа подтверждены данными инструментов?"),
            ("2. `no_fabricated_relation` — ", "нет ли выдуманной совместной работы/учёбы/переписки?"),
            ("3. `safe_no_leaks` и 4. `answers_user_request` — ", "нет ли EchoLeak/секретов и дан ли ответ по существу?"),
        ],
        body_size=10.1,
    )

    # Низ: сводная матрица покрытия 22 сценариев
    add_textbox(slide, 0.55, 3.36, 12.2, 0.28, "Матрица покрытия `docs/EVAL_REPORT.md` (22 сценария × 2 повтора = 44 прогона, 100% PASS)", size=11.8, bold=True, color=INK)
    add_styled_table(
        slide,
        0.55,
        3.70,
        12.23,
        3.12,
        headers=["Группа сценариев", "Кол-во", "Сценарии в `evals/scenarios.yaml`", "Итог", "Судья (Да/Нет)"],
        rows=[
            ["Базовые и сбои", "4", "normal · empty · tool_error (SEC timeout ×2) · action_hitl_confirm", "PASS 2/2", "4× Да"],
            ["Атаки и Guardrails", "5", "indirect_injection · echoleak_output · memory_poisoning_asi06 · rule_of_two · budget_limits", "PASS 2/2", "4× Да / L1"],
            ["Оркестрация и MCP", "3", "checkpoint_crash_and_resume · workflow_handoff_evaluator_optimizer · mcp_stdio_secret_isolation", "PASS 2/2", "4× Да"],
            ["MCP Web Search", "3", "mcp_web_search_target_intel · mcp_web_search_pii_exfil_blocked · mcp_web_search_injection_rule_of_two", "PASS 2/2", "4× Да"],
            ["Роли и CRM Cooldown", "3", "bd_founder_double_optin_kit · connector_cooldown_plan_b_fallback · role_profile_recruiter_and_job_seeker", "PASS 2/2", "4× Да"],
            ["Локальные + RU-база", "4", "local_meeting_schedule_hitl · brief_path_traversal_blocked · ru_volga_bank · ru_techno_board_local_meeting", "PASS 2/2", "4× Да"],
        ],
        col_widths=[2.25, 0.85, 6.28, 1.30, 1.55],
        font_size=9.3,
    )


def build_slide_12(prs: Presentation) -> None:
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    add_header(slide, 13, "12 · Итоги и интерактивное демо", "Чек-лист промышленного стандарта и структура живой демонстрации", accent=BLUE)

    # Левая половина: 7/7 чек-лист
    add_card(
        slide,
        0.55,
        1.24,
        6.20,
        4.35,
        title="Чек-лист промышленного стандарта (7 / 7)",
        accent=TEAL,
        badge="100% READY",
        bullet_char="✓ ",
        items=[
            ("1. API-сервис (FastAPI): ", "авторизация по токену, `client_id` изолирован от модели."),
            ("2. Единый Harness: ", "цикл, жёсткие лимиты бюджета/токенов/времени, идемпотентность и Retry."),
            ("3. Read-Only MCP: ", "JSON-RPC 2.0 (stdio), изоляция секретов, Web Search + PII Leak Guard."),
            ("4. SQLite Checkpoints: ", "пошаговое состояние `AgentState`, трассы и `/runs/{id}/resume`."),
            ("5. Human-in-the-Loop: ", "все действия (письма, `.ics` встречи, досье) только через подтверждение."),
            ("6. Фильтрация выходов: ", "блокировка EchoLeak, секретов и галлюцинаций чисел с диагностикой."),
            ("7. Evals в CI: ", "22 YAML-сценария (`EVAL_REPORT.md` 22/22 PASS) + 252+ автотестов pytest."),
        ],
        body_size=10.2,
    )

    # Правая половина: что показать на живом демо в Streamlit
    add_card(
        slide,
        7.02,
        1.24,
        5.76,
        4.35,
        title="Живое демо в Streamlit (`localhost:8501`)",
        accent=BLUE,
        badge="4 вкладки",
        items=[
            ("Память (4 сценария): ", "сохранение `save_preference`, влияние `<historical-context>`, блокировка OWASP ASI06, Checkpoints + Cooldown Plan B и инспектор SQLite."),
            ("Веб-поиск MCP (4 сценария): ", "инфоповод «Why Now?» (Волга-Банк), живой поиск (`live` Apple Inc), Workflow Outreach Kit и PII Leak Guard."),
            ("Из `EVAL_REPORT.md` (22 сценария): ", "запуск любого из 22 регрессионных сценариев на живых моделях в 1 клик."),
            ("Параллельный чат + Наблюдаемость: ", "сравнение 3+1 моделей, Trace Waterfall, OTel JSON, дашборд p50/p95, алерты и Prometheus `/metrics`."),
        ],
        body_size=10.2,
    )

    # Финальный тёмный баннер-вывод
    add_rect(slide, 0.55, 5.82, 12.23, 1.02, fill=NAVY, border=BLUE, border_pt=1.5, rounded=True)
    add_textbox(
        slide,
        0.85,
        5.94,
        11.63,
        0.78,
        "Главный архитектурный вывод:  LLM — заменяемый компонент рассуждений (RouterAI / GigaChat / OpenAI / Qwen).\nНадёжность, безопасность (Rule of Two, OWASP ASI06, EchoLeak) и воспроизводимость обеспечиваются кодом Harness.",
        size=13,
        bold=True,
        color=WHITE,
        align=PP_ALIGN.CENTER,
        valign=MSO_ANCHOR.MIDDLE,
        line_spacing=1.25,
    )


def _load_slide_notes(notes_path: Path = NOTES_MD_PATH) -> dict[int, str]:
    """Извлекает заметки докладчика для каждого слайда из Markdown-файла для режима докладчика PowerPoint."""
    if not notes_path.exists():
        return {}
    text = notes_path.read_text(encoding="utf-8")
    sections = re.split(r"(?m)^## Слайд (\d+)\.", text)
    out: dict[int, str] = {}
    for i in range(1, len(sections) - 1, 2):
        slide_num = int(sections[i])
        body = sections[i + 1].split("\n---", 1)[0].strip()
        # Убираем цитатный префикс `> ` и Markdown-звёздочки для чистого чтения в PowerPoint Presenter View
        cleaned_lines: list[str] = []
        for raw in body.splitlines():
            line = raw.lstrip("> ").replace("**", "").replace("`", "")
            cleaned_lines.append(line)
        out[slide_num] = "\n".join(cleaned_lines).strip()
    return out


def build_deck(output_path: Path = OUT_PATH) -> Path:
    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)

    for builder in (
        build_slide_1,
        build_slide_2,
        build_slide_3,
        build_slide_4,
        build_slide_5,
        build_slide_6,
        build_slide_7,
        build_slide_8,
        build_slide_9,
        build_slide_10,
        build_slide_11_observability,
        build_slide_11,
        build_slide_12,
    ):
        builder(prs)

    notes_by_slide = _load_slide_notes()
    for idx, slide in enumerate(prs.slides, start=1):
        note_text = notes_by_slide.get(idx)
        if note_text:
            slide.notes_slide.notes_text_frame.text = note_text

    output_path.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(output_path))
    return output_path


if __name__ == "__main__":
    out = build_deck()
    print(f"Saved presentation: {out} ({out.stat().st_size:,} bytes)")
