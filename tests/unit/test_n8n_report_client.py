"""`N8nReportSender` против fake transport (Phase 7.4, requirement 4/9).

Ни одного реального сетевого вызова: `FakeTransport` реализует
`integrations.transport.N8nTransport` в памяти и отдаёт заранее заданный
ответ/исключение. Реальный `HttpxN8nTransport` здесь не участвует.

Ключевая проверка этого файла (requirement 5, отличие от `N8nAnalysisClient`,
`test_n8n_client.py`): НИ ОДИН путь отказа не повторяется — ровно один вызов
`transport.post` на каждый `send()`, даже на 5xx/429/невалидный JSON, где
`N8nAnalysisClient` бы повторил. Отправка отчёта необратима (ADR-0008):
retry после того, как `ReportDeliveryService` уже закоммитил `claim`, рискует
дублирующим отчётом у рекрутёра.
"""

from __future__ import annotations

import itertools
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

import pytest

from candidate_parser.domain.delivery import SendReportRequest
from candidate_parser.integrations.errors import (
    N8nConnectionError,
    N8nReportClientError,
    N8nReportResponseError,
    N8nReportUpstreamError,
)
from candidate_parser.integrations.n8n_report_client import N8nReportSender
from candidate_parser.integrations.signing import (
    NONCE_HEADER,
    SCHEMA_VERSION_HEADER,
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    sign_request,
)
from candidate_parser.integrations.transport import TransportResponse

SECRET = b"parser-n8n-shared-secret"
URL = "http://n8n.internal/webhook/send-candidate-report"
REPORT_HTML = "<b>John Smith</b> — Senior BDM, Portugal"


@dataclass
class RecordedCall:
    url: str
    content: bytes
    headers: dict[str, str]
    timeout_seconds: float


@dataclass
class FakeTransport:
    """Отдаёт заранее заданный ответ/исключение, считает вызовы."""

    outcome: TransportResponse | Exception
    calls: list[RecordedCall] = field(default_factory=list)

    async def post(
        self, url: str, *, content: bytes, headers: dict[str, str], timeout_seconds: float
    ) -> TransportResponse:
        self.calls.append(
            RecordedCall(
                url=url, content=content, headers=dict(headers), timeout_seconds=timeout_seconds
            )
        )
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def _valid_response_body(message_id: int = 4242) -> bytes:
    return json.dumps({"telegram_message_id": message_id}).encode("utf-8")


def _counting_nonce() -> Callable[[], str]:
    counter = itertools.count()
    return lambda: f"nonce-{next(counter)}"


def _counting_now(start: int = 1_753_000_000) -> Callable[[], datetime]:
    counter = itertools.count()
    return lambda: datetime.fromtimestamp(start + next(counter), tz=UTC)


def _sender(transport: FakeTransport) -> N8nReportSender:
    return N8nReportSender(
        transport=transport,
        report_url=URL,
        hmac_secret=SECRET,
        now=_counting_now(),
        nonce=_counting_nonce(),
    )


# --- happy path ----------------------------------------------------------------


async def test_send_returns_validated_message_id_on_success() -> None:
    transport = FakeTransport(TransportResponse(200, _valid_response_body(4242)))
    sender = _sender(transport)

    result = await sender.send(REPORT_HTML)

    assert result == 4242
    assert len(transport.calls) == 1


async def test_body_sent_is_exact_send_report_request_json() -> None:
    transport = FakeTransport(TransportResponse(200, _valid_response_body()))
    sender = _sender(transport)

    await sender.send(REPORT_HTML)

    expected = SendReportRequest(report_html=REPORT_HTML).model_dump_json().encode("utf-8")
    assert transport.calls[0].content == expected
    assert transport.calls[0].url == URL


async def test_body_carries_report_html_as_telegram_html_field() -> None:
    """`render_report` (Phase 7.1) уже отдаёт готовый Telegram HTML — этот sender
    не должен ничего переформатировать, только завернуть в конверт."""
    transport = FakeTransport(TransportResponse(200, _valid_response_body()))
    sender = _sender(transport)

    await sender.send(REPORT_HTML)

    sent = json.loads(transport.calls[0].content)
    assert sent["report_html"] == REPORT_HTML


async def test_headers_carry_correct_signature_and_schema_version() -> None:
    transport = FakeTransport(TransportResponse(200, _valid_response_body()))
    sender = _sender(transport)

    await sender.send(REPORT_HTML)

    call = transport.calls[0]
    timestamp = int(call.headers[TIMESTAMP_HEADER])
    nonce = call.headers[NONCE_HEADER]
    expected_signature = sign_request(
        secret=SECRET, timestamp=timestamp, nonce=nonce, body=call.content
    )
    assert call.headers[SIGNATURE_HEADER] == expected_signature
    assert call.headers[SCHEMA_VERSION_HEADER] == SendReportRequest(report_html="x").schema_version
    assert call.headers["Content-Type"] == "application/json"


# --- 5xx: НЕ повторяется (requirement 5, отличие от N8nAnalysisClient) ----------


async def test_5xx_raises_immediately_without_retry() -> None:
    transport = FakeTransport(TransportResponse(503, b""))
    sender = _sender(transport)

    with pytest.raises(N8nReportUpstreamError) as exc_info:
        await sender.send(REPORT_HTML)

    assert len(transport.calls) == 1  # НЕ 2/3, как было бы у N8nAnalysisClient
    assert exc_info.value.status_code == 503


