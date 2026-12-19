"""Profile Quality Score: детерминированная таблица `PROJECT_LOGIC §9.4`.

Считает КОД, не модель (ADR-0006/0007, `PROJECT_LOGIC §11.1`): DeepSeek не
возвращает `profile_quality_score`, только извлечённые поля и evidence.
Балл начисляется полю, только если у него есть evidence — поле без evidence
даёт 0 баллов (`§9.4`, дословно). Чистая функция: вход — `AnalysisResponse`,
выход — число. Не знает про сеть и SQLite.
"""

from candidate_parser.domain.analysis import AnalysisResponse
from candidate_parser.domain.enums import MessageClass

# Имена `evidence.field`, которые засчитываются как подтверждение поля
# `CandidateProfile`. Контракт (`domain/analysis.py::Evidence.field`) — свободная
# строка, не enum: сама модель в примере (`PROJECT_LOGIC §11`) и в тестах
# (`tests/unit/test_analysis.py::VALID_RESPONSE`) называет поле так же, как
# атрибут профиля (`"roles"`, `"experience_years"`, `"location"`). Единственная
# точка правды для этого сопоставления — здесь, не дублируется по модулям.
EVIDENCE_FIELD_NAMES: dict[str, frozenset[str]] = {
    "roles": frozenset({"role", "roles"}),
    "experience_years": frozenset({"experience_years", "experience"}),
    "skills": frozenset({"skills", "skill"}),
    "industries": frozenset({"industries", "industry"}),
    "location": frozenset({"location"}),
}

# Баллы таблицы `§9.4`, тот же порядок и те же поля, что и `EVIDENCE_FIELD_NAMES`.
_FIELD_POINTS: dict[str, int] = {
    "roles": 25,
    "experience_years": 20,
    "skills": 20,
    "industries": 10,
    "location": 10,
}

# «Есть контакт или username» — структурный факт из Telegram-метаданных
# (`CandidateProfile.telegram_username`), не вывод модели из текста, поэтому
# для него не требуется отдельная запись в `evidence` (требование 5: не
# придумывать факты, но username — не додуманное значение, а поле профиля).
CONTACT_POINTS = 10
# «Явно ищет работу» — сама классификация модели `message_class = candidate`
# уже является этим сигналом; отдельного `evidence`-поля для класса сообщения
# контракт не предусматривает.
SEEKING_POINTS = 5


def has_confirmed_field(response: AnalysisResponse, attr: str) -> bool:
    """True, если `CandidateProfile.<attr>` заполнено И подтверждено evidence.

    `attr` — один из ключей `EVIDENCE_FIELD_NAMES`. Поле без evidence не
    засчитывается (`§9.4`): значение могло быть добыто, но не подтверждено
    цитатой, а это ровно то, что отличает подтверждённый профиль от догадки.
    """
    candidate = response.candidate
    if candidate is None:
        return False
    value = getattr(candidate, attr)
    has_value = bool(value) if isinstance(value, list) else value is not None
    if not has_value:
        return False
    evidence_fields = {item.field for item in response.evidence}
    return bool(evidence_fields & EVIDENCE_FIELD_NAMES[attr])


def compute_profile_quality_score(response: AnalysisResponse) -> int:
    """Считает Profile Quality Score по таблице `PROJECT_LOGIC §9.4` (0..100).

    Сумма фиксированных баллов ограничена 100 по построению таблицы
    (25+20+20+10+10+10+5), поэтому дополнительная проверка диапазона здесь не
    нужна — `TalentPoolDecision.profile_quality_score` (`Percent`) уже
    провалидирует итог на границе домена.
    """
    score = sum(
        points for attr, points in _FIELD_POINTS.items() if has_confirmed_field(response, attr)
    )
    if response.candidate is not None and response.candidate.telegram_username is not None:
        score += CONTACT_POINTS
    if response.message_class == MessageClass.CANDIDATE:
        score += SEEKING_POINTS
    return score
