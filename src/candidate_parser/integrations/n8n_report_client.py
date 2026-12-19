"""HTTP-граница к n8n workflow `send_candidate_report` (Phase 7.4, ADR-0003/0008/0011).

`N8nReportSender` реализует `services.report_delivery.TelegramReportSender`
Protocol (`send(report_text: str) -> int`) — `ReportDeliveryService` не знает
и не обязан знать, что за этим Protocol стоит HMAC-подписанный HTTP-вызов к
n8n, а не прямой вызов Telegram Bot API. Это решение Phase 7.4 (см. отчёт
задачи и `docs/phases/phase-7.md`): прямой `TelegramBotApiSender`,
принимающий `bot_token` в конструкторе parser'а, был явно рассмотрен и
отклонён — он нарушил бы project invariants («токен бота — только в n8n; parser их
не знает»), ADR-0003 и ADR-0011 (все три источника говорят об этом
дословно). Здесь `bot_token`/`chat_id` вообще не появляются: `report_url`
(внутренний URL n8n) и `hmac_secret` — единственные значения, которые этот
класс принимает через конструктор/runtime config, никогда не читая их из
репозитория (requirement 2 задачи, адаптировано под HMAC secret вместо
bot_token).

Единственная ответственность `N8nReportSender.send`: собрать
`SendReportRequest` (уже отрендеренный HTML, `matching/formatter.py::
render_report`, Phase 7.1), подписать (ADR-0011/`SECURITY.md §4`, тот же
`sign_request`, что `N8nAnalysisClient`), отправить через `N8nTransport`
(тот же интерфейс, `integrations/transport.py` — не новый), провалидировать
ответ как `SendReportResponse` и вернуть `telegram_message_id` — либо
поднять одну из типизированных ошибок `integrations/errors.py`.

**Без автоматического retry вообще** (requirement 5 задачи, ключевое отличие
от `N8nAnalysisClient`): анализ безопасно повторить — он ничего не
отправляет получателю. Отправка отчёта необратима: connection timeout/5xx
ПОСЛЕ того, как `ReportDeliveryService` уже закоммитил `claim` (ADR-0008),
неоднозначны — n8n мог успеть отправить сообщение в Telegram и упасть до
ответа parser'у, поэтому HTTP-неудача НЕ означает «отчёт не ушёл». Повтор в
этой ситуации рискует дублирующим отчётом у рекрутёра — сценарий, которого
ADR-0008 не допускает ни при какой цене. Поэтому здесь нет ни
upstream-retry на 5xx, ни response-retry на невалидный JSON: ровно одна
попытка, любая ошибка поднимается немедленно. `ReportDeliveryService`
перехватывает её, пишет санитизированный `error_code` на уже заклейменную
`pending`-строку (`SentReportRepository.record_send_error`, requirement 7
задачи) и пробрасывает исключение дальше — статус остаётся `pending` для
ручного разбора оператором (`scripts/report_recovery.py`, Phase 7.3), не
становится `abandoned` автоматически.

Проверка самого ответа Telegram Bot API (`ok`/`result.message_id`,
requirement 8 задачи в исходной формулировке) выполняется n8n — тем кодом,
который реально вызывает `sendMessage` (вне этого репозитория, ADR-0003).
Этот клиент проверяет СВОЙ, следующий уровень границы: собственный конверт
n8n (`SendReportResponse`), не сырой ответ Telegram.
"""

from __future__ import annotations

import json
import logging
import secrets
from collections.abc import Callable
from datetime import UTC, datetime

from pydantic import ValidationError

from candidate_parser.domain.delivery import SendReportRequest, SendReportResponse
from candidate_parser.domain.errors import sanitized_validation_message
from candidate_parser.integrations.errors import (
    N8nReportClientError,
    N8nReportResponseError,
    N8nReportUpstreamError,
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

DEFAULT_TIMEOUT_SECONDS = 10.0


def _default_nonce() -> str:
    # 128 бит энтропии, hex — ASCII, безопасно для canonical payload без
    # дополнительного экранирования (тот же приём, что `n8n_client.py`).
    return secrets.token_hex(16)


class N8nReportSender:
    """`TelegramReportSender` поверх HMAC-подписанного вызова n8n workflow
    `send_candidate_report` (ADR-0003/0011) — ровно одна попытка, без retry.

    `transport` — единственная точка ввода-вывода (requirement 4 задачи):
    тесты подставляют fake, реальный код — `integrations.transport.
    HttpxN8nTransport` (тот же класс, что `N8nAnalysisClient` использует для
    первого webhook). `hmac_secret` — тот же секрет, что в n8n Code-node
    (`SECURITY.md §1`, `PARSER_N8N_HMAC_SECRET`); этот класс никогда его не
    логирует и не хранит нигде, кроме как для вычисления подписи
    (requirement 6). `report_url`/`hmac_secret` — runtime config вызывающего
    кода (bootstrap, вне scope этой фазы), не читаются из репозитория
    (requirement 2).
    """

    def __init__(
        self,
        *,
        transport: N8nTransport,
        report_url: str,
        hmac_secret: bytes,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        now: NowFunc = lambda: datetime.now(UTC),
        nonce: NonceFunc = _default_nonce,
    ) -> None:
        self._transport = transport
        self._report_url = report_url
        self._hmac_secret = hmac_secret
        self._timeout_seconds = timeout_seconds
        self._now = now
        self._nonce = nonce

    async def send(self, report_text: str) -> int:
        """Отправляет уже отрендеренный HTML, возвращает `telegram_message_id`.

        Поднимает `N8nConnectionError` (транспорт недоступен — `integrations.
        transport.N8nTransport` его гарантирует), `N8nReportClientError`
        (4xx), `N8nReportUpstreamError` (5xx) или `N8nReportResponseError`
        (тело не JSON или не проходит `SendReportResponse`) — ровно одна
        попытка, ни один из путей не повторяется здесь (requirement 5). Ни
        разу не логирует и не включает в исключение текст отчёта, HMAC
        secret или сырое тело ответа (requirement 6): секрет участвует
        только в вычислении подписи, никогда не сериализуется в текст.
        """
        request = SendReportRequest(report_html=report_text)
        body = request.model_dump_json().encode("utf-8")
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
            SCHEMA_VERSION_HEADER: request.schema_version,
        }
        response = await self._transport.post(
            self._report_url,
            content=body,
            headers=headers,
            timeout_seconds=self._timeout_seconds,
        )
        if 200 <= response.status_code < 300:
            return _parse_response(response.body).telegram_message_id
        if response.status_code >= 500:
            raise N8nReportUpstreamError(response.status_code)
        raise N8nReportClientError(response.status_code)


def _parse_response(raw: bytes) -> SendReportResponse:
    """Сырой ответ → `SendReportResponse`, либо `N8nReportResponseError` (санитизировано).

    `PROJECT_RULES §4`: сырой ответ не пересекает границу `integrations/` без
    Pydantic-валидации — эта функция и есть та граница. Никакого права на
    повтор здесь нет (в отличие от аналогичного разбора в `n8n_client.py`,
    requirement 5) — вызывается ровно один раз за один `send`.
    """
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        raise N8nReportResponseError("response body is not valid JSON") from exc
    try:
        return SendReportResponse.model_validate(data)
    except ValidationError as exc:
        raise N8nReportResponseError(
            sanitized_validation_message(exc, prefix="SendReportResponse")
        ) from exc
