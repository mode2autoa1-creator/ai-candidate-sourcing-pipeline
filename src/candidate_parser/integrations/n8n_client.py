"""HTTP-граница к n8n workflow `candidate_message_analysis` (Phase 5, ADR-0003/0010/0011).

Единственная ответственность `N8nAnalysisClient`: подписать `AnalysisRequest`
(ADR-0011/`SECURITY.md §4`), отправить его через `N8nTransport`, провалидировать
ответ как `AnalysisResponse`, снять best-effort `AnalysisUsage` (ADR-0015) и
вернуть оба как `AnalysisResult` — либо поднять одну из типизированных
ошибок `integrations/errors.py`. Никакой бизнес-логики, статусов
`processed_messages` или scoring — это `services/` (следующий шаг Phase 5,
отдельный от этой границы, `PROJECT_RULES §3`).

Два независимых, узко нацеленных механизма retry — тот же стиль, что уже
использован в `telegram/telethon_client.py` (не один общий helper, потому что
семантика разная, `PROJECT_RULES §6`: свой helper, ограниченный,
backoff+jitter, `tenacity` не добавляем):

* **upstream retry** (`_send_with_upstream_retry`) — n8n ОТВЕЧАЕТ, но кодом
  5xx (апстрим временно недоступен, например DeepSeek — `ARCHITECTURE.md
  §5.1`: «DeepSeek недоступен → ограниченный retry, затем analysis_failed»):
  ограниченное число попыток, экспоненциальный backoff с полным джиттером.
  Каждая попытка — заново подписанный запрос (свежие timestamp/nonce): иначе
  n8n отклонил бы повтор как replay (`webhook_nonces`, ADR-0011).
* **response retry** (`analyze`) — HTTP-ответ пришёл (2xx), но тело не
  парсится как JSON, не проходит `AnalysisResponse`, ИЛИ ссылается на
  `vacancy_id`/`disqualifier_id` вне отправленного набора (`_parse_response`,
  hardening-задача пункт 5 / Phase 6.1 требование 5 — та же категория «ответ
  не соответствует ожиданию», что и невалидная схема) — `PROJECT_LOGIC
  §19.4`/COST_MODEL §5: «разрешён ровно один повтор»: ровно одна
  дополнительная попытка, без backoff — это не сетевая проблема, а
  невалидный контент, ждать нет смысла.

Транспортная недоступность самого n8n (`N8nConnectionError` — DNS/connect/
timeout) НЕ повторяется здесь вообще: `ARCHITECTURE.md §5.1` — «n8n
недоступен → статус pending_analysis, повтор позже» — это внешний повтор
через `services/ingestion.py` (сообщение остаётся в очереди и подбирается
периодическим обслуживанием), а не цикл внутри одной попытки анализа.

Идемпотентность/конверт запроса (`request_id`, `timestamp`, `nonce`) в тело
модельного промпта не попадают (requirement 5): `timestamp`/`nonce`/
`signature` уходят HTTP-заголовками (ADR-0011), отдельно от JSON-тела
`AnalysisRequest`, которое несёт `vacancies`/`message` — то, что реально
становится содержимым промпта DeepSeek на стороне n8n (вне этого репозитория,
ADR-0003). Подпись считается по байтам тела как есть — эта граница не
нарушается перестановкой полей внутри тела запроса.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from pydantic import ValidationError

from candidate_parser.domain.analysis import AnalysisRequest, AnalysisResponse
from candidate_parser.domain.errors import sanitized_validation_message
from candidate_parser.integrations.errors import (
    N8nClientError,
    N8nResponseError,
    N8nUpstreamError,
)
from candidate_parser.integrations.signing import (
    NONCE_HEADER,
    SCHEMA_VERSION_HEADER,
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    sign_request,
)
from candidate_parser.integrations.transport import N8nTransport

_LOGGER = logging.getLogger(__name__)

NowFunc = Callable[[], datetime]
NonceFunc = Callable[[], str]
JitterFunc = Callable[[], float]
SleepFunc = Callable[[float], Awaitable[None]]

DEFAULT_TIMEOUT_SECONDS = 10.0
DEFAULT_MAX_UPSTREAM_RETRIES = 2
DEFAULT_MAX_RESPONSE_RETRIES = 1
DEFAULT_UPSTREAM_BASE_DELAY_SECONDS = 0.5
DEFAULT_UPSTREAM_MAX_DELAY_SECONDS = 5.0


@dataclass(frozen=True, slots=True)
class AnalysisUsage:
    """DeepSeek token/cache usage for one call (`docs/COST_MODEL.md §3.2`).

    Best-effort observability, NOT part of the model's semantic answer —
    unlike every other type in this boundary, a missing/malformed usage
    object must never fail the analysis (see `_parse_usage`), so this is a
    plain dataclass rather than a `domain/base.py::_StrictModel`:
    `extra="forbid"` would be the wrong contract for a field DeepSeek's API
    can add to, omit, or rename at any time without it being our schema to
    enforce.
    """

    prompt_cache_hit_tokens: int | None
    prompt_cache_miss_tokens: int | None
    completion_tokens: int | None
    total_tokens: int | None


@dataclass(frozen=True, slots=True)
class AnalysisResult:
    """`analyze()`'s return value: the validated answer plus best-effort usage."""

    response: AnalysisResponse
    usage: AnalysisUsage | None


