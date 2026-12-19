"""Конфигурация локального префильтра (Phase 4, `config/filters.yaml`).

Списки фраз — по языкам (`en`/`ru`/`uk`, `LanguageCode`), ADR-0009. Регулярки
опыта и контактов сюда намеренно не входят: они живут в коде
(`filtering/signals.py`), не в YAML — `docs/phases/phase-4.md`: «регулярки
опыта/контактов в filtering/signals.py (не в YAML), их нужно тестировать».

Домен не содержит логики принятия решения (Phase 4 — `filtering/prefilter.py`),
только контракт данных, как и другие `*Config` в `domain/models.py`.
"""

from pydantic import Field

from candidate_parser.domain.base import NonEmptyStr, PositiveInt, _ConfigModel


class PhraseSignals(_ConfigModel):
    """Список фраз одной категории сигналов, разбитый по языку.

    Пустой список для языка — не ошибка сама по себе: фразы подбираются и
    выверяются постепенно, не все категории обязаны иметь фразы на всех трёх
    языках одновременно (см. предупреждение в `phase-4.md` про гэп uk/ru/en).
    """

    en: list[NonEmptyStr] = Field(default_factory=list)
    ru: list[NonEmptyStr] = Field(default_factory=list)
    uk: list[NonEmptyStr] = Field(default_factory=list)


class WeakSignalWords(_ConfigModel):
    """Дополнительные (слабые) сигналы — не решают сами по себе (ADR-0009 шаг 5).

    `tech_words` — один список без деления по языку: названия технологий
    (`python`, `react`, `aws`) пишутся одинаково независимо от языка сообщения.
    """

    role_words: PhraseSignals = Field(default_factory=PhraseSignals)
    tech_words: list[NonEmptyStr] = Field(default_factory=list)
    location_words: PhraseSignals = Field(default_factory=PhraseSignals)
    work_mode_words: PhraseSignals = Field(default_factory=PhraseSignals)


class FilterThresholds(_ConfigModel):
    """Числовые пороги решения, не выражаемые списком фраз."""

    # Сколько слабых сигналов нужно вместе с первым лицом, чтобы не отклонить
    # сообщение (ADR-0009, шаг 5 порядка решения).
    min_weak_signals_with_first_person: PositiveInt = 2
    # Текст длиннее этого порога обрезается ДО сопоставления сигналов: и защита
    # бюджета (не отдавать модели избыточный текст), и защита от непредсказуемой
    # стоимости регулярок на аномально длинном вводе (requirement 7).
    max_text_length: PositiveInt = 4000


class FiltersConfig(_ConfigModel):
    """Полная конфигурация локального префильтра (ADR-0009, `PROJECT_LOGIC §8` шаг 4)."""

    strong_job_seeking: PhraseSignals
    first_person: PhraseSignals
    hiring_subject: PhraseSignals
    advertising: PhraseSignals
    weak_signals: WeakSignalWords = Field(default_factory=WeakSignalWords)
    thresholds: FilterThresholds = Field(default_factory=FilterThresholds)
