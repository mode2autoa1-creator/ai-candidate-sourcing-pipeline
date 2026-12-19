"""Talent Pool quality gate (ADR-0007, `PROJECT_LOGIC §9.2`/`§9.3`).

Решает КОД, не модель: `message_class = candidate` сам по себе не даёт Talent
Pool (ADR-0006/0007). Формула — буквально ADR-0007/`§9.3` «для
автоматического Talent Pool»:

    candidate_confidence  >= 0.85
    profile_quality_score >= 75
    + обязательные условия §9.2

`profile_quality_score` считает `matching/quality.py`, не эта функция.

Два факта из обязательных условий `§9.2` не вычислимы из одного
`AnalysisResponse` без внешнего состояния и переданы аргументами, а не
вычисляются здесь:

- «профиль не дублирует уже существующую запись» — дедупликация требует
  `CandidateRepository`/SQLite (Phase 2, storage), которую эта фаза
  сознательно не подключает (scope Phase 6: только чистый код);
- «есть доступный контакт или Telegram user ID» — `AnalysisResponse` несёт
  только `CandidateProfile.telegram_username` (данные модели), а
  `telegram_user_id` живёт в `AuthorMetadata` исходного сообщения
  (`domain/models.py`), которая в контракт ответа не входит. Вызывающий код
  (будущее wiring, Phase 7+) обязан посчитать
  `candidate.telegram_username is not None or message.author.telegram_user_id
  is not None` и передать сюда единым `has_contact`.

**Открытый вопрос, не решённый тихо** (см. отчёт Phase 6 / CHANGELOG):
`PROJECT_LOGIC §9.2` отдельно перечисляет «дополнительные условия» (нужно
хотя бы одно: подходит под вакансию / высокая ценность профиля / редкий
стек / целевая локация / явно открыт к предложениям), но формула
ADR-0007/`§9.3` для автоматического Talent Pool упоминает только
«обязательные условия §9.2» и не повторяет «дополнительные». Реализовано
буквально по ADR-0007 — без проверки «дополнительных условий». Если это
пропуск в самой формуле ADR, а не сознательное упрощение — нужно
подтверждение владельца проекта перед тем, как ужесточать gate.

`TalentPoolDecision.gate_version` (Phase 6.1) ставится самой моделью
`domain/results.py` по умолчанию (`GATE_VERSION`, как `scoring_version` у
`ScoringResult`) — эта функция не задаёт его явно, аудит будущих изменений
политики gate (пороги/условия) идёт по этому полю, не по `scoring_version`.
"""

from candidate_parser.domain.analysis import AnalysisResponse
from candidate_parser.domain.enums import MessageClass
from candidate_parser.domain.results import TalentPoolDecision
from candidate_parser.matching.quality import compute_profile_quality_score, has_confirmed_field

MIN_CANDIDATE_CONFIDENCE = 0.85
MIN_PROFILE_QUALITY_SCORE = 75

# «Есть хотя бы один подтверждённый профессиональный сигнал» (§9.2) — отдельно
# от «понятна роль», иначе оба обязательных условия схлопнулись бы в одно.
_PROFESSIONAL_SIGNAL_FIELDS = ("experience_years", "skills", "industries")


def evaluate_talent_pool(
    response: AnalysisResponse, *, has_contact: bool, is_duplicate: bool
) -> TalentPoolDecision:
    """ADR-0007 gate: пороги + обязательные условия `§9.2`, буквально.

    Причины отказа собираются все разом и сортируются (детерминированный
    порядок причин, requirement 4) — решение объяснимо целиком, а не только
    первым найденным нарушением.
    """
    quality_score = compute_profile_quality_score(response)
    reasons: list[str] = []

    if response.message_class != MessageClass.CANDIDATE:
        reasons.append(f"message_class {response.message_class.value} is not candidate")
    if response.candidate_confidence < MIN_CANDIDATE_CONFIDENCE:
        reasons.append(
            f"candidate_confidence {response.candidate_confidence} "
            f"below {MIN_CANDIDATE_CONFIDENCE}"
        )
    if quality_score < MIN_PROFILE_QUALITY_SCORE:
        reasons.append(f"profile_quality_score {quality_score} below {MIN_PROFILE_QUALITY_SCORE}")
    if not has_confirmed_field(response, "roles"):
        reasons.append("no confirmed professional role")
    if not any(has_confirmed_field(response, attr) for attr in _PROFESSIONAL_SIGNAL_FIELDS):
        reasons.append("no confirmed professional signal")
    if not has_contact:
        reasons.append("no available contact or telegram user id")
    if is_duplicate:
        reasons.append("profile duplicates an existing record")

    reasons.sort()
    if reasons:
        return TalentPoolDecision(
            passed=False, profile_quality_score=quality_score, reason="; ".join(reasons)
        )
    return TalentPoolDecision(
        passed=True,
        profile_quality_score=quality_score,
        reason=(
            f"candidate_confidence {response.candidate_confidence} and "
            f"profile_quality_score {quality_score} pass the gate"
        ),
    )
