"""`make_analysis_downstream` — классификация исхода `N8nAnalysisClient.analyze`
в `AnalysisOutcome` (Phase 5, второй шаг).

Против fake transport (requirement 8): `N8nAnalysisClient` строится по-настоящему
(та же граница, что уже проверена в `test_n8n_client.py`), но HTTP заменён на
`FakeTransport` в памяти — ни одного реального сетевого вызова.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime

import pytest

from candidate_parser.domain.analysis import PrefilterResult
from candidate_parser.domain.enums import LanguageCode, PrefilterDecision
from candidate_parser.domain.models import (
    AuthorMetadata,
    SourceConfig,
    SourceMessage,
    VacancyConfig,
)
from candidate_parser.integrations.errors import N8nConnectionError
from candidate_parser.integrations.n8n_client import N8nAnalysisClient
from candidate_parser.integrations.transport import TransportResponse
from candidate_parser.services.analysis_downstream import make_analysis_downstream

SECRET = b"test-secret"
URL = "http://n8n.internal/webhook/candidate-message-analysis"

VALID_RESPONSE = {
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
            "triggered_disqualifiers": [],
        }
    ],
}


@dataclass
class RecordedCall:
    content: bytes


@dataclass
class FakeTransport:
    outcomes: list[TransportResponse | Exception]
    calls: list[RecordedCall] = field(default_factory=list)

    async def post(
        self, url: str, *, content: bytes, headers: dict[str, str], timeout_seconds: float
    ) -> TransportResponse:
        self.calls.append(RecordedCall(content=content))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


async def _no_sleep(_seconds: float) -> None:
    pass


def _client(transport: FakeTransport) -> N8nAnalysisClient:
    return N8nAnalysisClient(
        transport=transport,  # type: ignore[arg-type]
        analysis_url=URL,
        hmac_secret=SECRET,
        sleep=_no_sleep,
        jitter=lambda: 1.0,
    )


def _sources() -> list[SourceConfig]:
    return [
        SourceConfig(
            id="portugal_jobs",
            name="Portugal Jobs",
            telegram_chat_id=-1001234567890,
            enabled=True,
            languages=[LanguageCode.EN],
        )
    ]


def _vacancies() -> list[VacancyConfig]:
    return [
        VacancyConfig(id="v1", title="Vacancy One", active=True),
        VacancyConfig(id="v2", title="Vacancy Two", active=False),  # неактивна, не отправляется
    ]


def _message() -> SourceMessage:
    return SourceMessage(
        source_id="portugal_jobs",
        chat_id=-1001234567890,
        message_id=42,
        text="Open to work, Python developer",
        published_at=datetime(2026, 7, 19, tzinfo=UTC),
        author=AuthorMetadata(telegram_user_id=1, username="john"),
    )


def _prefilter() -> PrefilterResult:
    return PrefilterResult(decision=PrefilterDecision.STRONG_ANALYZE, signals=["open_to_work"])


# --- success ---------------------------------------------------------------


async def test_successful_analysis_returns_completed_outcome_with_saved_result() -> None:
    transport = FakeTransport([TransportResponse(200, json.dumps(VALID_RESPONSE).encode())])
    handler = make_analysis_downstream(
        _client(transport), sources=_sources(), vacancies=_vacancies()
    )

    outcome = await handler(_message(), _prefilter())

    assert outcome.status == "analysis_completed"
    assert outcome.error_code is None
    assert outcome.analysis_result_json is not None
    saved = json.loads(outcome.analysis_result_json)
    assert saved["vacancy_assessments"][0]["vacancy_id"] == "v1"
    # DeepSeek response carried no `usage` sibling — ADR-0015 requires this
    # to degrade to None, never fail the analysis (see test_n8n_client.py).
    assert outcome.usage_json is None


async def test_successful_analysis_with_usage_populates_usage_json() -> None:
    """ADR-0015, `docs/COST_MODEL.md §3.2`: when n8n forwards DeepSeek's
    `usage` sibling, the worker gets it as JSON ready to log to
    `system_events` (see `services/analysis_worker.py::USAGE_RECORDED_EVENT`)."""
    response_with_usage = dict(
        VALID_RESPONSE,
        usage={
            "prompt_cache_hit_tokens": 1800,
            "prompt_cache_miss_tokens": 0,
            "completion_tokens": 350,
            "total_tokens": 2150,
        },
    )
    transport = FakeTransport([TransportResponse(200, json.dumps(response_with_usage).encode())])
    handler = make_analysis_downstream(
        _client(transport), sources=_sources(), vacancies=_vacancies()
    )

    outcome = await handler(_message(), _prefilter())

    assert outcome.status == "analysis_completed"
    assert outcome.usage_json is not None
    assert json.loads(outcome.usage_json) == {
        "prompt_cache_hit_tokens": 1800,
        "prompt_cache_miss_tokens": 0,
        "completion_tokens": 350,
        "total_tokens": 2150,
    }


async def test_only_active_vacancies_are_sent_and_sorted_by_id() -> None:
    # vacancy_assessments пуст: этот тест проверяет, что уходит в ЗАПРОСЕ, не
    # содержимое ответа — "v1" из VALID_RESPONSE не входил бы в набор
    # charlie/alpha/bravo и упал бы на семантической проверке vacancy_id.
    response = dict(VALID_RESPONSE, vacancy_assessments=[])
    transport = FakeTransport([TransportResponse(200, json.dumps(response).encode())])
    handler = make_analysis_downstream(
        _client(transport),
        sources=_sources(),
        vacancies=[
            VacancyConfig(id="charlie", title="C", active=True),
            VacancyConfig(id="alpha", title="A", active=True),
            VacancyConfig(id="bravo", title="B", active=False),
        ],
    )

    await handler(_message(), _prefilter())

    sent = json.loads(transport.calls[0].content)
    assert [v["id"] for v in sent["vacancies"]] == ["alpha", "charlie"]  # bravo не активна


async def test_source_name_looked_up_from_sources_list() -> None:
    transport = FakeTransport([TransportResponse(200, json.dumps(VALID_RESPONSE).encode())])
    handler = make_analysis_downstream(
        _client(transport), sources=_sources(), vacancies=_vacancies()
    )

    await handler(_message(), _prefilter())

    sent = json.loads(transport.calls[0].content)
    assert sent["source"]["name"] == "Portugal Jobs"


async def test_unknown_source_falls_back_to_id_not_crash() -> None:
    transport = FakeTransport([TransportResponse(200, json.dumps(VALID_RESPONSE).encode())])
    handler = make_analysis_downstream(_client(transport), sources=[], vacancies=_vacancies())

    outcome = await handler(_message(), _prefilter())

    assert outcome.status == "analysis_completed"
    sent = json.loads(transport.calls[0].content)
    assert sent["source"]["name"] == "portugal_jobs"  # id как безопасный fallback


async def test_prefilter_result_is_carried_through_unmodified() -> None:
    transport = FakeTransport([TransportResponse(200, json.dumps(VALID_RESPONSE).encode())])
    handler = make_analysis_downstream(
        _client(transport), sources=_sources(), vacancies=_vacancies()
    )

    await handler(_message(), _prefilter())

    sent = json.loads(transport.calls[0].content)
    assert sent["prefilter"]["decision"] == "strong_analyze"
    assert sent["prefilter"]["signals"] == ["open_to_work"]


async def test_custom_request_id_factory_is_used() -> None:
    transport = FakeTransport([TransportResponse(200, json.dumps(VALID_RESPONSE).encode())])
    handler = make_analysis_downstream(
        _client(transport),
        sources=_sources(),
        vacancies=_vacancies(),
        request_id_factory=lambda: "fixed-request-id",
    )

    await handler(_message(), _prefilter())

    sent = json.loads(transport.calls[0].content)
    assert sent["request_id"] == "fixed-request-id"


# --- классификация ошибок (requirement 6) -----------------------------------


async def test_permanently_invalid_response_becomes_analysis_failed() -> None:
    transport = FakeTransport(
        [TransportResponse(200, b"not-json{{"), TransportResponse(200, b"still-not-json{{")]
    )
    handler = make_analysis_downstream(
        _client(transport), sources=_sources(), vacancies=_vacancies()
    )

    outcome = await handler(_message(), _prefilter())

    assert outcome.status == "analysis_failed"
    assert outcome.error_code == "N8nResponseError"
    assert outcome.analysis_result_json is None
    # ADR-0013: reason сохраняется отдельно от класса (Stage 8 регресс:
    # причина терялась и не восстанавливалась после потери логов).
    assert outcome.error_detail == (
        "n8n analysis response invalid after retry: response body is not valid JSON"
    )


async def test_exhausted_upstream_5xx_returns_to_queue_not_terminal() -> None:
    transport = FakeTransport([TransportResponse(500, b"")] * 3)  # 1 + max_upstream_retries(2)
    handler = make_analysis_downstream(
        _client(transport), sources=_sources(), vacancies=_vacancies()
    )

    outcome = await handler(_message(), _prefilter())

    assert outcome.status == "pending_analysis"
    assert outcome.error_code == "N8nUpstreamError"
    assert outcome.error_detail == "n8n analysis webhook reported upstream error: HTTP 500"


async def test_connection_error_returns_to_queue() -> None:
    transport = FakeTransport([N8nConnectionError("unreachable")])
    handler = make_analysis_downstream(
        _client(transport), sources=_sources(), vacancies=_vacancies()
    )

    outcome = await handler(_message(), _prefilter())

    assert outcome.status == "pending_analysis"
    assert outcome.error_code == "N8nConnectionError"
    assert outcome.error_detail == "unreachable"


async def test_permanent_4xx_becomes_terminal_analysis_failed() -> None:
    """Пункт 4 hardening-задачи: 4xx вне {408, 425, 429} — конфигурация/подпись/
    payload не самоисправляются повтором, поэтому терминально сразу."""
    transport = FakeTransport([TransportResponse(400, b"bad signature")])
    handler = make_analysis_downstream(
        _client(transport), sources=_sources(), vacancies=_vacancies()
    )

    outcome = await handler(_message(), _prefilter())

    assert outcome.status == "analysis_failed"
    assert outcome.error_code == "N8nClientError"
    assert outcome.analysis_result_json is None
    assert outcome.error_detail == "n8n analysis webhook rejected request: HTTP 400"


@pytest.mark.parametrize("status_code", [408, 425, 429])
async def test_retryable_4xx_returns_to_queue(status_code: int) -> None:
    """Пункт 4 hardening-задачи: 408/425/429 — HTTP сам считает их временными,
    поэтому внешний retry через очередь, не terminal."""
    transport = FakeTransport([TransportResponse(status_code, b"retry later")])
    handler = make_analysis_downstream(
        _client(transport), sources=_sources(), vacancies=_vacancies()
    )

    outcome = await handler(_message(), _prefilter())

    assert outcome.status == "pending_analysis"
    assert outcome.error_code == "N8nClientError"
    assert outcome.error_detail == f"n8n analysis webhook rejected request: HTTP {status_code}"


async def test_unknown_vacancy_id_retried_once_then_terminal() -> None:
    """Requirement 5: `vacancy_id` вне отправленного набора получает ровно один
    response-retry (как невалидный JSON/схема), затем становится terminal
    как `N8nResponseError` — не сохраняется."""
    bad_response = dict(VALID_RESPONSE)
    bad_response["vacancy_assessments"] = [
        dict(VALID_RESPONSE["vacancy_assessments"][0], vacancy_id="never_sent")  # type: ignore[index]
    ]
    bad_body = json.dumps(bad_response).encode()
    transport = FakeTransport(
        [TransportResponse(200, bad_body), TransportResponse(200, bad_body)]
    )
    handler = make_analysis_downstream(
        _client(transport), sources=_sources(), vacancies=_vacancies()
    )

    outcome = await handler(_message(), _prefilter())

    assert len(transport.calls) == 2  # изначальная попытка + ровно один повтор
    assert outcome.status == "analysis_failed"
    assert outcome.error_code == "N8nResponseError"
    assert outcome.analysis_result_json is None
    assert outcome.error_detail == (
        "n8n analysis response invalid after retry: "
        "AnalysisResponse.vacancy_assessments references a vacancy_id "
        "outside the sent set"
    )


async def test_unknown_vacancy_id_recovers_if_retry_is_valid() -> None:
    """Retry — это реальная вторая попытка, не гарантированный отказ: если
    второй ответ уже ссылается на отправленный vacancy_id, анализ succeeds."""
    bad_response = dict(VALID_RESPONSE)
    bad_response["vacancy_assessments"] = [
        dict(VALID_RESPONSE["vacancy_assessments"][0], vacancy_id="never_sent")  # type: ignore[index]
    ]
    transport = FakeTransport(
        [
            TransportResponse(200, json.dumps(bad_response).encode()),
            TransportResponse(200, json.dumps(VALID_RESPONSE).encode()),
        ]
    )
    handler = make_analysis_downstream(
        _client(transport), sources=_sources(), vacancies=_vacancies()
    )

    outcome = await handler(_message(), _prefilter())

    assert len(transport.calls) == 2
    assert outcome.status == "analysis_completed"
    assert outcome.error_code is None


async def test_no_pii_or_secret_in_logs_on_any_outcome(caplog: pytest.LogCaptureFixture) -> None:
    import logging

    transport = FakeTransport(
        [TransportResponse(200, b"not-json{{"), TransportResponse(200, b"still-not-json{{")]
    )
    handler = make_analysis_downstream(
        _client(transport), sources=_sources(), vacancies=_vacancies()
    )
    message = _message()

    with caplog.at_level(logging.DEBUG):
        await handler(message, _prefilter())

    for record in caplog.records:
        text = record.getMessage()
        assert SECRET.decode() not in text
        assert "Open to work" not in text
        for value in vars(record).values():
            assert value != SECRET
