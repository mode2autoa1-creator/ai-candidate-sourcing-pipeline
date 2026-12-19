"""Контракт отчёта рекрутеру (Phase 7.1, `PROJECT_LOGIC §12`).

Данные, а не решение и не разметка (`PROJECT_RULES §3` — domain зависит
только от pydantic): собирает `matching/report.py::build_candidate_report`,
рендерит в безопасный Telegram HTML `matching/formatter.py::render_report`.
Ни один из этих двух модулей здесь не подключается — файл только описывает
форму данных.

Переиспользует уже существующие контракты вместо дублирования полей:
`ScoringResult` (relevance/coverage/matched/conflicts/unknown, ADR-0005) и
`TalentPoolDecision` (ADR-0007) — вложены целиком, а не расплющены, чтобы не
множить копии одних и тех же величин с риском рассинхронизации.

`CandidateReport` не хранит `source_url`/цитаты уже экранированными — это
контракт ДАННЫХ (сырые значения, как из `SourceMessage`/`AnalysisResponse`),
экранирование и валидация `href` — забота рендерера, не этого файла
(`PROJECT_RULES §3`: домен не решает, чистые функции `matching/` решают).
"""

from pydantic import Field

from candidate_parser.domain.analysis import ExperienceYears, VacancyAxes
from candidate_parser.domain.base import IdStr, NonEmptyStr, _StrictModel
from candidate_parser.domain.enums import MessageLanguage, WorkMode
from candidate_parser.domain.results import ScoringResult, TalentPoolDecision


class ReportedDisqualifier(_StrictModel):
    """Одно сработавшее исключающее условие, готовое для показа рекрутеру.

    Разрешает `disqualifier_id` (`dq_1`, …) в текст самого условия
    (`VacancyConfig.disqualifiers`, через `VacancyPromptView.from_config`) —
    рекрутёру не нужен технический ID, только формулировка. `evidence` —
    цитата кандидата (требование 6): не нормализуется, экранируется
    рендерером как любой другой кандидатский текст.
    """

    text: NonEmptyStr
    evidence: str


class VacancyMatchView(_StrictModel):
    """Один вакансийный матч, показанный в отчёте (лучший или дополнительный).

    `scoring` — результат `matching/scoring.py::score_assessment` целиком, не
    расплющен в отдельные поля: `relevance`/`coverage`/`matched`/`conflicts`/
    `unknown` и `scoring_version` остаются одной точкой правды (ADR-0005).
    `axes` — те же enum-состояния осей, из которых посчитан `scoring`: отчёт
    показывает их чек-листом (`PROJECT_LOGIC §12`).
    """

    vacancy_title: NonEmptyStr
    scoring: ScoringResult
    axes: VacancyAxes
    triggered_disqualifiers: list[ReportedDisqualifier] = Field(default_factory=list)


class CandidateReport(_StrictModel):
    """Данные для одного отчёта: кандидат + до двух вакансийных матчей.

    `best_match` обязателен, `additional_match` — максимум один
    (`PROJECT_LOGIC §8` шаг 10: «не нужно отправлять пять отдельных
    сообщений по одному кандидату»). Выбор «лучшее + дополнительное» — работа
    `build_candidate_report`, не этой модели.

    Контактные поля читаются из `AuthorMetadata` исходного сообщения
    (`telegram_username`/`telegram_user_id` — структурный факт Telegram), а
    не из `CandidateProfile.telegram_username` (значение, извлечённое
    моделью из текста) — надёжнее для контакта, который рекрутёр реально
    будет использовать.

    `fingerprint` — стабильный отпечаток для будущей дедупликации отчётов
    (Phase 7.2+): построен из идентичности кандидата, `best_match.vacancy_id`,
    `scoring_version` и `gate_version` (требование 7). Это НЕ замена
    `sent_reports` (ADR-0008, `UNIQUE(candidate_id, vacancy_id)` на реальном
    `candidate_id` из SQLite) — при отсутствии Candidate Index в этой фазе
    единственная доступная «идентичность» слабее (см. `matching/report.py`).
    """

    fingerprint: NonEmptyStr

    candidate_name: NonEmptyStr | None = None
    telegram_username: NonEmptyStr | None = None
    telegram_user_id: int | None = None

    source_id: IdStr
    source_name: NonEmptyStr
    source_url: str | None = None

    language: MessageLanguage
    roles: list[NonEmptyStr] = Field(default_factory=list)
    seniority: NonEmptyStr | None = None
    experience_years: ExperienceYears | None = None
    skills: list[NonEmptyStr] = Field(default_factory=list)
    industries: list[NonEmptyStr] = Field(default_factory=list)
    location: NonEmptyStr | None = None
    work_modes: list[WorkMode] = Field(default_factory=list)
    languages: list[NonEmptyStr] = Field(default_factory=list)

    best_match: VacancyMatchView
    additional_match: VacancyMatchView | None = None

    talent_pool: TalentPoolDecision
