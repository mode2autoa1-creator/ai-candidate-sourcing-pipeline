"""`N8nAnalysisClient` против fake transport (Phase 5, requirement 4/9).

Ни одного реального сетевого вызова: `FakeTransport` реализует
`integrations.transport.N8nTransport` в памяти и отдаёт заранее заданную
последовательность ответов/исключений. Реальный `HttpxN8nTransport` здесь не
участвует.
"""

from __future__ import annotations

import itertools
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

import pytest

from candidate_parser.domain.analysis import (
    AnalysisRequest,
    AnalysisResponse,
    DisqualifierItem,
    PrefilterResult,
    RequestSource,
    VacancyPromptView,
)
from candidate_parser.domain.enums import PrefilterDecision
from candidate_parser.domain.models import AuthorMetadata, SourceMessage
from candidate_parser.integrations.errors import (
    N8nClientError,
    N8nConnectionError,
    N8nResponseError,
    N8nUpstreamError,
)
from candidate_parser.integrations.n8n_client import AnalysisUsage, N8nAnalysisClient
from candidate_parser.integrations.signing import (
    NONCE_HEADER,
    SCHEMA_VERSION_HEADER,
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    sign_request,
)
from candidate_parser.integrations.transport import TransportResponse

SECRET = b"parser-n8n-shared-secret"
URL = "http://n8n.internal/webhook/candidate-message-analysis"

VALID_RESPONSE_BODY = json.dumps(
    {
        "message_class": "candidate",
        "candidate_confidence": 0.9,
        "language": "en",
        "candidate": None,
        "evidence": [],
        "vacancy_assessments": [],
    }
).encode("utf-8")


def _request(vacancies: list[VacancyPromptView] | None = None) -> AnalysisRequest:
    return AnalysisRequest(
        request_id="11111111-1111-1111-1111-111111111111",
        source=RequestSource(id="portugal_jobs", name="Portugal Jobs"),
        message=SourceMessage(
            source_id="portugal_jobs",
            chat_id=-1001234567890,
            message_id=42,
            text="Ищу работу python developer",
            published_at=datetime(2026, 7, 19, tzinfo=UTC),
            author=AuthorMetadata(telegram_user_id=1, username="john", display_name="John"),
        ),
        prefilter=PrefilterResult(decision=PrefilterDecision.STRONG_ANALYZE, signals=["x"]),
        vacancies=vacancies or [],
    )


def _response_with_vacancy_id(
    vacancy_id: str, *, triggered_disqualifiers: list[dict[str, str]] | None = None
) -> bytes:
    return json.dumps(
        {
            "message_class": "candidate",
            "candidate_confidence": 0.9,
            "language": "en",
            "candidate": None,
            "evidence": [],
            "vacancy_assessments": [
                {
                    "vacancy_id": vacancy_id,
                    "role_verdict": "exact",
                    "axes": {
                        "role": "match",
                        "must_have": "match",
                        "experience": "match",
                        "industry": "unknown",
                        "location": "unknown",
                        "language": "unknown",
                    },
                    "matched": [],
                    "conflicts": [],
                    "unknown": [],
                    "triggered_disqualifiers": triggered_disqualifiers or [],
                }
            ],
        }
    ).encode("utf-8")


@dataclass
class RecordedCall:
    url: str
    content: bytes
    headers: dict[str, str]
    timeout_seconds: float


@dataclass
class FakeTransport:
    """Отдаёт заранее заданную последовательность ответов/исключений по одному за вызов."""

    outcomes: list[TransportResponse | Exception]
    calls: list[RecordedCall] = field(default_factory=list)

    async def post(
        self, url: str, *, content: bytes, headers: dict[str, str], timeout_seconds: float
    ) -> TransportResponse:
        self.calls.append(
            RecordedCall(
                url=url, content=content, headers=dict(headers), timeout_seconds=timeout_seconds
            )
        )
        if not self.outcomes:
            raise AssertionError("FakeTransport exhausted: unexpected extra call")
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _counting_nonce() -> Callable[[], str]:
    counter = itertools.count()
    return lambda: f"nonce-{next(counter)}"


def _counting_now(start: int = 1_753_000_000) -> Callable[[], datetime]:
    counter = itertools.count()
    return lambda: datetime.fromtimestamp(start + next(counter), tz=UTC)