def _opt_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _parse_usage(raw: object) -> AnalysisUsage | None:
    """Extracts `AnalysisUsage` from the `usage` object DeepSeek's HTTP
    response carries, forwarded as-is by the n8n workflow's `Extract...`
    node. NEVER raises — any unexpected shape (missing key, wrong type,
    absent field entirely on an n8n deploy that hasn't picked up this
    change yet) degrades to `None`, not a failed analysis. Unknown sibling
    keys are ignored rather than rejected, for the same reason `AnalysisUsage`
    itself isn't a `_StrictModel` (see its docstring).
    """
    if not isinstance(raw, dict):
        return None
    return AnalysisUsage(
        prompt_cache_hit_tokens=_opt_int(raw.get("prompt_cache_hit_tokens")),
        prompt_cache_miss_tokens=_opt_int(raw.get("prompt_cache_miss_tokens")),
        completion_tokens=_opt_int(raw.get("completion_tokens")),
        total_tokens=_opt_int(raw.get("total_tokens")),
    )


class _InvalidAnalysisPayload(Exception):
    """Внутренний маркер: тело ответа не разобрать/не провалидировать.

    Не публичный — наружу из `analyze()` уходит только `N8nResponseError`,
    после исчерпания response-retry (см. докстринг модуля).
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _default_nonce() -> str:
    # 128 бит энтропии, hex — ASCII, безопасно для canonical payload
    # (`integrations/signing.py`) без дополнительного экранирования.
    return secrets.token_hex(16)


class N8nAnalysisClient:
    """Клиент workflow `candidate_message_analysis` за интерфейсом `N8nTransport`.

    `transport` — единственная точка ввода-вывода (requirement 4): тесты
    подставляют fake, реальный код — `integrations.transport.HttpxN8nTransport`.
    `hmac_secret` — тот же секрет, что в n8n Code-node (`SECURITY.md §1`,
    `PARSER_N8N_HMAC_SECRET`); этот класс никогда его не логирует и не хранит
    нигде, кроме как для вычисления подписи (requirement 7).
    """

    def __init__(
        self,
        *,
        transport: N8nTransport,
        analysis_url: str,
        hmac_secret: bytes,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_upstream_retries: int = DEFAULT_MAX_UPSTREAM_RETRIES,
        max_response_retries: int = DEFAULT_MAX_RESPONSE_RETRIES,
        upstream_base_delay_seconds: float = DEFAULT_UPSTREAM_BASE_DELAY_SECONDS,
        upstream_max_delay_seconds: float = DEFAULT_UPSTREAM_MAX_DELAY_SECONDS,
        now: NowFunc = lambda: datetime.now(UTC),
        nonce: NonceFunc = _default_nonce,
        sleep: SleepFunc = asyncio.sleep,
        jitter: JitterFunc = random.random,
    ) -> None:
        self._transport = transport
        self._analysis_url = analysis_url
        self._hmac_secret = hmac_secret
        self._timeout_seconds = timeout_seconds
        self._max_upstream_retries = max_upstream_retries
        self._max_response_retries = max_response_retries
        self._upstream_base_delay_seconds = upstream_base_delay_seconds
        self._upstream_max_delay_seconds = upstream_max_delay_seconds
        self._now = now
        self._nonce = nonce
        self._sleep = sleep
        self._jitter = jitter

    async def analyze(self, request: AnalysisRequest) -> AnalysisResult:
        """Отправляет `request`, возвращает провалидированный `AnalysisResponse`
        плюс best-effort `AnalysisUsage` (ADR-0015, `docs/COST_MODEL.md §3.2`)
        как `AnalysisResult`.

        Поднимает `N8nConnectionError` (транспорт недоступен — не
        повторяется здесь), `N8nClientError` (4xx — конфигурация/подпись, не
        повторяется), `N8nUpstreamError` (5xx — upstream-повторы исчерпаны)
        или `N8nResponseError` (невалидный JSON/`AnalysisResponse`, либо
        ответ ссылается на `vacancy_id`/`disqualifier_id` вне отправленного
        набора — все случаи после одного повтора, hardening-задача пункт 5 /
        Phase 6.1 требование 5). Ни разу не логирует ни тело запроса, ни
        тело ответа (requirement 7) — только факты о попытке (счётчик, класс
        причины).
        """
        body = request.model_dump_json().encode("utf-8")
        schema_version = request.schema_version
        sent_vacancy_ids = frozenset(vacancy.id for vacancy in request.vacancies)
        sent_disqualifier_ids = {
            vacancy.id: frozenset(item.id for item in vacancy.disqualifiers)
            for vacancy in request.vacancies
        }

        response_retries_left = self._max_response_retries
        while True:
            raw = await self._send_with_upstream_retry(body, schema_version)
            try:
                return _parse_response(raw, sent_vacancy_ids, sent_disqualifier_ids)
            except _InvalidAnalysisPayload as exc:
                if response_retries_left <= 0:
                    _LOGGER.warning(
                        "n8n analysis response invalid after retry",
                        extra={"reason": exc.reason},
                    )
                    raise N8nResponseError(exc.reason) from exc
                response_retries_left -= 1
                _LOGGER.warning(
                    "n8n analysis response invalid, retrying once",
                    extra={"reason": exc.reason},
                )

    async def _send_with_upstream_retry(self, body: bytes, schema_version: str) -> bytes:
        """Один логический запрос с ограниченным retry на 5xx (см. докстринг модуля)."""
        attempt = 0
        while True:
            attempt += 1
            try:
                return await self._send_once(body, schema_version)
            except N8nUpstreamError:
                if attempt > self._max_upstream_retries:
                    raise
                exp_delay = min(
                    self._upstream_max_delay_seconds,
                    self._upstream_base_delay_seconds * (2 ** (attempt - 1)),
                )
                delay = exp_delay * self._jitter()  # полный джиттер: [0, exp_delay)
                _LOGGER.warning(
                    "n8n analysis webhook reported upstream error, retrying with backoff",
                    extra={"attempt": attempt, "delay_seconds": round(delay, 3)},
                )
                await self._sleep(delay)

    async def _send_once(self, body: bytes, schema_version: str) -> bytes:
        """Одна попытка: свежие timestamp/nonce/подпись, одна HTTP-отправка."""
        timestamp = int(self._now().timestamp())
        nonce = self._nonce()
        signature = sign_request(
            secret=self._hmac_secret, timestamp=timestamp, nonce=nonce, body=body
        )
        headers = {
            "Content-Type": "application/json",
            TIMESTAMP_HEADER: str(timestamp),
            NONCE_HEADER: nonce,
            SIGNATURE_HEADER: signature,
            SCHEMA_VERSION_HEADER: schema_version,
        }
        response = await self._transport.post(
            self._analysis_url,
            content=body,
            headers=headers,
            timeout_seconds=self._timeout_seconds,
        )
        if 200 <= response.status_code < 300:
            return response.body
        if response.status_code >= 500:
            raise N8nUpstreamError(response.status_code)
        raise N8nClientError(response.status_code)


def _parse_response(
    raw: bytes,
    sent_vacancy_ids: frozenset[str],
    sent_disqualifier_ids: dict[str, frozenset[str]],
) -> AnalysisResult:
    """Сырой ответ → `AnalysisResult`, либо `_InvalidAnalysisPayload` (санитизировано).

    `PROJECT_RULES §4`: сырой ответ модели не пересекает границу
    `integrations/` без Pydantic-валидации — эта функция и есть та граница.

    После структурной Pydantic-валидации — ОТДЕЛЬНЫЕ, семантические проверки:

    1. (hardening-задача, пункт 5) каждый `vacancy_assessments[].vacancy_id`
       обязан принадлежать набору вакансий, реально отправленному в ЭТОМ
       запросе (`sent_vacancy_ids`, из `request.vacancies` — Pydantic-схема
       этого не проверяет, ей неоткуда знать, что было отправлено именно
       сейчас). Код вакансии не угадывается диапазоном (`IdStr`), но модель
       (или испорченный/инъецированный ответ) теоретически может сослаться на
       вакансию, которой не было в промпте (`SECURITY.md §3.2`);
    2. (Phase 6.1, требование 5) каждый
       `vacancy_assessments[].triggered_disqualifiers[].disqualifier_id`
       обязан принадлежать набору `disqualifiers`, отправленному ИМЕННО для
       этой вакансии (`sent_disqualifier_ids[vacancy_id]`, из
       `VacancyPromptView.disqualifiers` — те же `dq_1`/`dq_2`/…, которые
       модель видела в промпте). Не переиспользует множество `vacancy_id`:
       disqualifier одной вакансии не обязан существовать у другой, ссылка на
       чужой/несуществующий `disqualifier_id` — тот же класс проблемы, что и
       неизвестный `vacancy_id`.

    Оба случая — тот же исход и то же право на ОДИН response-retry, что и
    невалидный JSON/схема, а не отдельный, не участвующий в retry путь.
    """
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        raise _InvalidAnalysisPayload("response body is not valid JSON") from exc
    # `usage` (ADR-0015) — сиблинг DeepSeek-метаданных, добавленный n8n-узлом
    # `Extract...` поверх собственно JSON-ответа модели, а не часть его. Снят
    # ДО `AnalysisResponse.model_validate`: у `_StrictModel` `extra="forbid"`,
    # необработанное поле здесь провалило бы КАЖДЫЙ анализ, а не только те, у
    # которых есть usage. Отсутствие ключа (n8n ещё не обновлён) не проблема:
    # `.pop(..., None)` молча даёт `None`, `_parse_usage(None)` тоже `None`.
    usage_raw = data.pop("usage", None) if isinstance(data, dict) else None
    try:
        response = AnalysisResponse.model_validate(data)
    except ValidationError as exc:
        raise _InvalidAnalysisPayload(
            sanitized_validation_message(exc, prefix="AnalysisResponse")
        ) from exc
    for assessment in response.vacancy_assessments:
        if assessment.vacancy_id not in sent_vacancy_ids:
            raise _InvalidAnalysisPayload(
                "AnalysisResponse.vacancy_assessments references a vacancy_id "
                "outside the sent set"
            )
        allowed_disqualifier_ids = sent_disqualifier_ids[assessment.vacancy_id]
        for triggered in assessment.triggered_disqualifiers:
            if triggered.disqualifier_id not in allowed_disqualifier_ids:
                raise _InvalidAnalysisPayload(
                    "AnalysisResponse.vacancy_assessments references a "
                    "disqualifier_id outside the sent set for its vacancy"
                )
    return AnalysisResult(response=response, usage=_parse_usage(usage_raw))
