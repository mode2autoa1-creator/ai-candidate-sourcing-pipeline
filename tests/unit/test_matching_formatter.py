"""Тесты `matching/formatter.py::render_report` (Phase 7.1, формат `PROJECT_LOGIC §12`).

Три инварианта под тестом: экранирование (requirement 3), `href` только для
валидированной Telegram-ссылки (requirement 4), лимит 4096 без повреждения
тегов/Unicode/entities (requirement 5) — плюс отсутствие внутренних порогов/
секретов (requirement 6), воспроизводимость (requirement 8) и сама форма
короткого отчёта (чек-лист осей, «также подходит» одной строкой).
"""

import re

from candidate_parser.domain.report import CandidateReport, ReportedDisqualifier
from candidate_parser.matching.formatter import TELEGRAM_MESSAGE_LIMIT, _utf16_len, render_report

BASE_SCORING = {
    "vacancy_id": "bdm_edtech_portugal",
    "relevance": 87.5,
    "coverage": 65,
    "matched": ["Business development", "EdTech"],
    "conflicts": [],
    "unknown": ["English level"],
}

BASE_AXES = {
    "role": "match",
    "must_have": "match",
    "experience": "match",
    "industry": "match",
    "location": "match",
    "language": "unknown",
}

BASE_MATCH = {
    "vacancy_title": "Business Development Manager",
    "scoring": BASE_SCORING,
    "axes": BASE_AXES,
    "triggered_disqualifiers": [],
}

BASE_TALENT_POOL = {
    "passed": True,
    "profile_quality_score": 82,
    "reason": "candidate_confidence 0.91 and profile_quality_score 82 pass the gate",
}

BASE_REPORT: dict[str, object] = {
    "fingerprint": "a" * 64,
    "candidate_name": "John Smith",
    "telegram_username": "johnsmith",
    "telegram_user_id": 555,
    "source_id": "portugal_jobs",
    "source_name": "Portugal Jobs",
    "source_url": "https://t.me/portugal_jobs/42",
    "language": "en",
    "roles": ["Business Development Manager"],
    "seniority": "Senior",
    "experience_years": 6,
    "skills": ["B2B Sales", "Negotiation"],
    "industries": ["EdTech"],
    "location": "Lisbon, Portugal",
    "work_modes": ["hybrid", "remote"],
    "languages": ["English", "Russian"],
    "best_match": BASE_MATCH,
    "additional_match": None,
    "talent_pool": BASE_TALENT_POOL,
}

LONG_ITEM = "padding word " * 25  # ~325 символов до обрезки в 300


def _report(**overrides: object) -> CandidateReport:
    data = dict(BASE_REPORT)
    data.update(overrides)
    return CandidateReport.model_validate(data)


def _huge_profile() -> dict[str, object]:
    """Профиль, который сам по себе не влезает в 4096 даже после обрезки полей."""
    return {
        "roles": [LONG_ITEM] * 5,
        "industries": [LONG_ITEM] * 5,
        "languages": [LONG_ITEM] * 5,
        "skills": [LONG_ITEM] * 5,
    }


# --- форма отчёта ------------------------------------------------------------


def test_header_shows_vacancy_title_and_relevance() -> None:
    text = render_report(_report())
    assert text.startswith("🟢 Возможное совпадение: Business Development Manager — 88%")


def test_checklist_groups_axes_by_state_in_fixed_order() -> None:
    axes = {
        "role": "match",
        "must_have": "unknown",
        "experience": "match",
        "industry": "unknown",
        "location": "conflict",
        "language": "unknown",
    }
    text = render_report(_report(best_match=dict(BASE_MATCH, axes=axes)))
    assert (
        "Лучшее совпадение:\n"
        "✅ Роль · ✅ Опыт\n"
        "❌ Локация\n"
        "❔ Индустрия · ❔ Ключевые требования · ❔ Язык"
    ) in text