def _client(
    transport: FakeTransport,
    *,
    sleep_calls: list[float] | None = None,
) -> N8nAnalysisClient:
    """Клиент с детерминированными nonce/timestamp/jitter и без реального ожидания.

    `sleep_calls`, если передан, собирает длительности `sleep()` — тесты на
    backoff проверяют их вместо реального времени.
    """

    async def _sleep(seconds: float) -> None:
        if sleep_calls is not None:
            sleep_calls.append(seconds)

    return N8nAnalysisClient(
        transport=transport,
        analysis_url=URL,
        hmac_secret=SECRET,
        now=_counting_now(),
        nonce=_counting_nonce(),
        sleep=_sleep,
        jitter=lambda: 1.0,  # без случайности — предсказуемые задержки в тестах
    )


# --- happy path ----------------------------------------------------------------


async def test_analyze_returns_validated_response_on_success() -> None:
    transport = FakeTransport([TransportResponse(200, VALID_RESPONSE_BODY)])
    client = _client(transport)

    result = await client.analyze(_request())

    assert isinstance(result.response, AnalysisResponse)
    assert result.response.message_class.value == "candidate"
    assert result.usage is None
    assert len(transport.calls) == 1


async def test_body_sent_is_exact_request_json_with_no_extra_wrapping() -> None:
    transport = FakeTransport([TransportResponse(200, VALID_RESPONSE_BODY)])
    request = _request()
    client = _client(transport)

    await client.analyze(request)

    assert transport.calls[0].content == request.model_dump_json().encode("utf-8")
    assert transport.calls[0].url == URL


async def test_headers_carry_correct_signature_and_schema_version() -> None:
    transport = FakeTransport([TransportResponse(200, VALID_RESPONSE_BODY)])
    request = _request()
    client = _client(transport)

    await client.analyze(request)

    call = transport.calls[0]
    timestamp = int(call.headers[TIMESTAMP_HEADER])
    nonce = call.headers[NONCE_HEADER]
    expected_signature = sign_request(
        secret=SECRET, timestamp=timestamp, nonce=nonce, body=call.content
    )
    assert call.headers[SIGNATURE_HEADER] == expected_signature
    assert call.headers[SCHEMA_VERSION_HEADER] == request.schema_version
    assert call.headers["Content-Type"] == "application/json"


# --- usage (ADR-0015, COST_MODEL §3.2): best-effort, never fails analysis ----


def _response_body_with_usage(usage: object) -> bytes:
    body = json.loads(VALID_RESPONSE_BODY)
    body["usage"] = usage
    return json.dumps(body).encode("utf-8")


async def test_usage_is_parsed_from_response_sibling_field() -> None:
    transport = FakeTransport(
        [
            TransportResponse(
                200,
                _response_body_with_usage(
                    {
                        "prompt_cache_hit_tokens": 1800,
                        "prompt_cache_miss_tokens": 0,
                        "completion_tokens": 350,
                        "total_tokens": 2150,
                    }
                ),
            )
        ]
    )
    client = _client(transport)

    result = await client.analyze(_request())

    assert result.usage == AnalysisUsage(
        prompt_cache_hit_tokens=1800,
        prompt_cache_miss_tokens=0,
        completion_tokens=350,
        total_tokens=2150,
    )
    # usage не часть AnalysisResponse — extra="forbid" не задет (иначе анализ
    # провалился бы целиком, см. integrations/n8n_client.py::_parse_response).
    assert isinstance(result.response, AnalysisResponse)


async def test_usage_absent_is_none_not_an_error() -> None:
    """n8n, ещё не обновлённый на пересылку `usage` (или сам DeepSeek её не
    прислал), не должен ронять анализ — это чисто observability."""
    transport = FakeTransport([TransportResponse(200, VALID_RESPONSE_BODY)])
    client = _client(transport)

    result = await client.analyze(_request())

    assert result.usage is None
    assert isinstance(result.response, AnalysisResponse)


async def test_usage_malformed_degrades_to_none_not_an_error() -> None:
    """Требование: некорректная форма `usage` (не объект, поля не int)
    никогда не превращается в `_InvalidAnalysisPayload`/response-retry —
    только сам `AnalysisResponse` имеет право на это."""
    transport = FakeTransport(
        [TransportResponse(200, _response_body_with_usage("not-an-object"))]
    )
    client = _client(transport)

    result = await client.analyze(_request())

    assert result.usage is None
    assert len(transport.calls) == 1  # НЕ вызвало response-retry


async def test_usage_partial_fields_default_missing_to_none() -> None:
    transport = FakeTransport(
        [TransportResponse(200, _response_body_with_usage({"prompt_cache_hit_tokens": 42}))]
    )
    client = _client(transport)

    result = await client.analyze(_request())

    assert result.usage == AnalysisUsage(
        prompt_cache_hit_tokens=42,
        prompt_cache_miss_tokens=None,
        completion_tokens=None,
        total_tokens=None,
    )


