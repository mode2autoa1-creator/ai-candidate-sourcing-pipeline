"""Контракты AI-анализа: запрос в n8n и ответ модели.

Разделение обязанностей (ADR-0006, `PROJECT_LOGIC §11`):
- модель возвращает ТОЛЬКО извлечённые факты, evidence, отсутствие данных (`null`)
  и enum-вердикты;
- модель НЕ возвращает итоговый числовой score, profile_quality_score, role_fit,
  процент совпадения и решение о Talent Pool — их считает/принимает код.

Запрет реализован структурно: `extra="forbid"` на каждой модели отвергает любое
непредусмотренное поле (в т.ч. `role_fit`, `profile_quality_score`), а enum-типы
отвергают число там, где ждём вердикт.

Строгие frozen-модели; текст сохраняется без нормализации (evidence — требование 6).
Безопасное форматирование ошибок — общий `sanitized_validation_message`
(`domain/errors.py`): исходный текст и персональные значения в ошибку не попадают.

Модели анализа вынесены из `models.py` в отдельный файл ради читаемости; общую
строгую базу и строковые типы берут из `domain/base.py`. Домен не зависит от Telethon.
"""

from collections.abc import Iterable
from typing import Annotated, TypeVar

from pydantic import BeforeValidator, Field

from candidate_parser import SCHEMA_VERSION
from candidate_parser.domain.base import IdStr, NonEmptyStr, NonNegInt, _StrictModel
from candidate_parser.domain.enums import (
    AxisState,
    MessageClass,
    MessageLanguage,
    PrefilterDecision,
    RoleVerdict,
    WorkMode,
)
from candidate_parser.domain.models import SourceMessage, VacancyConfig

# Уверенность в том, что это соискатель: 0.0–1.0. Это НЕ score совпадения и НЕ
# решение о сохранении — их считает код. candidate_confidence разрешён ADR-0006
# как отдельная шкала (`PROJECT_LOGIC §8 шаг 11`).
Confidence = Annotated[float, Field(ge=0.0, le=1.0)]

# Опыт в годах, строгое неотрицательное целое; `null`, если не выводится из текста.
ExperienceYears = Annotated[int, Field(strict=True, ge=0)]

_ListItemT = TypeVar("_ListItemT")


def _wrap_bare_scalar(value: object) -> object:
    """Обернуть одиночную строку в список; остальное отдать валидатору как есть.

    Терпимость намеренно узкая (ADR-0016): коэрсится ТОЛЬКО `str`. `dict`, число,
    `None` и любой другой тип по-прежнему падают, а обёрнутая строка обязана
    пройти собственную валидацию элемента (`NonEmptyStr` отвергнет `""`, enum —
    неизвестное значение). Пустого значения из ничего не появляется.
    """
    if isinstance(value, str):
        return [value]
    return value


# Список, терпимый к скаляру от модели. DeepSeek регулярно возвращает единственное
# значение голой строкой (`"Fintech"`) вместо списка (`["Fintech"]`) — на проде это
# стоило 18 сообщений, все на `candidate.industries`, и стало главной причиной
# `analysis_failed` после фикса `axes.role` (ADR-0016).
#
# Это дефект ФОРМАТА, а не смысла: строка уже несёт ровно один элемент, поэтому
# оборачиваем её вместо того, чтобы отвергнуть весь ответ модели. Исключение из
# «некорректный тип падает, а не молча приводится» (`domain/base.py`) —
# зарегистрированное и ограниченное ровно этим случаем.
LenientList = Annotated[list[_ListItemT], BeforeValidator(_wrap_bare_scalar)]


# ---------------------------------------------------------------------------
# Запрос: Python → n8n (BUILD_SPEC §10.3)
# ---------------------------------------------------------------------------


class RequestSource(_StrictModel):
    """Идентификация источника для отчёта и промпта: id и человекочитаемое имя."""

    id: IdStr
    name: NonEmptyStr


class PrefilterResult(_StrictModel):
    """Итог локального префильтра, прикладываемый к запросу.

    Только контракт данных. Логика префильтра — Phase 4, здесь её нет.
    """

    decision: PrefilterDecision
    signals: list[NonEmptyStr] = Field(default_factory=list)


