"""Downstream-обвязка над `filtering.evaluate_prefilter` (Phase 4).

Первый настоящий `DownstreamHandler` для `IngestionPipeline` (Phase 3 знала
только заглушку). Единственная ответственность этого модуля — превратить
решение чистой функции `evaluate_prefilter` в `DownstreamOutcome`: статус,
в который переводить строку `processed_messages`, и аудит решения. Сам файл
не трогает storage/сеть — пишет результат `IngestionPipeline.attempt_downstream`
(`services/ingestion.py`), единственная точка записи (`PROJECT_RULES §3`).

`reject` → `prefilter_rejected` (терминальный статус фильтрации, был в CHECK
`001_initial.sql` с самого начала, не использовался ни одним кодом до Phase 4):
отклонённое сообщение не попадает в очередь AI-анализа — оно просто не
получает `pending_analysis`, а любой будущий читатель `pending_analysis`
(Phase 5+) физически не увидит эту строку.

`analyze`/`strong_analyze` → `pending_analysis` (уже существующий статус,
раньше — единственный исход downstream-заглушки, теперь один из двух исходов
реального решения). Само решение (`reject`/`analyze`/`strong_analyze`)
сохраняется отдельно в `prefilter_decision` для аудита — статус один и тот же
для `analyze`/`strong_analyze`, но различие видно по этой колонке.

`FiltersConfig` передаётся уже загруженным и провалидированным
(`config.py::load_filters`, вызывается ОДИН раз при старте вызывающим кодом,
до `run_ingestion`): невалидный `config/filters.yaml` останавливает запуск
`ConfigError`'ом ещё до того, как появится хоть один `IngestionPipeline` —
`make_prefilter_downstream` в принципе не может ни перечитать, ни
провалидировать конфиг заново, у неё нет параметра-пути, только уже готовый
объект.
"""

from candidate_parser.domain.enums import PrefilterDecision
from candidate_parser.domain.filters import FiltersConfig
from candidate_parser.domain.models import SourceMessage
from candidate_parser.filtering import evaluate_prefilter
from candidate_parser.services.ingestion import (
    DownstreamHandler,
    DownstreamOutcome,
    DownstreamStatus,
)

# Уже существующие статусы `processed_messages` (`001_initial.sql`) — новый
# статус не понадобился, только новое РЕШЕНИЕ, кто в какой из них попадает.
# Аннотированы `DownstreamStatus` (не голый `str`), иначе mypy strict не
# примет присвоение в `DownstreamOutcome.status` (requirement 1).
_REJECTED_STATUS: DownstreamStatus = "prefilter_rejected"
_PENDING_ANALYSIS_STATUS: DownstreamStatus = "pending_analysis"


def make_prefilter_downstream(config: FiltersConfig) -> DownstreamHandler:
    """Строит `DownstreamHandler`, замыкающий уже загруженный `FiltersConfig`.

    Вызывать `evaluate_prefilter` из этой замыкающей функции, а не строить
    её заново на каждое сообщение — конфиг грузится и валидируется один раз
    при старте (см. докстринг модуля), а не на каждый вызов downstream.
    """

    async def _downstream(message: SourceMessage) -> DownstreamOutcome:
        # `message.text` — исходный, ненормализованный текст (`SourceMessage`
        # не меняется, требование 8): нормализация происходит только внутри
        # `evaluate_prefilter`/`filtering.signals`, здесь — ни разу.
        result = evaluate_prefilter(message.text, config)
        status = (
            _REJECTED_STATUS
            if result.decision == PrefilterDecision.REJECT
            else _PENDING_ANALYSIS_STATUS
        )
        return DownstreamOutcome(
            status=status,
            prefilter_decision=result.decision.value,
            prefilter_signals=tuple(result.signals),
        )

    return _downstream