# --- invalid JSON / invalid AnalysisResponse: ровно один повтор (requirement 6) --


async def test_invalid_json_triggers_one_retry_then_succeeds() -> None:
    transport = FakeTransport(
        [
            TransportResponse(200, b"not-json{{"),
            TransportResponse(200, VALID_RESPONSE_BODY),
        ]
    )
    client = _client(transport)

    result = await client.analyze(_request())

    assert isinstance(result.response, AnalysisResponse)
    assert len(transport.calls) == 2


async def test_invalid_json_exhausts_retry_then_raises_typed_error() -> None:
    transport = FakeTransport(
        [TransportResponse(200, b"not-json{{"), TransportResponse(200, b"still-not-json{{")]
    )
    client = _client(transport)

    with pytest.raises(N8nResponseError):
        await client.analyze(_request())

    assert len(transport.calls) == 2  # изначальная попытка + ровно один повтор


async def test_invalid_analysis_response_schema_also_retried_once() -> None:
    """Не только «не JSON» — валидный JSON, но не проходящий `AnalysisResponse`
    (например, неизвестное значение enum), тоже должен получить один повтор."""
    bad_schema = json.dumps({"message_class": "not-a-real-class"}).encode()
    transport = FakeTransport(
        [TransportResponse(200, bad_schema), TransportResponse(200, VALID_RESPONSE_BODY)]
    )
    client = _client(transport)

    result = await client.analyze(_request())

    assert isinstance(result.response, AnalysisResponse)
    assert len(transport.calls) == 2


async def test_response_error_reason_is_sanitized_no_raw_body() -> None:
    """Requirement 7: типизированная ошибка не несёт сырое тело ответа."""
    transport = FakeTransport(
        [TransportResponse(200, b"not-json{{"), TransportResponse(200, b"still-not-json{{")]
    )
    client = _client(transport)

    with pytest.raises(N8nResponseError) as exc_info:
        await client.analyze(_request())

    message = str(exc_info.value)
    assert "not-json" not in message
    assert "still-not-json" not in message


async def test_response_retry_uses_fresh_nonce_and_timestamp() -> None:
    """Requirement 5: повтор — это новый подписанный запрос, не replay
    (n8n отклонил бы повторный nonce, ADR-0011/webhook_nonces)."""
    transport = FakeTransport(
        [
            TransportResponse(200, b"not-json{{"),
            TransportResponse(200, VALID_RESPONSE_BODY),
        ]
    )
    client = _client(transport)

    await client.analyze(_request())

    first, second = transport.calls
    assert first.headers[NONCE_HEADER] != second.headers[NONCE_HEADER]
    assert first.headers[TIMESTAMP_HEADER] != second.headers[TIMESTAMP_HEADER]
    assert first.headers[SIGNATURE_HEADER] != second.headers[SIGNATURE_HEADER]


# --- vacancy_id вне отправленного набора: тот же response-retry (hardening, пункт 5) --


async def test_unknown_vacancy_id_triggers_one_retry_then_succeeds() -> None:
    """`vacancy_id` вне отправленного набора получает то же право на ровно
    один response-retry, что и невалидный JSON/схема."""
    request = _request(vacancies=[VacancyPromptView(id="v1", title="V1")])
    transport = FakeTransport(
        [
            TransportResponse(200, _response_with_vacancy_id("never_sent")),
            TransportResponse(200, _response_with_vacancy_id("v1")),
        ]
    )
    client = _client(transport)

    result = await client.analyze(request)

    assert isinstance(result.response, AnalysisResponse)
    assert result.response.vacancy_assessments[0].vacancy_id == "v1"
    assert len(transport.calls) == 2  # изначальная попытка + ровно один повтор


async def test_unknown_vacancy_id_exhausts_retry_then_raises_typed_error() -> None:
    request = _request(vacancies=[VacancyPromptView(id="v1", title="V1")])
    transport = FakeTransport(
        [
            TransportResponse(200, _response_with_vacancy_id("never_sent")),
            TransportResponse(200, _response_with_vacancy_id("still_never_sent")),
        ]
    )
    client = _client(transport)

    with pytest.raises(N8nResponseError) as exc_info:
        await client.analyze(request)

    assert len(transport.calls) == 2  # изначальная попытка + ровно один повтор, без перемножения
    message = str(exc_info.value)
    assert "never_sent" not in message  # requirement 7: id модели не эхом в ошибку
    assert "still_never_sent" not in message


# --- disqualifier_id вне отправленного набора: тот же response-retry (Phase 6.1, п. 5) --


