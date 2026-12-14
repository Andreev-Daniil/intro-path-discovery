"""Типовые роли агента (Role Profiles) и структура Double Opt-In Outreach Kit.

Флагманская роль: `bd_founder` — BD / Partnerships Lead & Основатель стартапа
(Warm-Intro & Deal Intelligence Copilot).
Пресеты: `recruiter` (Executive Recruiter), `job_seeker` (Career / Referral Copilot).
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class DoubleOptInKit(BaseModel):
    """Полный комплект для тёплого знакомства по стандарту Double Opt-In."""

    model_config = ConfigDict(extra="forbid")

    role_profile: str
    connector_ask: str = Field(min_length=10, max_length=600)
    forwardable_blurb: str = Field(min_length=10, max_length=700)
    followup_message: str = Field(min_length=10, max_length=500)
    talking_points: list[str] = Field(default_factory=list)


class RoleProfile(BaseModel):
    """Декларативный профиль роли: определяет фокус веб-разведки, стиль питча и комплект аутрича."""

    model_config = ConfigDict(extra="forbid")

    id: Literal["bd_founder", "recruiter", "job_seeker"]
    title: str
    subtitle: str
    goal: str
    web_topic: Literal["news", "company_profile", "person_bio", "hiring", "general"] = "news"
    web_query_template: str
    drafting_guidance: str
    blurb_label: str = "Пересылаемое интро (Forwardable Blurb)"
    followup_days: int = 5


ROLE_PROFILES: dict[str, RoleProfile] = {
    "bd_founder": RoleProfile(
        id="bd_founder",
        title="BD / Founder Copilot",
        subtitle="Warm-Intro & Deal Intelligence (флагманская роль)",
        goal="Тёплый выход на ЛПР, партнёров или инвесторов с привязкой к свежим новостям цели («Why Now?»).",
        web_topic="news",
        web_query_template="{target} news product partnership funding",
        drafting_guidance=(
            "Фокус на деловой синергии и актуальном поводе («Why Now?»). "
            "Просьба к посреднику должна быть короткой (без давления, Double Opt-In). "
            "Пересылаемый абзац пиши в 3-м лице так, чтобы посредник мог переслать его цели в один клик."
        ),
        blurb_label="Пересылаемый абзац для ЛПР (Forwardable Blurb)",
        followup_days=5,
    ),
    "recruiter": RoleProfile(
        id="recruiter",
        title="Executive Recruiter",
        subtitle="Backchannel Reference & Talent Intro Copilot",
        goal="Поиск тёплого входа к кандидату или бэкченнел-референс через общих коллег и соавторов.",
        web_topic="person_bio",
        web_query_template="{target} leadership team talks publications",
        drafting_guidance=(
            "Фокус на калибровке опыта, командном контексте и деликатном запросе рекомендации или знакомства. "
            "Пересылаемый абзац описывает суть роли/команды нейтрально и без преувеличений."
        ),
        blurb_label="Пересылаемое описание роли / контекст для референса",
        followup_days=4,
    ),
    "job_seeker": RoleProfile(
        id="job_seeker",
        title="Career / Job Seeker",
        subtitle="Warm Referral & Hiring Team Copilot",
        goal="Получение тёплого реферала в команду цели и подготовка короткого питча кандидата.",
        web_topic="hiring",
        web_query_template="{target} engineering product team hiring",
        drafting_guidance=(
            "Фокус на релевантности опыта кандидата и уважении к времени сотрудника-посредника. "
            "Пересылаемый абзац подчёркивает 1–2 конкретных достижения из профиля пользователя без воды."
        ),
        blurb_label="Пересылаемый питч кандидата (для реферала)",
        followup_days=6,
    ),
}


def get_role_profile(role_id: str | None) -> RoleProfile:
    key = (role_id or "bd_founder").strip()
    if key not in ROLE_PROFILES:
        raise ValueError(f"неизвестный role_profile {role_id!r}; доступны: {', '.join(ROLE_PROFILES)}")
    return ROLE_PROFILES[key]


def list_role_profiles() -> list[dict]:
    return [p.model_dump() for p in ROLE_PROFILES.values()]