def test_additional_match_is_one_line_without_its_own_checklist() -> None:
    additional = dict(
        BASE_MATCH,
        vacancy_title="Retention Agent",
        scoring=dict(BASE_SCORING, vacancy_id="retention", relevance=60),
    )
    text = render_report(_report(additional_match=additional))
    assert "Также подходит: Retention Agent — 60%" in text
    assert text.count("Лучшее совпадение:") == 1
    assert text.count("✅ Роль") == 1


def test_profile_shows_role_experience_industry_languages_skills() -> None:
    text = render_report(_report())
    assert (
        "Профиль:\n"
        "Роль: Business Development Manager\n"
        "Опыт: 6 лет\n"
        "Индустрия: EdTech\n"
        "Языки: English, Russian\n"
        "Навыки: B2B Sales, Negotiation"
    ) in text


def test_inline_lists_capped_at_five() -> None:
    text = render_report(_report(skills=[f"skill{i}" for i in range(7)]))
    assert "Навыки: skill0, skill1, skill2, skill3, skill4, …и ещё 2" in text


def test_experience_years_russian_plural() -> None:
    cases = {
        1: "1 год",
        3: "3 года",
        5: "5 лет",
        11: "11 лет",
        14: "14 лет",
        21: "21 год",
        22: "22 года",
    }
    for years, expected in cases.items():
        assert f"Опыт: {expected}\n" in render_report(_report(experience_years=years))


def test_removed_sections_are_absent() -> None:
    additional = dict(BASE_MATCH, scoring=dict(BASE_SCORING, vacancy_id="other"))
    text = render_report(_report(additional_match=additional))
    for removed in (
        "Coverage",
        "coverage",
        "Рекомендация",
        "Talent Pool",
        "Уровень",
        "Формат работы",
        "Почему подходит",
        "Не подтверждено",
        "Противоречия",
        "Дополнительное совпадение",
    ):
        assert removed not in text, removed


def test_triggered_disqualifier_shown_under_checklist() -> None:
    dq = ReportedDisqualifier(text="internship only", evidence="only internships so far")
    text = render_report(
        _report(best_match=dict(BASE_MATCH, triggered_disqualifiers=[dq.model_dump()]))
    )
    assert "❔ Язык\n🚫 internship only: «only internships so far»" in text


# --- экранирование: HTML-инъекция кандидата не становится разметкой --------


def test_html_injection_in_candidate_name_is_escaped() -> None:
    text = render_report(_report(candidate_name="<b>Evil</b><script>alert(1)</script>"))
    assert "<script>" not in text
    assert "<b>Evil</b>" not in text
    assert "&lt;script&gt;" in text
    assert "&lt;b&gt;Evil&lt;/b&gt;" in text


def test_html_injection_in_vacancy_titles_is_escaped() -> None:
    evil = '</a><a href="https://evil.example/">click</a>'
    additional = dict(
        BASE_MATCH, vacancy_title=evil, scoring=dict(BASE_SCORING, vacancy_id="other")
    )
    text = render_report(
        _report(best_match=dict(BASE_MATCH, vacancy_title=evil), additional_match=additional)
    )
    assert '<a href="https://evil.example' not in text
    assert text.count("&lt;a href=&quot;https://evil.example/&quot;&gt;") == 2


def test_html_injection_in_disqualifier_text_and_evidence_is_escaped() -> None:
    dq = ReportedDisqualifier(
        text="<b>Internship</b> only", evidence='<a href="https://evil.example/">click</a>'
    )
    match = dict(BASE_MATCH, triggered_disqualifiers=[dq.model_dump()])
    text = render_report(_report(best_match=match))
    assert '<a href="https://evil.example' not in text
    assert "<b>Internship</b>" not in text
    assert "&lt;b&gt;Internship&lt;/b&gt;" in text