# --- 4xx / 429: НЕ повторяется, классифицируется как client-ошибка --------------


async def test_4xx_raises_immediately_without_retry() -> None:
    transport = FakeTransport(TransportResponse(400, b"signature invalid"))
    sender = _sender(transport)

    with pytest.raises(N8nReportClientError) as exc_info:
        await sender.send(REPORT_HTML)

    assert len(transport.calls) == 1
    assert exc_info.value.status_code == 400
    assert "signature invalid" not in str(exc_info.value)


async def test_429_is_a_client_error_not_specially_retried() -> None:
    """429 частый код rate-limit у Telegram, но здесь никакого автоматического
    повтора нет вообще (requirement 5) — 429 просто НЕ 5xx, обычный client-отказ."""
    transport = FakeTransport(TransportResponse(429, b"too many requests"))
    sender = _sender(transport)

    with pytest.raises(N8nReportClientError) as exc_info:
        await sender.send(REPORT_HTML)

    assert len(transport.calls) == 1
    assert exc_info.value.status_code == 429


# --- невалидный JSON / схема: НЕ повторяется (requirement 5) --------------------


async def test_invalid_json_raises_immediately_without_retry() -> None:
    transport = FakeTransport(TransportResponse(200, b"not-json{{"))
    sender = _sender(transport)

    with pytest.raises(N8nReportResponseError):
        await sender.send(REPORT_HTML)

    assert len(transport.calls) == 1  # НЕ 2, как было бы у N8nAnalysisClient


async def test_invalid_schema_raises_immediately_without_retry() -> None:
    """Валидный JSON, но не проходит `SendReportResponse` (например, отсутствует
    обязательное поле)."""
    bad_schema = json.dumps({"unexpected_field": "x"}).encode("utf-8")
    transport = FakeTransport(TransportResponse(200, bad_schema))
    sender = _sender(transport)

    with pytest.raises(N8nReportResponseError):
        await sender.send(REPORT_HTML)

    assert len(transport.calls) == 1


async def test_zero_or_negative_message_id_is_rejected() -> None:
    """`telegram_message_id` строго положительный (`PositiveInt`, message_id
    в Telegram начинается с 1) — `0`/отрицательное значение отклоняется, а не
    молча принимается."""
    transport = FakeTransport(TransportResponse(200, _valid_response_body(0)))
    sender = _sender(transport)

    with pytest.raises(N8nReportResponseError):
        await sender.send(REPORT_HTML)


async def test_response_error_reason_is_sanitized_no_raw_body() -> None:
    """Requirement 6/8: типизированная ошибка не несёт сырое тело ответа."""
    transport = FakeTransport(TransportResponse(200, b"not-json-with-secret-token{{"))
    sender = _sender(transport)

    with pytest.raises(N8nReportResponseError) as exc_info:
        await sender.send(REPORT_HTML)

    assert "not-json-with-secret-token" not in str(exc_info.value)


# --- транспорт недоступен (timeout/connect): не повторяется ---------------------


async def test_connection_error_propagates_without_retry() -> None:
    transport = FakeTransport(N8nConnectionError("n8n webhook unreachable or timed out"))
    sender = _sender(transport)

    with pytest.raises(N8nConnectionError):
        await sender.send(REPORT_HTML)

    assert len(transport.calls) == 1


# --- логи: ни секрет, ни текст отчёта, ни PII (requirement 6) -------------------


async def test_no_secret_or_report_text_in_logs_on_success(
    caplog: pytest.LogCaptureFixture,
) -> None:
    transport = FakeTransport(TransportResponse(200, _valid_response_body()))
    sender = _sender(transport)

    with caplog.at_level(logging.DEBUG):
        await sender.send(REPORT_HTML)

    for record in caplog.records:
        text = record.getMessage()
        assert SECRET.decode() not in text
        assert REPORT_HTML not in text
        for value in vars(record).values():
            assert value != SECRET
            assert value != REPORT_HTML


async def test_no_secret_or_report_text_in_logs_on_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    transport = FakeTransport(TransportResponse(503, b"internal n8n error, secret leak?"))
    sender = _sender(transport)

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(N8nReportUpstreamError):
            await sender.send(REPORT_HTML)

    for record in caplog.records:
        text = record.getMessage()
        assert SECRET.decode() not in text
        assert REPORT_HTML not in text
        for value in vars(record).values():
            assert value != SECRET
            assert value != REPORT_HTML


async def test_no_bot_token_or_chat_id_concept_in_constructor() -> None:
    """Requirement 2 (адаптировано, см. отчёт задачи): sender не принимает
    `bot_token`/`target_chat_id` вовсе — только `report_url`/`hmac_secret`,
    те же значения, что и у `N8nAnalysisClient` (ADR-0003/0011: bot token
    остаётся в n8n credentials, parser его не знает)."""
    import inspect

    params = set(inspect.signature(N8nReportSender.__init__).parameters)
    assert "bot_token" not in params
    assert "target_chat_id" not in params
    assert "chat_id" not in params
    assert {"transport", "report_url", "hmac_secret"} <= params
