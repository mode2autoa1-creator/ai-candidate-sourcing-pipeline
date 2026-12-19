"""Перечисления домена.

Технические коды языков — строго нижний регистр `uk` / `ru` / `en` (ISO 639-1).
`uk` — украинский. Строка `UK` как код украинского запрещена: это код региона,
а не языка, и его появление в конфиге — ошибка (project invariants «Языки»).
"""

from enum import StrEnum


class LanguageCode(StrEnum):
    """Технический код языка. Значение — то, что пишут в YAML."""

    UK = "uk"
    RU = "ru"
    EN = "en"


class WorkMode(StrEnum):
    """Формат работы вакансии/кандидата."""

    REMOTE = "remote"
    HYBRID = "hybrid"
    OFFICE = "office"


class PrefilterDecision(StrEnum):
    """Итог локального префильтра (`BUILD_SPEC §9.1`).

    `reject` — очевидный мусор, до модели не доходит.
    `analyze` — сомнительно, но отдаём модели.
    `strong_analyze` — явный сигнал поиска работы.
    """

    REJECT = "reject"
    ANALYZE = "analyze"
    STRONG_ANALYZE = "strong_analyze"


class MessageClass(StrEnum):
    """Класс сообщения по версии модели (`prompts/…`, `PROJECT_LOGIC §8 шаг 6`)."""

    CANDIDATE = "candidate"
    VACANCY = "vacancy"
    RECRUITER_OR_AGENCY = "recruiter_or_agency"
    SERVICE_OR_ADVERTISING = "service_or_advertising"
    CONVERSATION = "conversation"
    UNCERTAIN = "uncertain"


class RoleVerdict(StrEnum):
    """Вердикт модели о совпадении роли (ADR-0006). Не число — enum.

    Код превращает вердикт в баллы; модель баллов не выставляет.
    """

    EXACT = "exact"
    RELATED = "related"
    UNRELATED = "unrelated"
    UNKNOWN = "unknown"


class AxisState(StrEnum):
    """Состояние одной оси скоринга (`PROJECT_LOGIC §11.2`).

    `unknown` — данных нет; НЕ то же самое, что `conflict` — прямое противоречие.
    """

    MATCH = "match"
    CONFLICT = "conflict"
    UNKNOWN = "unknown"


class MessageLanguage(StrEnum):
    """Определённый моделью язык сообщения.

    Шире, чем `LanguageCode`: модель может увидеть смешанный или иной язык.
    Коды uk/ru/en совпадают с `LanguageCode`, но это разные перечисления —
    whitelist источника и результат детекции не одно и то же.
    """

    UK = "uk"
    RU = "ru"
    EN = "en"
    MIXED = "mixed"
    OTHER = "other"