class DisqualifierItem(_StrictModel):
    """Один пункт `disqualifiers` вакансии со стабильным ID (Phase 6.1).

    `VacancyConfig.disqualifiers` — список строк, которые пишет рекрутер в
    YAML (порядок — авторский, не алфавитный). `id` присваивается КОДОМ по
    порядковому номеру в этом списке (`dq_1`, `dq_2`, …) — не моделью и не
    хэшем текста: порядковый номер стабилен, пока конфиг вакансии не
    меняется, а хэш текста менялся бы при любой правке формулировки без
    изменения сути условия (`from_config`, ниже). Модель ссылается на `id` в
    `TriggeredDisqualifier`, а не пересказывает текст — иначе сопоставление
    сработавшего условия с конкретным пунктом вакансии было бы нечётким и
    невоспроизводимым (тот же принцип, что enum-вердикты вместо чисел,
    ADR-0006).
    """

    id: IdStr
    text: NonEmptyStr


class VacancyPromptView(_StrictModel):
    """Вакансия так, как её видит DeepSeek — без служебных полей `VacancyConfig`.

    `notification_threshold`, `min_coverage`, `report_cooldown_days` решают,
    отправлять ли отчёт и когда (Phase 6-7, `matching/`) — код, не модель
    (ADR-0006). Передавать их в промпт незачем для извлечения/сопоставления и
    небезопасно: подсказка о собственном пороге прохождения — ровно то, что
    могла бы попытаться нащупать message-инъекция (`SECURITY.md §3.2`).
    `active` тоже не входит: на этот уровень должны попадать уже только
    отфильтрованные активные вакансии (см. `build_vacancy_prompt_views`), а не
    признак, по которому шёл отбор.
    """

    id: IdStr
    title: NonEmptyStr
    role_aliases: list[NonEmptyStr] = Field(default_factory=list)
    must_have: list[NonEmptyStr] = Field(default_factory=list)
    nice_to_have: list[NonEmptyStr] = Field(default_factory=list)
    disqualifiers: list[DisqualifierItem] = Field(default_factory=list)
    minimum_experience_years: NonNegInt = 0
    accepted_locations: list[NonEmptyStr] = Field(default_factory=list)
    accepted_work_modes: list[WorkMode] = Field(default_factory=list)

    @classmethod
    def from_config(cls, vacancy: VacancyConfig) -> "VacancyPromptView":
        """Строит модель-facing представление из полного `VacancyConfig`.

        `disqualifiers` нумеруется по порядку в `vacancy.disqualifiers`
        (1-индексация, `dq_1`, `dq_2`, …) — детерминированно для одного и
        того же конфига, требование 2 Phase 6.1.
        """
        return cls(
            id=vacancy.id,
            title=vacancy.title,
            role_aliases=vacancy.role_aliases,
            must_have=vacancy.must_have,
            nice_to_have=vacancy.nice_to_have,
            disqualifiers=[
                DisqualifierItem(id=f"dq_{index}", text=text)
                for index, text in enumerate(vacancy.disqualifiers, start=1)
            ],
            minimum_experience_years=vacancy.minimum_experience_years,
            accepted_locations=vacancy.accepted_locations,
            accepted_work_modes=vacancy.accepted_work_modes,
        )


def build_vacancy_prompt_views(vacancies: Iterable[VacancyConfig]) -> list[VacancyPromptView]:
    """Вакансии → модель-facing представление, отсортированное по `id`.

    Тот же приём, что `config.py::serialize_vacancies_for_prompt`: сортировка по
    `id` даёт детерминированный порядок независимо от порядка на входе
    (COST_MODEL §3 — один и тот же набор вакансий обязан давать один и тот же
    статичный префикс промпта, иначе cache hit превращается в miss).

    Вызывающий код отвечает за то, чтобы передавать уже отфильтрованные
    `active=True` вакансии — эта функция их не фильтрует, так же как и
    `serialize_vacancies_for_prompt`.
    """
    return [
        VacancyPromptView.from_config(vacancy)
        for vacancy in sorted(vacancies, key=lambda vacancy: vacancy.id)
    ]


class AnalysisRequest(_StrictModel):
    """Полезная нагрузка запроса анализа.

    Несёт исходное сообщение (с публичными данными автора), решение префильтра и
    активные вакансии. `schema_version`/`request_id` — конверт запроса.

    `vacancies` — `VacancyPromptView`, не `VacancyConfig`: внутренние пороги и
    cooldown вакансии в запрос к модели не попадают (требование 2 Phase 5).
    """

    schema_version: str = SCHEMA_VERSION
    request_id: NonEmptyStr
    source: RequestSource
    message: SourceMessage
    prefilter: PrefilterResult
    vacancies: list[VacancyPromptView] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Ответ: модель через n8n → Python (PROJECT_LOGIC §11)