def _vacancy_with_disqualifier(vacancy_id: str, disqualifier_id: str = "dq_1") -> VacancyPromptView:
    return VacancyPromptView(
        id=vacancy_id,
        title="V1",
        disqualifiers=[DisqualifierItem(id=disqualifier_id, text="No sales experience")],
    )


async def test_unknown_disqualifier_id_triggers_one_retry_then_succeeds() -> None:
    """`disqualifier_id` вне отправленного для этой вакансии набора получает то
    же право на ровно один response-retry, что и неизвестный `vacancy_id`."""
    request = _request(vacancies=[_vacancy_with_disqualifier("v1", "dq_1")])
    transport = FakeTransport(
        [
            TransportResponse(
                200,
                _response_with_vacancy_id(
                    "v1", triggered_disqualifiers=[{"disqualifier_id": "dq_9", "evidence": "x"}]
                ),
            ),
            TransportResponse(
                200,
                _response_with_vacancy_id(
                    "v1", triggered_disqualifiers=[{"disqualifier_id": "dq_1", "evidence": "x"}]
                ),
            ),
        ]
    )
    client = _client(transport)

    result = await client.analyze(request)

    assert isinstance(result.response, AnalysisResponse)
    assert (
        result.response.vacancy_assessments[0].triggered_disqualifiers[0].disqualifier_id
        == "dq_1"
    )
    assert len(transport.calls) == 2  # изначальная попытка + ровно один повтор


async def test_unknown_disqualifier_id_exhausts_retry_then_raises_typed_error() -> None:
    request = _request(vacancies=[_vacancy_with_disqualifier("v1", "dq_1")])
    bad_body = _response_with_vacancy_id(
        "v1", triggered_disqualifiers=[{"disqualifier_id": "never_sent_dq", "evidence": "secret"}]
    )
    transport = FakeTransport([TransportResponse(200, bad_body), TransportResponse(200, bad_body)])
    client = _client(transport)

    with pytest.raises(N8nResponseError) as exc_info:
        await client.analyze(request)

    assert len(transport.calls) == 2  # изначальная попытка + ровно один повтор, без перемножения
    message = str(exc_info.value)
    assert "never_sent_dq" not in message  # requirement 7: id не эхом в ошибку
    assert "secret" not in message  # evidence не эхом в ошибку


async def test_disqualifier_id_from_another_vacancy_is_rejected() -> None:
    """`disqualifier_id` реально существует и был отправлен — но у ДРУГОЙ
    вакансии; не переиспользуется общий пул допустимых id по всем вакансиям
    сразу, каждый `disqualifier_id` проверяется в контексте своего
    `vacancy_id` (Phase 6.1, требование 5)."""
    request = _request(
        vacancies=[
            _vacancy_with_disqualifier("v1", "dq_only_v1"),
            _vacancy_with_disqualifier("v2", "dq_only_v2"),
        ]
    )
    bad_body = json.dumps(
        {
            "message_class": "candidate",
            "candidate_confidence": 0.9,
            "language": "en",
            "candidate": None,
            "evidence": [],
            "vacancy_assessments": [
                {
                    "vacancy_id": "v1",
                    "role_verdict": "exact",
                    "axes": {
                        "role": "match",
                        "must_have": "match",
                        "experience": "match",
                        "industry": "unknown",
                        "location": "unknown",
                        "language": "unknown",
                    },
                    "matched": [],
                    "conflicts": [],
                    "unknown": [],
                    # dq_only_v2 реально был отправлен, но для v2 — не для v1.
                    "triggered_disqualifiers": [
                        {"disqualifier_id": "dq_only_v2", "evidence": "x"}
                    ],
                }
            ],
        }
    ).encode("utf-8")
    transport = FakeTransport([TransportResponse(200, bad_body), TransportResponse(200, bad_body)])
    client = _client(transport)

    with pytest.raises(N8nResponseError):
        await client.analyze(request)

    assert len(transport.calls) == 2



# --- 5xx: ограниченный upstream retry с backoff (requirement 6) ----------------


async def test_5xx_retried_with_exponential_backoff_then_succeeds() -> None:
    transport = FakeTransport(
        [
            TransportResponse(503, b""),
            TransportResponse(502, b""),
            TransportResponse(200, VALID_RESPONSE_BODY),
        ]
    )
    sleep_calls: list[float] = []
    client = _client(transport, sleep_calls=sleep_calls)

    result = await client.analyze(_request())

    assert isinstance(result.response, AnalysisResponse)
    assert len(transport.calls) == 3
    # base=0.5, max=5.0, jitter=1.0: 0.5*2**0, 0.5*2**1
    assert sleep_calls == [0.5, 1.0]