def test_html_injection_in_profile_location_and_source_is_escaped() -> None:
    text = render_report(
        _report(
            roles=["<script>alert('role')</script>"],
            skills=["<script>alert('skills')</script>"],
            industries=["<script>alert('ind')</script>"],
            languages=["<script>alert('lang')</script>"],
            location="<script>alert('loc')</script>",
            source_name="<script>alert('src')</script>",
        )
    )
    assert "<script>" not in text
    assert text.count("&lt;script&gt;") == 6


def test_ampersand_is_escaped_not_double_escaped() -> None:
    text = render_report(_report(candidate_name="Smith & Sons"))
    assert "Smith &amp; Sons" in text
    assert "&amp;amp;" not in text


# --- href только для валидированной Telegram HTTPS-ссылки (requirement 4) ---


def test_valid_telegram_url_becomes_href() -> None:
    text = render_report(_report(source_url="https://t.me/portugal_jobs/42"))
    assert 'Оригинал: <a href="https://t.me/portugal_jobs/42">' in text


def test_valid_private_channel_link_becomes_href() -> None:
    text = render_report(_report(source_url="https://t.me/c/1234567890/42"))
    assert '<a href="https://t.me/c/1234567890/42">' in text


def test_non_https_url_is_plain_text() -> None:
    text = render_report(_report(source_url="http://t.me/portugal_jobs/42"))
    assert "<a href" not in text
    assert "http://t.me/portugal_jobs/42" in text


def test_foreign_domain_is_plain_text() -> None:
    text = render_report(_report(source_url="https://evil.example.com/phishing"))
    assert "<a href" not in text


def test_lookalike_subdomain_is_plain_text() -> None:
    """`https://t.me.evil.com/...` не должен пройти проверку `netloc`."""
    text = render_report(_report(source_url="https://t.me.evil.com/x"))
    assert "<a href" not in text


def test_javascript_scheme_is_plain_text() -> None:
    text = render_report(_report(source_url="javascript:alert(1)"))
    assert "<a href" not in text
    assert "<script" not in text


def test_missing_url_shows_unavailable_text() -> None:
    text = render_report(_report(source_url=None))
    assert "Оригинал: недоступен" in text
    assert "<a href" not in text


# --- лимит 4096, детерминированное сокращение (requirement 5) ---------------


def test_output_never_exceeds_telegram_limit() -> None:
    dq = ReportedDisqualifier(text=LONG_ITEM, evidence=LONG_ITEM).model_dump()
    huge_match = dict(BASE_MATCH, vacancy_title=LONG_ITEM, triggered_disqualifiers=[dq] * 20)
    huge_additional = dict(
        BASE_MATCH, vacancy_title=LONG_ITEM, scoring=dict(BASE_SCORING, vacancy_id="other")
    )
    text = render_report(
        _report(
            candidate_name=LONG_ITEM,
            location=LONG_ITEM,
            source_name=LONG_ITEM,
            best_match=huge_match,
            additional_match=huge_additional,
            **_huge_profile(),
        )
    )
    assert _utf16_len(text) <= TELEGRAM_MESSAGE_LIMIT


def test_mandatory_sections_survive_truncation() -> None:
    text = render_report(_report(**_huge_profile()))
    assert _utf16_len(text) <= TELEGRAM_MESSAGE_LIMIT
    # "Ключевая причина решения" (requirement 5) и контакты не отбрасываются.
    assert "John Smith" in text
    assert "@johnsmith" in text
    assert "Business Development Manager — 88%" in text
    assert "Лучшее совпадение:\n✅ Роль" in text
    assert "Оригинал:" in text


def test_profile_and_additional_dropped_before_disqualifiers() -> None:
    """Приоритет включения: исключающие условия → профиль → «также подходит»."""
    dq = ReportedDisqualifier(text="internship only", evidence="intern").model_dump()
    additional = dict(BASE_MATCH, scoring=dict(BASE_SCORING, vacancy_id="other"))
    text = render_report(
        _report(
            best_match=dict(BASE_MATCH, triggered_disqualifiers=[dq]),
            additional_match=additional,
            **_huge_profile(),
        )
    )
    assert _utf16_len(text) <= TELEGRAM_MESSAGE_LIMIT
    assert "🚫 internship only" in text
    assert "Профиль:" not in text
    assert "Также подходит" not in text