# ---------------------------------------------------------------------------


class Evidence(_StrictModel):
    """Подтверждение вывода: имя поля + короткая цитата из исходного текста.

    `quote` не нормализуется — это дословный фрагмент сообщения (требование 6).
    Нет evidence → значение поля обязано быть `null` (см. `CandidateProfile`).
    """

    field: NonEmptyStr
    quote: str


class CandidateProfile(_StrictModel):
    """Извлечённый профиль кандидата.

    Отсутствие данных — строго `null`, не пустая строка и не догадка (требование 5):
    строковые поля имеют тип `NonEmptyStr | None`, поэтому `""` отвергается —
    модель обязана вернуть `null`.
    """

    name: NonEmptyStr | None = None
    telegram_username: NonEmptyStr | None = None
    roles: LenientList[NonEmptyStr] = Field(default_factory=list)
    seniority: NonEmptyStr | None = None
    experience_years: ExperienceYears | None = None
    skills: LenientList[NonEmptyStr] = Field(default_factory=list)
    industries: LenientList[NonEmptyStr] = Field(default_factory=list)
    location: NonEmptyStr | None = None
    work_modes: LenientList[WorkMode] = Field(default_factory=list)
    languages: LenientList[NonEmptyStr] = Field(default_factory=list)
    salary_expectation: NonEmptyStr | None = None
    notice_period: NonEmptyStr | None = None


class VacancyAxes(_StrictModel):
    """Состояние шести осей скоринга для одной вакансии.

    Все оси обязательны: пропуск или лишняя ось — невалидный ответ. `unknown`
    отличается от `conflict` (`PROJECT_LOGIC §11.2`).
    """

    role: AxisState
    must_have: AxisState
    experience: AxisState
    industry: AxisState
    location: AxisState
    language: AxisState


class TriggeredDisqualifier(_StrictModel):
    """Одно сработавшее исключающее условие вакансии (Phase 6.1).

    `disqualifier_id` — ссылка на `id` одного из
    `VacancyPromptView.disqualifiers`, отправленных именно в этом запросе, а
    НЕ пересказ текста условия: код (`integrations/n8n_client.py::
    _parse_response`) проверяет, что `disqualifier_id` реально принадлежит
    вакансии из отправленного набора, тем же способом и с тем же правом на
    ровно один response-retry, что и сам `vacancy_id` (требование 5). Один
    bool здесь недостаточен (требование 4): непрозрачен и не даёт проверить,
    какое именно условие сработало и почему.

    `evidence` — короткая цитата из сообщения кандидата, подтверждающая
    срабатывание (тот же принцип, что `Evidence.quote` — не нормализуется,
    требование 6).
    """

    disqualifier_id: IdStr
    evidence: str


class VacancyAssessment(_StrictModel):
    """Оценка соответствия одной активной вакансии.

    `role_verdict` и `axes` — enum-вердикты, не числа. Итоговый score из них
    считает код (ADR-0006); здесь чисел нет намеренно.

    `triggered_disqualifiers` — обязательное поле (без значения по
    умолчанию): модель обязана вернуть пустой список, если ни одно условие
    не сработало, а не опустить поле (требование 6, Phase 6.1). Решение о
    том, что сработавший disqualifier означает для скоринга/gate — код
    (`matching/scoring.py`), не эта модель.
    """

    vacancy_id: IdStr
    role_verdict: RoleVerdict
    axes: VacancyAxes
    matched: LenientList[NonEmptyStr] = Field(default_factory=list)
    conflicts: LenientList[NonEmptyStr] = Field(default_factory=list)
    unknown: LenientList[NonEmptyStr] = Field(default_factory=list)
    triggered_disqualifiers: list[TriggeredDisqualifier]


class AnalysisResponse(_StrictModel):
    """Провалидированный ответ модели.

    Содержит классификацию, `candidate_confidence`, язык, извлечённый профиль,
    evidence и пооосную оценку вакансий. НЕ содержит итогового score,
    profile_quality_score и решения о Talent Pool — `extra="forbid"` отвергнет их,
    если модель попытается вернуть (ADR-0006, требование 4).
    """

    message_class: MessageClass
    candidate_confidence: Confidence
    language: MessageLanguage
    candidate: CandidateProfile | None = None
    evidence: list[Evidence] = Field(default_factory=list)
    vacancy_assessments: list[VacancyAssessment] = Field(default_factory=list)