async def test_5xx_exhausts_upstream_retries_then_raises() -> None:
    transport = FakeTransport(
        [TransportResponse(500, b""), TransportResponse(500, b""), TransportResponse(500, b"")]
    )
    client = _client(transport, sleep_calls=[])

    with pytest.raises(N8nUpstreamError) as exc_info:
        await client.analyze(_request())

    assert len(transport.calls) == 3  # 1 изначальная + max_upstream_retries(2)
    assert exc_info.value.status_code == 500


async def test_upstream_retry_uses_fresh_nonce_each_attempt() -> None:
    transport = FakeTransport(
        [TransportResponse(503, b""), TransportResponse(200, VALID_RESPONSE_BODY)]
    )
    client = _client(transport, sleep_calls=[])

    await client.analyze(_request())

    first, second = transport.calls
    assert first.headers[NONCE_HEADER] != second.headers[NONCE_HEADER]


# --- 4xx: не временная ошибка, не повторяется ----------------------------------


async def test_4xx_raises_immediately_without_retry() -> None:
    transport = FakeTransport([TransportResponse(400, b"signature invalid")])
    client = _client(transport, sleep_calls=[])

    with pytest.raises(N8nClientError) as exc_info:
        await client.analyze(_request())

    assert len(transport.calls) == 1
    assert exc_info.value.status_code == 400
    assert "signature invalid" not in str(exc_info.value)


# --- транспорт недоступен: не повторяется здесь (requirement 6) ----------------


async def test_connection_error_propagates_without_retry() -> None:
    transport = FakeTransport([N8nConnectionError("unreachable")])
    client = _client(transport, sleep_calls=[])

    with pytest.raises(N8nConnectionError):
        await client.analyze(_request())

    assert len(transport.calls) == 1


# --- логи: ни тело, ни секрет, ни PII (requirement 7) --------------------------


async def test_no_secret_or_body_content_in_logs(caplog: pytest.LogCaptureFixture) -> None:
    transport = FakeTransport(
        [
            TransportResponse(503, b""),
            TransportResponse(200, b"not-json{{"),
            TransportResponse(200, VALID_RESPONSE_BODY),
        ]
    )
    client = _client(transport, sleep_calls=[])
    request = _request()

    with caplog.at_level(logging.DEBUG):
        await client.analyze(request)

    for record in caplog.records:
        text = record.getMessage()
        assert SECRET.decode() not in text
        assert "not-json" not in text
        assert "Ищу работу python developer" not in text
        for value in vars(record).values():
            assert value != SECRET
            assert value != "Ищу работу python developer"


async def test_no_vacancy_id_or_secret_in_logs_on_unknown_vacancy_id(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Requirement 7 применительно к пункту 5: лог о невалидном vacancy_id не
    несёт сам присланный (потенциально инъецированный) id."""
    request = _request(vacancies=[VacancyPromptView(id="v1", title="V1")])
    transport = FakeTransport(
        [
            TransportResponse(200, _response_with_vacancy_id("never_sent_secret_id")),
            TransportResponse(200, _response_with_vacancy_id("still_never_sent_secret_id")),
        ]
    )
    client = _client(transport, sleep_calls=[])

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(N8nResponseError):
            await client.analyze(request)

    for record in caplog.records:
        text = record.getMessage()
        assert SECRET.decode() not in text
        assert "never_sent_secret_id" not in text
        assert "still_never_sent_secret_id" not in text
        for value in vars(record).values():
            assert value != SECRET


async def test_no_disqualifier_id_or_evidence_in_logs_on_unknown_disqualifier_id(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Requirement 7/8 применительно к Phase 6.1 пункту 5: лог о невалидном
    `disqualifier_id` не несёт ни сам id, ни evidence-цитату кандидата."""
    request = _request(vacancies=[_vacancy_with_disqualifier("v1", "dq_1")])
    bad_body = _response_with_vacancy_id(
        "v1",
        triggered_disqualifiers=[
            {"disqualifier_id": "never_sent_dq_secret", "evidence": "секретная цитата кандидата"}
        ],
    )
    transport = FakeTransport([TransportResponse(200, bad_body), TransportResponse(200, bad_body)])
    client = _client(transport, sleep_calls=[])

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(N8nResponseError):
            await client.analyze(request)

    for record in caplog.records:
        text = record.getMessage()
        assert SECRET.decode() not in text
        assert "never_sent_dq_secret" not in text
        assert "секретная цитата кандидата" not in text
        for value in vars(record).values():
            assert value != SECRET
