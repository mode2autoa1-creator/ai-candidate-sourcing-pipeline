"""Интеграционные тесты `services/report_delivery.py::ReportDeliveryService`
(Phase 7.2 + Phase 7.3 cooldown/восстановление + Phase 7.4 диагностика ошибок).

Реальный `aiosqlite` на временном файле (`tmp_path`), реальные миграции,
реальный `WriteCoordinator`/`SentReportRepository` — только `TelegramReportSender`
подменён fake-реализацией (requirement 2 задачи Phase 7.2: реальный Bot API не
подключается, вместо него — `N8nReportSender`, Phase 7.4, протестирован
отдельно в `tests/unit/test_n8n_report_client.py` против fake transport).
Проверяем ADR-0008 + Phase 7.3-7.4 целиком: disqualifier/conflict/низкие
пороги не отправляются, второй eligible становится best и отправляется,
конкурентный дубль вызывает sender ровно один раз, сбой отправки после claim
не создаёт повтор (строка остаётся `pending`, санитизированный `error_code`
пишется автоматически, но статус НЕ становится `abandoned` — requirement 7
Phase 7.4), повтор в пределах cooldown пропускается, а после
`report_cooldown_days = 0` — отправляется снова, `mark_abandoned` разрешает
новую доставку немедленно, PII не попадает ни в логи, ни в исключения этого
сервиса.

Точная граница cooldown (`claim` ровно/на секунду раньше границы) проверяется
на уровне репозитория, где `now` — явный управляемый параметр
(`tests/integration/test_repositories.py`) — `ReportDeliveryService.deliver`
использует `datetime.now(UTC)` реального времени и не годится для проверки
границы день-в-день; здесь проверяется поведение сервиса при `cooldown_days
= 0` (немедленно истёк) и `= 30` по умолчанию (заведомо не истёк), где
реальный ход времени между двумя вызовами теста (миллисекунды) не влияет
на исход.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

import pytest

from candidate_parser.domain.analysis import AnalysisResponse
from candidate_parser.domain.models import AuthorMetadata, SourceMessage, VacancyConfig
from candidate_parser.domain.results import TalentPoolDecision
from candidate_parser.services.report_delivery import (
    SENT,
    SKIPPED_DRY_RUN,
    SKIPPED_DUPLICATE,
    SKIPPED_NOT_ELIGIBLE,
    ReportDeliveryService,
)
from candidate_parser.storage.migrations import migrate
from candidate_parser.storage.repositories import (
    NewCandidate,
    UnitOfWork,
    WriteCoordinator,
    connect,
)

TALENT_POOL = TalentPoolDecision(passed=True, profile_quality_score=80, reason="ok")

ALL_MATCH_AXES = {
    "role": "match",
    "must_have": "match",
    "experience": "match",
    "industry": "match",
    "location": "match",
    "language": "match",
}


class FakeTelegramReportSender:
    """Fake `TelegramReportSender` (requirement 2): без сети, считает вызовы."""

    def __init__(self, *, fail_first_n: int = 0) -> None:
        self.sent_texts: list[str] = []
        self._fail_first_n = fail_first_n
        self._next_message_id = 1000

    async def send(self, report_text: str) -> int:
        if self._fail_first_n > 0:
            self._fail_first_n -= 1
            raise RuntimeError("simulated Telegram Bot API failure")
        self.sent_texts.append(report_text)
        self._next_message_id += 1
        return self._next_message_id


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "app.db"
    migrate(path)
    return path


def _message(*, message_id: int = 42) -> SourceMessage:
    return SourceMessage(
        source_id="portugal_jobs",
        chat_id=-1001234567890,
        message_id=message_id,
        text="Open to work. Senior BD manager, Portugal.",
        published_at=datetime(2026, 7, 19, tzinfo=UTC),
        url="https://t.me/portugal_jobs/42",
        author=AuthorMetadata(telegram_user_id=555, username="john", display_name="J"),
    )


def _vacancy(
    vacancy_id: str,
    *,
    disqualifiers: list[str] | None = None,
    notification_threshold: int = 70,
    min_coverage: int = 40,
    report_cooldown_days: int | None = None,
) -> VacancyConfig:
    payload: dict[str, object] = {
        "id": vacancy_id,
        "title": f"Title {vacancy_id}",
        "disqualifiers": disqualifiers or [],
        "notification_threshold": notification_threshold,
        "min_coverage": min_coverage,
    }
    if report_cooldown_days is not None:
        payload["report_cooldown_days"] = report_cooldown_days
    return VacancyConfig.model_validate(payload)


def _assessment(
    vacancy_id: str,
    axes: dict[str, str],
    *,
    triggered_disqualifiers: list[dict[str, str]] | None = None,
) -> dict[str, object]:
    return {
        "vacancy_id": vacancy_id,
        "role_verdict": "exact" if axes.get("role") == "match" else "unknown",
        "axes": axes,
        "matched": ["signal"] if axes.get("role") == "match" else [],
        "conflicts": [],
        "unknown": [],
        "triggered_disqualifiers": triggered_disqualifiers or [],
    }


def _response(
    *,
    candidate_confidence: float = 0.9,
    candidate_name: str = "John Smith",
    vacancy_assessments: list[dict[str, object]] | None = None,
) -> AnalysisResponse:
    return AnalysisResponse.model_validate(
        {
            "message_class": "candidate",
            "candidate_confidence": candidate_confidence,
            "language": "en",
            "candidate": {"name": candidate_name, "roles": ["BDM"]},
            "evidence": [],
            "vacancy_assessments": vacancy_assessments or [],
        }
    )


async def _seed_candidate(conn) -> int:
    async with UnitOfWork(conn) as uow:
        return await uow.candidates.add(NewCandidate(telegram_user_id=555, name="John Smith"))


# --- не отправляется: disqualifier / conflict / пороги -----------------------


async def test_disqualified_vacancy_is_not_sent(db_path) -> None:
    conn = await connect(db_path)
    try:
        candidate_id = await _seed_candidate(conn)
        coordinator = WriteCoordinator(conn)
        response = _response(
            vacancy_assessments=[
                _assessment(
                    "v1",
                    ALL_MATCH_AXES,
                    triggered_disqualifiers=[{"disqualifier_id": "dq_1", "evidence": "x"}],
                )
            ]
        )
        vacancies = {"v1": _vacancy("v1", disqualifiers=["No sales experience"])}
        sender = FakeTelegramReportSender()
        service = ReportDeliveryService(coordinator, sender)

        outcome = await service.deliver(
            response, vacancies, TALENT_POOL, _message(), "Portugal Jobs", candidate_id
        )

        assert outcome.status == SKIPPED_NOT_ELIGIBLE
        assert sender.sent_texts == []
        async with coordinator.transaction() as uow:
            assert await uow.reports.get(candidate_id, "v1") is None
    finally:
        await conn.close()


async def test_hard_conflict_vacancy_is_not_sent(db_path) -> None:
    conn = await connect(db_path)
    try:
        candidate_id = await _seed_candidate(conn)
        coordinator = WriteCoordinator(conn)
        conflict_axes = dict(ALL_MATCH_AXES, location="conflict")
        response = _response(vacancy_assessments=[_assessment("v1", conflict_axes)])
        vacancies = {"v1": _vacancy("v1")}
        sender = FakeTelegramReportSender()
        service = ReportDeliveryService(coordinator, sender)

        outcome = await service.deliver(
            response, vacancies, TALENT_POOL, _message(), "Portugal Jobs", candidate_id
        )

        assert outcome.status == SKIPPED_NOT_ELIGIBLE
        assert sender.sent_texts == []
    finally:
        await conn.close()


async def test_low_candidate_confidence_is_not_sent(db_path) -> None:
    conn = await connect(db_path)
    try:
        candidate_id = await _seed_candidate(conn)
        coordinator = WriteCoordinator(conn)
        response = _response(
            candidate_confidence=0.5, vacancy_assessments=[_assessment("v1", ALL_MATCH_AXES)]
        )
        vacancies = {"v1": _vacancy("v1")}
        sender = FakeTelegramReportSender()
        service = ReportDeliveryService(coordinator, sender)

        outcome = await service.deliver(
            response, vacancies, TALENT_POOL, _message(), "Portugal Jobs", candidate_id
        )

        assert outcome.status == SKIPPED_NOT_ELIGIBLE
        assert sender.sent_texts == []
    finally:
        await conn.close()


# --- второй eligible становится best и реально отправляется ------------------


async def test_second_ranked_eligible_vacancy_is_sent_as_best(db_path) -> None:
    conn = await connect(db_path)
    try:
        candidate_id = await _seed_candidate(conn)
        coordinator = WriteCoordinator(conn)
        # "weak" relevance 100 / coverage 35 (role only); "strong" relevance 100 /
        # coverage 100, но disqualified — только "weak" остаётся eligible.
        weak_axes = dict.fromkeys(ALL_MATCH_AXES, "unknown") | {"role": "match"}
        response = _response(
            vacancy_assessments=[
                _assessment("weak", weak_axes),
                _assessment(
                    "strong",
                    ALL_MATCH_AXES,
                    triggered_disqualifiers=[{"disqualifier_id": "dq_1", "evidence": "x"}],
                ),
            ]
        )
        vacancies = {
            "weak": _vacancy("weak", min_coverage=0),
            "strong": _vacancy("strong", disqualifiers=["Some condition"]),
        }
        sender = FakeTelegramReportSender()
        service = ReportDeliveryService(coordinator, sender)

        outcome = await service.deliver(
            response, vacancies, TALENT_POOL, _message(), "Portugal Jobs", candidate_id
        )

        assert outcome.status == SENT
        assert len(sender.sent_texts) == 1
        async with coordinator.transaction() as uow:
            stored = await uow.reports.get(candidate_id, "weak")
            assert stored is not None
            assert stored.telegram_message_id == outcome.telegram_message_id
            assert stored.sent_at is not None
            assert await uow.reports.get(candidate_id, "strong") is None
    finally:
        await conn.close()


# --- конкурентный дубль вызывает sender один раз ------------------------------


async def test_concurrent_duplicate_delivery_calls_sender_once(db_path) -> None:
    conn = await connect(db_path)
    try:
        candidate_id = await _seed_candidate(conn)
        coordinator = WriteCoordinator(conn)
        response = _response(vacancy_assessments=[_assessment("v1", ALL_MATCH_AXES)])
        vacancies = {"v1": _vacancy("v1")}
        sender = FakeTelegramReportSender()
        service = ReportDeliveryService(coordinator, sender)

        outcomes = await asyncio.gather(
            service.deliver(
                response, vacancies, TALENT_POOL, _message(), "Portugal Jobs", candidate_id
            ),
            service.deliver(
                response, vacancies, TALENT_POOL, _message(), "Portugal Jobs", candidate_id
            ),
        )

        statuses = sorted(o.status for o in outcomes)
        assert statuses == sorted([SENT, SKIPPED_DUPLICATE])
        assert len(sender.sent_texts) == 1
    finally:
        await conn.close()


# --- cooldown: повтор до/после, abandoned разрешает новый claim (Phase 7.3) --


async def test_repeat_delivery_within_default_cooldown_is_skipped_as_duplicate(
    db_path,
) -> None:
    """Второй вызов `deliver` для той же пары сразу после успешной отправки —
    `report_cooldown_days` по умолчанию (30) заведомо не истёк за миллисекунды
    между двумя вызовами теста."""
    conn = await connect(db_path)
    try:
        candidate_id = await _seed_candidate(conn)
        coordinator = WriteCoordinator(conn)
        response = _response(vacancy_assessments=[_assessment("v1", ALL_MATCH_AXES)])
        vacancies = {"v1": _vacancy("v1")}  # default report_cooldown_days = 30
        sender = FakeTelegramReportSender()
        service = ReportDeliveryService(coordinator, sender)

        first = await service.deliver(
            response, vacancies, TALENT_POOL, _message(), "Portugal Jobs", candidate_id
        )
        second = await service.deliver(
            response, vacancies, TALENT_POOL, _message(), "Portugal Jobs", candidate_id
        )

        assert first.status == SENT
        assert second.status == SKIPPED_DUPLICATE
        assert len(sender.sent_texts) == 1
    finally:
        await conn.close()


async def test_repeat_delivery_after_cooldown_elapsed_sends_again(db_path) -> None:
    """`report_cooldown_days = 0` — cooldown истёк уже в момент отправки: второй
    вызов `deliver` для той же пары заводит НОВУЮ строку истории и реально
    отправляет второй раз (requirement 3 задачи Phase 7.3: «повтор... после
    истечения cooldown»)."""
    conn = await connect(db_path)
    try:
        candidate_id = await _seed_candidate(conn)
        coordinator = WriteCoordinator(conn)
        response = _response(vacancy_assessments=[_assessment("v1", ALL_MATCH_AXES)])
        vacancies = {"v1": _vacancy("v1", report_cooldown_days=0)}
        sender = FakeTelegramReportSender()
        service = ReportDeliveryService(coordinator, sender)

        first = await service.deliver(
            response, vacancies, TALENT_POOL, _message(), "Portugal Jobs", candidate_id
        )
        second = await service.deliver(
            response, vacancies, TALENT_POOL, _message(), "Portugal Jobs", candidate_id
        )

        assert first.status == SENT
        assert second.status == SENT
        assert second.telegram_message_id != first.telegram_message_id
        assert len(sender.sent_texts) == 2
        async with coordinator.transaction() as uow:
            latest = await uow.reports.get(candidate_id, "v1")
            assert latest is not None
            assert latest.telegram_message_id == second.telegram_message_id
    finally:
        await conn.close()


async def test_mark_abandoned_pending_allows_new_delivery(db_path) -> None:
    """Оператор отпускает зависшую `pending`-строку (`mark_abandoned`, requirement
    6/7 задачи Phase 7.3) — следующий `deliver` для той же пары проходит немедленно,
    несмотря на действующий cooldown по умолчанию (30 дней)."""
    conn = await connect(db_path)
    try:
        candidate_id = await _seed_candidate(conn)
        coordinator = WriteCoordinator(conn)
        response = _response(vacancy_assessments=[_assessment("v1", ALL_MATCH_AXES)])
        vacancies = {"v1": _vacancy("v1")}
        failing_sender = FakeTelegramReportSender(fail_first_n=1)
        service = ReportDeliveryService(coordinator, failing_sender)

        with pytest.raises(RuntimeError, match="simulated Telegram Bot API failure"):
            await service.deliver(
                response, vacancies, TALENT_POOL, _message(), "Portugal Jobs", candidate_id
            )

        async with coordinator.transaction() as uow:
            stuck = await uow.reports.get(candidate_id, "v1")
            assert stuck is not None
            assert stuck.status == "pending"
            await uow.reports.mark_abandoned(stuck.id, error_code="RuntimeError")

        working_sender = FakeTelegramReportSender()
        retry_service = ReportDeliveryService(coordinator, working_sender)
        outcome = await retry_service.deliver(
            response, vacancies, TALENT_POOL, _message(), "Portugal Jobs", candidate_id
        )

        assert outcome.status == SENT
        assert len(working_sender.sent_texts) == 1
    finally:
        await conn.close()


# --- сбой отправки после claim не создаёт повтор ------------------------------


async def test_send_failure_after_claim_leaves_row_unsent_and_blocks_retry(db_path) -> None:
    conn = await connect(db_path)
    try:
        candidate_id = await _seed_candidate(conn)
        coordinator = WriteCoordinator(conn)
        response = _response(vacancy_assessments=[_assessment("v1", ALL_MATCH_AXES)])
        vacancies = {"v1": _vacancy("v1")}
        failing_sender = FakeTelegramReportSender(fail_first_n=1)
        service = ReportDeliveryService(coordinator, failing_sender)

        with pytest.raises(RuntimeError, match="simulated Telegram Bot API failure"):
            await service.deliver(
                response, vacancies, TALENT_POOL, _message(), "Portugal Jobs", candidate_id
            )

        async with coordinator.transaction() as uow:
            stored = await uow.reports.get(candidate_id, "v1")
            assert stored is not None  # claim закоммичен несмотря на упавшую отправку
            assert stored.status == "pending"  # НЕ abandoned — только оператор решает (Phase 7.3)
            assert stored.telegram_message_id is None
            assert stored.sent_at is None
            # Phase 7.4, requirement 7: санитизированный класс ошибки записан
            # автоматически (для оператора), но не текст/причина/сырое тело.
            assert stored.error_code == "RuntimeError"

        # "Повтор" тем же кандидатом/вакансией — claim() снова вернёт None
        # (частичный индекс на pending), sender.send больше не вызывается, дубля не будет.
        working_sender = FakeTelegramReportSender()
        retry_service = ReportDeliveryService(coordinator, working_sender)
        outcome = await retry_service.deliver(
            response, vacancies, TALENT_POOL, _message(), "Portugal Jobs", candidate_id
        )
        assert outcome.status == SKIPPED_DUPLICATE
        assert working_sender.sent_texts == []
    finally:
        await conn.close()


# --- PII не попадает в логи этого сервиса ------------------------------------


async def test_no_pii_in_report_delivery_logs(db_path, caplog: pytest.LogCaptureFixture) -> None:
    conn = await connect(db_path)
    try:
        candidate_id = await _seed_candidate(conn)
        coordinator = WriteCoordinator(conn)
        secret_name = "Confidential McSecretName"
        response = _response(
            candidate_name=secret_name, vacancy_assessments=[_assessment("v1", ALL_MATCH_AXES)]
        )
        vacancies = {"v1": _vacancy("v1")}
        sender = FakeTelegramReportSender()
        service = ReportDeliveryService(coordinator, sender)

        with caplog.at_level(logging.DEBUG, logger="candidate_parser.services.report_delivery"):
            outcome = await service.deliver(
                response, vacancies, TALENT_POOL, _message(), "Portugal Jobs", candidate_id
            )

        assert outcome.status == SENT
        own_records = [
            r for r in caplog.records if r.name == "candidate_parser.services.report_delivery"
        ]
        assert own_records  # сервис действительно что-то логирует
        for record in own_records:
            assert secret_name not in record.getMessage()
            for value in vars(record).values():
                assert secret_name not in str(value)
    finally:
        await conn.close()


async def test_no_pii_in_logs_when_send_fails(
    db_path, caplog: pytest.LogCaptureFixture
) -> None:
    """Requirement 7 задачи Phase 7.3: PII не попадает в логи и на пути отказа
    отправки, не только на пути успеха. `sender.send` может (в реальности) бросить
    исключение, чьё сообщение случайно содержит текст кандидата — этот сервис
    сам ничего не добавляет к исключению и не логирует его текст, поэтому секрет
    не должен появиться ни в одной записи логгера `services.report_delivery`."""
    conn = await connect(db_path)
    try:
        candidate_id = await _seed_candidate(conn)
        coordinator = WriteCoordinator(conn)
        secret_name = "Confidential McSecretName"
        response = _response(
            candidate_name=secret_name, vacancy_assessments=[_assessment("v1", ALL_MATCH_AXES)]
        )
        vacancies = {"v1": _vacancy("v1")}

        class LeakySender:
            async def send(self, report_text: str) -> int:
                raise RuntimeError(f"upstream rejected payload for {secret_name}")

        service = ReportDeliveryService(coordinator, LeakySender())

        with (
            caplog.at_level(logging.DEBUG, logger="candidate_parser.services.report_delivery"),
            pytest.raises(RuntimeError),
        ):
            await service.deliver(
                response, vacancies, TALENT_POOL, _message(), "Portugal Jobs", candidate_id
            )

        own_records = [
            r for r in caplog.records if r.name == "candidate_parser.services.report_delivery"
        ]
        for record in own_records:
            assert secret_name not in record.getMessage()
            for value in vars(record).values():
                assert secret_name not in str(value)
    finally:
        await conn.close()


# --- Defect B fix: dry_run gates claim/send (2026-07-21) ---------------------


async def test_dry_run_true_skips_sender_and_creates_no_sent_reports_claim(db_path) -> None:
    conn = await connect(db_path)
    try:
        candidate_id = await _seed_candidate(conn)
        coordinator = WriteCoordinator(conn)
        response = _response(vacancy_assessments=[_assessment("v1", ALL_MATCH_AXES)])
        vacancies = {"v1": _vacancy("v1")}
        sender = FakeTelegramReportSender()
        service = ReportDeliveryService(coordinator, sender, dry_run=True)

        outcome = await service.deliver(
            response, vacancies, TALENT_POOL, _message(), "Portugal Jobs", candidate_id
        )

        assert outcome.status == SKIPPED_DRY_RUN
        assert sender.sent_texts == []  # внешний sender не вызван
        async with coordinator.transaction() as uow:
            assert await uow.reports.get(candidate_id, "v1") is None  # claim не создан
    finally:
        await conn.close()


async def test_dry_run_false_default_still_sends(db_path) -> None:
    """Регрессия: `dry_run` — новый keyword-only параметр с дефолтом `False`,
    существующее поведение (реальная отправка) не меняется без явного флага."""
    conn = await connect(db_path)
    try:
        candidate_id = await _seed_candidate(conn)
        coordinator = WriteCoordinator(conn)
        response = _response(vacancy_assessments=[_assessment("v1", ALL_MATCH_AXES)])
        vacancies = {"v1": _vacancy("v1")}
        sender = FakeTelegramReportSender()
        service = ReportDeliveryService(coordinator, sender)  # dry_run не передан

        outcome = await service.deliver(
            response, vacancies, TALENT_POOL, _message(), "Portugal Jobs", candidate_id
        )

        assert outcome.status == SENT
        assert len(sender.sent_texts) == 1
    finally:
        await conn.close()


async def test_dry_run_does_not_check_or_affect_cooldown_state(db_path) -> None:
    """Под dry_run `claim` вообще не вызывается — повторный dry_run-вызов для
    той же пары снова получает SKIPPED_DRY_RUN (не SKIPPED_DUPLICATE), и
    последующая РЕАЛЬНАЯ отправка (dry_run=False) не блокируется несуществующим
    cooldown/pending-состоянием."""
    conn = await connect(db_path)
    try:
        candidate_id = await _seed_candidate(conn)
        coordinator = WriteCoordinator(conn)
        response = _response(vacancy_assessments=[_assessment("v1", ALL_MATCH_AXES)])
        vacancies = {"v1": _vacancy("v1")}
        sender = FakeTelegramReportSender()
        dry_service = ReportDeliveryService(coordinator, sender, dry_run=True)

        first = await dry_service.deliver(
            response, vacancies, TALENT_POOL, _message(), "Portugal Jobs", candidate_id
        )
        second = await dry_service.deliver(
            response, vacancies, TALENT_POOL, _message(), "Portugal Jobs", candidate_id
        )
        assert first.status == SKIPPED_DRY_RUN
        assert second.status == SKIPPED_DRY_RUN
        assert sender.sent_texts == []

        real_service = ReportDeliveryService(coordinator, sender, dry_run=False)
        real_outcome = await real_service.deliver(
            response, vacancies, TALENT_POOL, _message(), "Portugal Jobs", candidate_id
        )
        assert real_outcome.status == SENT
        assert len(sender.sent_texts) == 1
    finally:
        await conn.close()


async def test_no_pii_in_logs_on_dry_run_path(
    db_path, caplog: pytest.LogCaptureFixture
) -> None:
    conn = await connect(db_path)
    try:
        candidate_id = await _seed_candidate(conn)
        coordinator = WriteCoordinator(conn)
        secret_name = "Confidential McSecretName Dry Run"
        response = _response(
            candidate_name=secret_name, vacancy_assessments=[_assessment("v1", ALL_MATCH_AXES)]
        )
        vacancies = {"v1": _vacancy("v1")}
        sender = FakeTelegramReportSender()
        service = ReportDeliveryService(coordinator, sender, dry_run=True)

        with caplog.at_level(logging.DEBUG, logger="candidate_parser.services.report_delivery"):
            outcome = await service.deliver(
                response, vacancies, TALENT_POOL, _message(), "Portugal Jobs", candidate_id
            )

        assert outcome.status == SKIPPED_DRY_RUN
        own_records = [
            r for r in caplog.records if r.name == "candidate_parser.services.report_delivery"
        ]
        assert own_records
        for record in own_records:
            assert secret_name not in record.getMessage()
            for value in vars(record).values():
                assert secret_name not in str(value)
    finally:
        await conn.close()