def test_truncated_output_has_balanced_anchor_tags() -> None:
    text = render_report(_report(**_huge_profile()))
    assert text.count("<a ") == text.count("</a>")


def test_no_dangling_ampersand_after_truncation() -> None:
    """Ни одна секция не режется посередине — сырой `&` кандидата всегда
    целиком превращается в `&amp;`, никогда не остаётся голым `&`."""
    item = "R&D team " * 40
    text = render_report(
        _report(roles=[item] * 5, industries=[item] * 5, languages=[item] * 5, skills=[item] * 5)
    )
    # Любой `&` обязан быть началом валидной entity (`&amp;`, `&lt;`, `&gt;`, `&#39;`, `&quot;`).
    for m in re.finditer("&", text):
        tail = text[m.start() : m.start() + 6]
        assert re.match(r"&(amp;|lt;|gt;|#39;|quot;)", tail), tail


# --- UK/RU/EN/mixed, Unicode --------------------------------------------------


def test_ukrainian_text_rendered() -> None:
    text = render_report(
        _report(candidate_name="Олександр", location="Київ", language="uk", roles=["Розробник"])
    )
    assert "Олександр" in text
    assert "Київ" in text
    assert "украинский" in text


def test_mixed_language_text_rendered() -> None:
    text = render_report(
        _report(
            candidate_name="Іван Smith Иванов",
            language="mixed",
            skills=["Python", "Продажи", "Продаж і маркетинг"],
        )
    )
    assert "Іван Smith Иванов" in text
    assert "смешанный" in text


def test_emoji_and_astral_unicode_preserved() -> None:
    text = render_report(_report(candidate_name="John 🚀 Smith 🇨🇾"))
    assert "🚀" in text
    assert "🇨🇾" in text


# --- отсутствие контактов (requirement 8) ------------------------------------


def test_no_contact_at_all_shows_placeholder() -> None:
    text = render_report(_report(telegram_username=None, telegram_user_id=None))
    assert "Контакт: не указан" in text


def test_telegram_user_id_shown_when_no_username() -> None:
    text = render_report(_report(telegram_username=None, telegram_user_id=987654321))
    assert "987654321" in text
    assert "Контакт: не указан" not in text


# --- внутренние пороги/секреты не попадают в отчёт (requirement 6) ----------


def test_talent_pool_and_its_reason_never_shown() -> None:
    text = render_report(
        _report(
            talent_pool={
                "passed": False,
                "profile_quality_score": 40,
                "reason": "profile_quality_score 40 below 75; candidate_confidence 0.5 below 0.85",
            }
        )
    )
    assert "Talent Pool" not in text
    assert "75" not in text
    assert "0.85" not in text
    assert "below" not in text
    assert "profile_quality_score" not in text


# --- воспроизводимость (requirement 8) ---------------------------------------


def test_render_is_reproducible() -> None:
    report = _report()
    assert render_report(report) == render_report(report)


def test_render_is_reproducible_across_independent_instances() -> None:
    assert render_report(_report()) == render_report(_report())


# --- отсутствие второстепенных полей рендерится без ошибок -------------------


def test_minimal_candidate_renders_without_error() -> None:
    text = render_report(
        _report(
            candidate_name=None,
            telegram_username=None,
            telegram_user_id=None,
            location=None,
            seniority=None,
            experience_years=None,
            skills=[],
            industries=[],
            languages=[],
            roles=[],
            work_modes=[],
            source_url=None,
        )
    )
    assert "Имя не указано" in text
    assert "Контакт: не указан" in text
    assert "Локация: не указана" in text
    assert "Профиль:" not in text  # пустой профиль -> секция целиком опущена
