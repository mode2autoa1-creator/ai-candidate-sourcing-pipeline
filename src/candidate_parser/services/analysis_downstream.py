"""Handler-обвязка над `N8nAnalysisClient` (Phase 5, второй шаг).

Единственная ответственность этого модуля — превратить один вызов
`N8nAnalysisClient.analyze` в `AnalysisOutcome`: что случилось и что с этим
делать (сохранить, вернуть в очередь или считать терминально неудачным).
Симметрично `services/prefilter_downstream.py` (handler-обвязка над
`filtering.evaluate_prefilter`), но здесь решение НЕ принимает чистая
функция — оно зависит от типа исключения `integrations/errors.py`, поэтому
это уже не совсем «чистая функция», а тонкий классификатор ошибок сети.

Ничего не пишет в storage — это делает `services/analysis_worker.py`
(claim/attempt/resolve), единственная точка записи для analysis-конвейера
(`PROJECT_RULES §3`).

## Классификация исходов `client.analyze()` (hardening-шаг, пункты 4/5)

* `N8nResponseError` (невалидный JSON/`AnalysisResponse`, ИЛИ `vacancy_id` вне
  отправленного набора — оба случая уже прошли предусмотренный внутренний
  повтор клиента, см. `integrations/n8n_client.py::_parse_response`,
  `PROJECT_LOGIC §19.4`) → `analysis_failed`, немедленно: клиент уже
  исчерпал единственный разрешённый response-retry, следующая попытка с тем
  же контентом не изменит исход.
* `N8nUpstreamError` (клиент исчерпал СВОИ upstream-повторы на 5xx) →
  `pending_analysis` («возвращай в очередь согласно существующей политике»):
  апстрим (DeepSeek) мог освободиться к следующему проходу воркера —
  исчерпание внутри ОДНОЙ попытки клиента не означает исчерпание на
  масштабе периодического опроса.
* `N8nConnectionError` (n8n недоступен на транспортном уровне) →
  `pending_analysis` — тот же аргумент («ошибки соединения... возвращай в
  очередь»).
* `N8nClientError` (n8n отклонил запрос кодом 4xx) — РАЗДЕЛЁН по
  `status_code` (пункт 4 hardening-задачи):
  * `408 Request Timeout`, `425 Too Early`, `429 Too Many Requests` —
    коды, которые сам HTTP считает временными по своей природе (клиент/
    прокси попросил повторить позже) — → `pending_analysis`, внешний retry
    через очередь. Клиент (`N8nAnalysisClient._send_once`) НЕ повторяет их
    внутри себя (только 5xx попадает в `_send_with_upstream_retry`) — так
    ровно ОДИН уровень (внешний, across-tick) когда-либо повторяет этот
    сбой, перемножения с внутренним retry-бюджетом клиента нет.
  * Любой другой 4xx (400/401/403/404/409/422/... — подпись, схема,
    payload) — не самоисправляющаяся ошибка конфигурации: повтор с тем же
    телом не изменит исход → `analysis_failed`, терминально сразу, без
    траты попыток на заведомо безнадёжный retry.

`_check_vacancy_ids`/`UnknownVacancyIdError`, ранее жившие в этом модуле
(проверка ПОСЛЕ успешного `analyze()`, без права на повтор), убраны: пункт 5
hardening-задачи требует ровно один response-retry для этого случая — то же
поведение, что и «невалидный JSON», поэтому проверка перенесена внутрь
`N8nAnalysisClient._parse_response` (у клиента уже есть полный отправленный
`AnalysisRequest.vacancies`, а значит и множество отправленных `vacancy_id`,
без необходимости передавать что-то дополнительно) — и участвует в ТОМ ЖЕ
response-retry цикле, поднимая `N8nResponseError` после исчерпания.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass
from typing import Literal

from candidate_parser.domain.analysis import (
    AnalysisRequest,
    PrefilterResult,
    RequestSource,
    build_vacancy_prompt_views,
)
from candidate_parser.domain.models import SourceConfig, SourceMessage, VacancyConfig
from candidate_parser.integrations.errors import (
    N8nClientError,
    N8nConnectionError,
    N8nResponseError,
    N8nUpstreamError,
)
from candidate_parser.integrations.n8n_client import N8nAnalysisClient

_LOGGER = logging.getLogger(__name__)

RequestIdFactory = Callable[[], str]

# Итог одного вызова `N8nAnalysisClient.analyze` внутри analysis-воркера — не
# то же самое, что `services.ingestion.DownstreamStatus`: это другой,
# независимый конвейер состояний (см. докстринг модуля и требование 2 —
# «не смешивать»).
AnalysisAttemptStatus = Literal["analysis_completed", "analysis_failed", "pending_analysis"]

# 4xx-коды, которые HTTP-семантика сама считает временными (клиент/прокси
# просит повторить позже), а не ошибкой конфигурации/подписи (пункт 4
# hardening-задачи). Ни один из них клиент (`integrations/n8n_client.py`) не
# повторяет внутри себя — только 5xx попадает в `_send_with_upstream_retry` —
# поэтому единственный уровень, повторяющий эти коды, внешний (across-tick),
# без перемножения с внутренним retry-бюджетом клиента.
_RETRYABLE_CLIENT_STATUS_CODES = frozenset({408, 425, 429})


def _default_request_id() -> str:
    return str(uuid.uuid4())


@dataclass(frozen=True, slots=True)
class AnalysisOutcome:
    """Что случилось при попытке анализа и что с этим делать дальше.

    `error_code` — класс исключения, заполнен всегда, кроме
    `status="analysis_completed"`. `error_detail` — `str(exc)` (ADR-0013):
    для всего семейства `N8n*Error` это уже безопасный, санитизированный
    текст (`reason`/`status_code`, без входных значений — проверено построчно
    в `integrations/errors.py`/`domain/errors.py`), заполняется здесь же, где
    и `error_code`. `analysis_result_json` — `AnalysisResponse.model_dump_json()`,
    заполнен только при успехе. `usage_json` — `AnalysisUsage` как JSON
    (ADR-0015, `docs/COST_MODEL.md §3.2`), тоже только при успехе, и `None`
    даже тогда, если DeepSeek/n8n не прислали `usage` (в т.ч. пока n8n не
    обновлён на эту версию воркфлоу) — отсутствие/некорректность usage НЕ
    влияет на `status`, это чисто observability
    (`integrations/n8n_client.py::_parse_usage`).
    """

    status: AnalysisAttemptStatus
    error_code: str | None = None
    error_detail: str | None = None
    analysis_result_json: str | None = None
    usage_json: str | None = None


AnalysisHandler = Callable[[SourceMessage, PrefilterResult], Awaitable[AnalysisOutcome]]


def make_analysis_downstream(
    client: N8nAnalysisClient,
    *,
    sources: Sequence[SourceConfig],
    vacancies: Sequence[VacancyConfig],
    request_id_factory: RequestIdFactory = _default_request_id,
) -> AnalysisHandler:
    """Строит `AnalysisHandler`, замыкающий уже загруженные `sources`/`vacancies`.

    Тот же приём, что `make_prefilter_downstream(config)`: конфигурация
    загружена и провалидирована ОДИН раз вызывающим кодом (до создания
    воркера), а не перечитывается на каждое сообщение — у фабрики нет
    параметра-пути. `vacancies` фильтруются на `active=True` и превращаются
    в `VacancyPromptView` ОДИН раз здесь (не на каждый вызов): один и тот же
    объект списка переиспользуется для каждого запроса — гарантирует
    байт-в-байт одинаковую сериализацию вакансий между вызовами (требование
    3, COST_MODEL §3), а не просто одинаковый результат сортировки.
    """
    vacancy_views = build_vacancy_prompt_views(vacancy for vacancy in vacancies if vacancy.active)
    source_names = {source.id: source.name for source in sources}

    async def _handler(message: SourceMessage, prefilter: PrefilterResult) -> AnalysisOutcome:
        request = AnalysisRequest(
            request_id=request_id_factory(),
            source=RequestSource(
                id=message.source_id,
                # Не ожидается промаха (source_id проходит через FK sources),
                # но не падаем на рассинхронизации конфига — сам id как имя
                # безопасен (не PII) и не хуже, чем остановка всей попытки.
                name=source_names.get(message.source_id, message.source_id),
            ),
            message=message,
            prefilter=prefilter,
            vacancies=vacancy_views,
        )
        try:
            result = await client.analyze(request)
        except N8nResponseError as exc:
            return AnalysisOutcome(
                status="analysis_failed", error_code=type(exc).__name__, error_detail=str(exc)
            )
        except N8nUpstreamError as exc:
            return AnalysisOutcome(
                status="pending_analysis", error_code=type(exc).__name__, error_detail=str(exc)
            )
        except N8nConnectionError as exc:
            return AnalysisOutcome(
                status="pending_analysis", error_code=type(exc).__name__, error_detail=str(exc)
            )
        except N8nClientError as exc:
            if exc.status_code in _RETRYABLE_CLIENT_STATUS_CODES:
                # 408/425/429 — сам HTTP считает это временным (пункт 4).
                return AnalysisOutcome(
                    status="pending_analysis",
                    error_code=type(exc).__name__,
                    error_detail=str(exc),
                )
            # Любой другой 4xx — конфигурация/подпись/payload не
            # самоисправляются повтором с тем же телом.
            return AnalysisOutcome(
                status="analysis_failed", error_code=type(exc).__name__, error_detail=str(exc)
            )

        return AnalysisOutcome(
            status="analysis_completed",
            analysis_result_json=result.response.model_dump_json(),
            usage_json=json.dumps(asdict(result.usage)) if result.usage is not None else None,
        )

    return _handler
