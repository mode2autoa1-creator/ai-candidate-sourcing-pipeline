"""Async-репозитории и Unit of Work.

Схему готовит sync-runner (`migrate`), затем репозитории работают через async
`connect`. Запись всегда идёт внутри `async with UnitOfWork(conn)` — видимая
граница COMMIT; чтение транзакции не требует. База временная (`tmp_path`).
"""

from datetime import UTC, datetime, timedelta

import aiosqlite
import pytest

from candidate_parser.domain.enums import LanguageCode
from candidate_parser.domain.models import AuthorMetadata, SourceConfig, SourceMessage
from candidate_parser.storage.migrations import migrate
from candidate_parser.storage.repositories import (
    NONCE_REPLAY_WINDOW_SECONDS,
    CandidateIdentifierRepository,
    CandidateRepository,
    NewCandidate,
    NewIdentifier,
    ProcessedMessageRepository,
    SentReportRepository,
    SourceCursorRepository,
    SourceRepository,
    UnitOfWork,
    WebhookNonceRepository,
    connect,
    to_source_message,
)

_ANONYMOUS_AUTHOR = AuthorMetadata()


def _source(source_id: str = "s1", *, chat_id: int = 1000, name: str = "Example",
            enabled: bool = True, category: str | None = "jobs") -> SourceConfig:
    return SourceConfig(
        id=source_id,
        name=name,
        telegram_chat_id=chat_id,
        enabled=enabled,
        languages=[LanguageCode.RU],
        category=category,
    )


def _message(source_id: str = "s1", *, chat_id: int = 1000, message_id: int = 1,
             text: str = "ищу работу",
             published_at: datetime = datetime(2026, 7, 18, tzinfo=UTC),
             author: AuthorMetadata = _ANONYMOUS_AUTHOR,
             url: str | None = None,
             has_attachment: bool = False) -> SourceMessage:
    return SourceMessage(
        source_id=source_id,
        chat_id=chat_id,
        message_id=message_id,
        text=text,
        published_at=published_at,
        author=author,
        url=url,
        has_attachment=has_attachment,
    )


async def _count(conn: aiosqlite.Connection, table: str) -> int:
    row = await (await conn.execute(f"SELECT COUNT(*) FROM {table}")).fetchone()
    assert row is not None
    return int(row[0])


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "app.db"
    migrate(path)  # sync-runner готовит схему до async-доступа
    return path


# --- sources ----------------------------------------------------------------


async def test_source_create_and_read(db_path) -> None:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000, name="IT chat", category="it"))
        stored = await SourceRepository(conn).get("s1")
        assert stored is not None
        assert (stored.id, stored.name, stored.chat_id) == ("s1", "IT chat", 1000)
        assert stored.category == "it"
        assert stored.enabled is True
        assert await SourceRepository(conn).get("missing") is None
    finally:
        await conn.close()


async def test_source_upsert_updates_in_place(db_path) -> None:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", name="old", enabled=True))
            await uow.sources.upsert(_source("s1", name="new", enabled=False))
        stored = await SourceRepository(conn).get("s1")
        assert stored is not None
        assert stored.name == "new"
        assert stored.enabled is False
        assert await _count(conn, "sources") == 1  # upsert обновил строку, а не создал вторую
    finally:
        await conn.close()


async def test_list_enabled_excludes_disabled(db_path) -> None:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1, enabled=True))
            await uow.sources.upsert(_source("s2", chat_id=2, enabled=False))
            await uow.sources.upsert(_source("s3", chat_id=3, enabled=True))
        enabled_ids = [s.id for s in await SourceRepository(conn).list_enabled()]
        assert enabled_ids == ["s1", "s3"]
    finally:
        await conn.close()


# --- курсоры ----------------------------------------------------------------


async def test_cursor_starts_at_zero(db_path) -> None:
    conn = await connect(db_path)
    try:
        assert await SourceCursorRepository(conn).get("s1") == 0
    finally:
        await conn.close()


async def test_cursor_advances_forward(db_path) -> None:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1"))
            assert await uow.cursors.advance("s1", 10) == 10
            assert await uow.cursors.advance("s1", 20) == 20
        assert await SourceCursorRepository(conn).get("s1") == 20
    finally:
        await conn.close()


async def test_cursor_never_moves_back(db_path) -> None:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1"))
            await uow.cursors.advance("s1", 20)
            assert await uow.cursors.advance("s1", 5) == 20  # назад не двигается
            assert await uow.cursors.advance("s1", 20) == 20  # повтор тоже не двигает
        assert await SourceCursorRepository(conn).get("s1") == 20
    finally:
        await conn.close()


async def test_cursor_requires_existing_source(db_path) -> None:
    conn = await connect(db_path)
    try:
        with pytest.raises(aiosqlite.IntegrityError):
            async with UnitOfWork(conn) as uow:
                await uow.cursors.advance("ghost", 1)
    finally:
        await conn.close()


# --- сообщения: дедуп, FK ----------------------------------------------------


async def test_message_recorded_once(db_path) -> None:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            new_id = await uow.messages.record(_message("s1", chat_id=1000, message_id=7))
        assert new_id is not None
        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 7)
        assert stored is not None
        assert stored.id == new_id
        assert stored.status == "received"
    finally:
        await conn.close()


async def test_duplicate_message_is_safe(db_path) -> None:
    """Повторный ключ (chat_id, message_id) не падает и не создаёт вторую строку."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            first = await uow.messages.record(_message("s1", chat_id=1000, message_id=7))
            second = await uow.messages.record(
                _message("s1", chat_id=1000, message_id=7, text="другой текст")
            )
        assert first is not None
        assert second is None  # дубль отклонён атомарно, без ошибки
        assert await _count(conn, "processed_messages") == 1
    finally:
        await conn.close()


async def test_message_requires_existing_source(db_path) -> None:
    conn = await connect(db_path)
    try:
        with pytest.raises(aiosqlite.IntegrityError):
            async with UnitOfWork(conn) as uow:
                await uow.messages.record(_message("ghost", message_id=1))
    finally:
        await conn.close()


# --- candidates + identifiers -----------------------------------------------


async def test_candidate_create_and_read(db_path) -> None:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            cid = await uow.candidates.add(
                NewCandidate(
                    telegram_user_id=42,
                    telegram_username="user42",
                    name="Ann",
                    profile_quality_score=80,
                    candidate_confidence=0.9,
                )
            )
        cands = CandidateRepository(conn)
        by_id = await cands.get(cid)
        assert by_id is not None
        assert by_id.telegram_user_id == 42
        assert by_id.name == "Ann"
        assert by_id.status == "probable_candidate"
        assert by_id.profile_quality_score == 80
        assert by_id.candidate_confidence == 0.9
        by_uid = await cands.get_by_user_id(42)
        assert by_uid is not None and by_uid.id == cid
        assert await cands.get(9999) is None
    finally:
        await conn.close()


async def test_candidate_with_identifiers_committed(db_path) -> None:
    """Кандидат с идентификаторами создаётся одной транзакцией (успешный COMMIT)."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            cid = await uow.add_candidate_with_identifiers(
                NewCandidate(telegram_user_id=1, name="A"),
                [NewIdentifier("telegram_user_id", "1"), NewIdentifier("email", "a@example.com")],
            )
        idents = CandidateIdentifierRepository(conn)
        assert await idents.find_candidate("email", "a@example.com") == cid
        assert await idents.find_candidate("telegram_user_id", "1") == cid
        assert await idents.find_candidate("email", "missing@example.com") is None
    finally:
        await conn.close()


async def test_candidate_rolls_back_on_identifier_conflict(db_path) -> None:
    """Конфликт идентификатора откатывает всю транзакцию, включая кандидата (требование 4)."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.add_candidate_with_identifiers(
                NewCandidate(telegram_user_id=1, name="A"),
                [NewIdentifier("email", "dup@example.com")],
            )
        with pytest.raises(aiosqlite.IntegrityError):
            async with UnitOfWork(conn) as uow:
                await uow.add_candidate_with_identifiers(
                    NewCandidate(telegram_user_id=2, name="B"),
                    [NewIdentifier("email", "dup@example.com")],  # конфликт UNIQUE(kind, value)
                )
        assert await CandidateRepository(conn).get_by_user_id(2) is None  # B откатан целиком
        assert await _count(conn, "candidates") == 1  # остался только A
        assert await _count(conn, "candidate_identifiers") == 1
    finally:
        await conn.close()


async def test_duplicate_telegram_user_id_rolls_back(db_path) -> None:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.candidates.add(NewCandidate(telegram_user_id=7, name="first"))
        with pytest.raises(aiosqlite.IntegrityError):
            async with UnitOfWork(conn) as uow:
                await uow.candidates.add(NewCandidate(telegram_user_id=7, name="second"))
        assert await _count(conn, "candidates") == 1
    finally:
        await conn.close()


# --- sent_reports: антидубль/cooldown (Phase 7.3), FK ------------------------

_CLAIM_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_COOLDOWN_DAYS = 30


async def test_report_claimed_once(db_path) -> None:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            cid = await uow.candidates.add(NewCandidate(telegram_user_id=1, name="A"))
            rid = await uow.reports.claim(
                cid, "vac1", 10, "fp1", cooldown_days=_COOLDOWN_DAYS, now=_CLAIM_NOW
            )
            assert rid is not None
        report = await SentReportRepository(conn).get(cid, "vac1")
        assert report is not None
        assert report.message_id == 10
        assert report.fingerprint == "fp1"
        assert report.status == "pending"
        assert report.sent_at is None  # строка зарезервирована до отправки (ADR-0008)
    finally:
        await conn.close()


async def test_duplicate_pending_claim_is_safe(db_path) -> None:
    """Второй claim для той же пары, пока первый ещё `pending`, отклоняется без ошибки."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            cid = await uow.candidates.add(NewCandidate(telegram_user_id=1))
        async with UnitOfWork(conn) as uow:
            first = await uow.reports.claim(
                cid, "vac1", 10, "fp1", cooldown_days=_COOLDOWN_DAYS, now=_CLAIM_NOW
            )
        async with UnitOfWork(conn) as uow:
            # другой msg, тот же (cand, vac) — всё ещё блокируется частичным индексом.
            second = await uow.reports.claim(
                cid, "vac1", 11, "fp1", cooldown_days=_COOLDOWN_DAYS, now=_CLAIM_NOW
            )
        assert first is not None
        assert second is None
        assert await _count(conn, "sent_reports") == 1
    finally:
        await conn.close()


async def test_claim_after_cooldown_elapsed_creates_new_history_row(db_path) -> None:
    """После `mark_sent` и истечения `cooldown_days` новый `claim` для той же пары
    заводит ВТОРУЮ строку (append-only история, Phase 7.3), первая не удаляется."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            cid = await uow.candidates.add(NewCandidate(telegram_user_id=1))
        async with UnitOfWork(conn) as uow:
            first_id = await uow.reports.claim(
                cid, "vac1", 10, "fp1", cooldown_days=_COOLDOWN_DAYS, now=_CLAIM_NOW
            )
            assert first_id is not None
            await uow.reports.mark_sent(first_id, 777, _CLAIM_NOW)

        later = _CLAIM_NOW + timedelta(days=_COOLDOWN_DAYS, seconds=1)
        async with UnitOfWork(conn) as uow:
            second_id = await uow.reports.claim(
                cid, "vac1", 11, "fp1", cooldown_days=_COOLDOWN_DAYS, now=later
            )
        assert second_id is not None
        assert second_id != first_id
        assert await _count(conn, "sent_reports") == 2  # история сохранена, не перезаписана

        latest = await SentReportRepository(conn).get(cid, "vac1")
        assert latest is not None
        assert latest.id == second_id
        assert latest.status == "pending"
    finally:
        await conn.close()


async def test_mark_abandoned_allows_immediate_reclaim(db_path) -> None:
    """`mark_abandoned` отпускает частичный индекс: новый `claim` разрешён немедленно,
    даже внутри cooldown-окна (requirement 7 задачи Phase 7.3: «abandoned разрешает
    новый claim»)."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            cid = await uow.candidates.add(NewCandidate(telegram_user_id=1))
        async with UnitOfWork(conn) as uow:
            first_id = await uow.reports.claim(
                cid, "vac1", 10, "fp1", cooldown_days=_COOLDOWN_DAYS, now=_CLAIM_NOW
            )
            assert first_id is not None
            await uow.reports.mark_abandoned(first_id, error_code="SendTimeoutError")

        soon_after = _CLAIM_NOW + timedelta(seconds=5)
        async with UnitOfWork(conn) as uow:
            second_id = await uow.reports.claim(
                cid, "vac1", 11, "fp1", cooldown_days=_COOLDOWN_DAYS, now=soon_after
            )
        assert second_id is not None
        assert second_id != first_id

        latest = await SentReportRepository(conn).get(cid, "vac1")
        assert latest is not None
        assert latest.id == second_id  # get() -> самая свежая попытка, а не первая

        cur = await conn.execute(
            "SELECT id, status, error_code FROM sent_reports ORDER BY id"
        )
        by_id = {int(r[0]): (str(r[1]), r[2]) for r in await cur.fetchall()}
        assert by_id[first_id] == ("abandoned", "SendTimeoutError")
        assert by_id[second_id] == ("pending", None)
    finally:
        await conn.close()


async def test_record_send_error_writes_error_code_without_changing_status(db_path) -> None:
    """Phase 7.4, requirement 7: `record_send_error` пишет диагностику на `pending`
    строке, но НЕ переводит её в `abandoned` — это остаётся исключительно ручным
    решением оператора (`mark_abandoned`, Phase 7.3)."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            cid = await uow.candidates.add(NewCandidate(telegram_user_id=1))
        async with UnitOfWork(conn) as uow:
            report_id = await uow.reports.claim(
                cid, "vac1", 10, "fp1", cooldown_days=_COOLDOWN_DAYS, now=_CLAIM_NOW
            )
            assert report_id is not None
            await uow.reports.record_send_error(report_id, "N8nReportUpstreamError")

        stored = await SentReportRepository(conn).get(cid, "vac1")
        assert stored is not None
        assert stored.status == "pending"  # НЕ abandoned
        assert stored.error_code == "N8nReportUpstreamError"
        assert stored.telegram_message_id is None
        assert stored.sent_at is None

        # Строка остаётся pending -> следующий claim для той же пары всё ещё
        # заблокирован частичным индексом (requirement 5: не повторяется автоматически).
        async with UnitOfWork(conn) as uow:
            retry_id = await uow.reports.claim(
                cid, "vac1", 11, "fp1", cooldown_days=_COOLDOWN_DAYS, now=_CLAIM_NOW
            )
        assert retry_id is None
    finally:
        await conn.close()


async def test_record_send_error_on_resolved_row_is_a_safe_no_op(db_path) -> None:
    """`WHERE status = 'pending'` — вызов на уже `sent`-строке не портит её
    (тот же приём, что и переходы `ProcessedMessageRepository`)."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            cid = await uow.candidates.add(NewCandidate(telegram_user_id=1))
        async with UnitOfWork(conn) as uow:
            report_id = await uow.reports.claim(
                cid, "vac1", 10, "fp1", cooldown_days=_COOLDOWN_DAYS, now=_CLAIM_NOW
            )
            assert report_id is not None
            await uow.reports.mark_sent(report_id, 777, _CLAIM_NOW)
        async with UnitOfWork(conn) as uow:
            await uow.reports.record_send_error(report_id, "SomeLateError")

        stored = await SentReportRepository(conn).get(cid, "vac1")
        assert stored is not None
        assert stored.status == "sent"
        assert stored.error_code is None  # не перезаписано поздним вызовом
        assert stored.telegram_message_id == 777
    finally:
        await conn.close()


async def test_list_pending_lists_only_unresolved_rows(db_path) -> None:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            cid = await uow.candidates.add(NewCandidate(telegram_user_id=1))
        async with UnitOfWork(conn) as uow:
            sent_id = await uow.reports.claim(
                cid, "vac_sent", 10, "fp1", cooldown_days=_COOLDOWN_DAYS, now=_CLAIM_NOW
            )
            assert sent_id is not None
            await uow.reports.mark_sent(sent_id, 777, _CLAIM_NOW)
        async with UnitOfWork(conn) as uow:
            pending_id = await uow.reports.claim(
                cid, "vac_pending", 11, "fp2", cooldown_days=_COOLDOWN_DAYS, now=_CLAIM_NOW
            )
            assert pending_id is not None

        pending = await SentReportRepository(conn).list_pending()
        assert [row.id for row in pending] == [pending_id]
        assert pending[0].vacancy_id == "vac_pending"
    finally:
        await conn.close()


async def test_claim_exactly_at_cooldown_boundary_allows_resend(db_path) -> None:
    """Ровно `cooldown_days` спустя `sent_at` — cooldown уже истёк (строгое `>`,
    requirement 7 задачи Phase 7.3: «точная граница cooldown»)."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            cid = await uow.candidates.add(NewCandidate(telegram_user_id=1))
        async with UnitOfWork(conn) as uow:
            first_id = await uow.reports.claim(
                cid, "vac1", 10, "fp1", cooldown_days=_COOLDOWN_DAYS, now=_CLAIM_NOW
            )
            assert first_id is not None
            await uow.reports.mark_sent(first_id, 777, _CLAIM_NOW)

        exactly_at_boundary = _CLAIM_NOW + timedelta(days=_COOLDOWN_DAYS)
        async with UnitOfWork(conn) as uow:
            second_id = await uow.reports.claim(
                cid, "vac1", 11, "fp1", cooldown_days=_COOLDOWN_DAYS, now=exactly_at_boundary
            )
        assert second_id is not None
    finally:
        await conn.close()


async def test_claim_one_second_before_cooldown_boundary_blocks_resend(db_path) -> None:
    """На секунду раньше границы cooldown — повтор всё ещё заблокирован."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            cid = await uow.candidates.add(NewCandidate(telegram_user_id=1))
        async with UnitOfWork(conn) as uow:
            first_id = await uow.reports.claim(
                cid, "vac1", 10, "fp1", cooldown_days=_COOLDOWN_DAYS, now=_CLAIM_NOW
            )
            assert first_id is not None
            await uow.reports.mark_sent(first_id, 777, _CLAIM_NOW)

        just_before_boundary = _CLAIM_NOW + timedelta(days=_COOLDOWN_DAYS) - timedelta(seconds=1)
        async with UnitOfWork(conn) as uow:
            second_id = await uow.reports.claim(
                cid, "vac1", 11, "fp1", cooldown_days=_COOLDOWN_DAYS, now=just_before_boundary
            )
        assert second_id is None
        assert await _count(conn, "sent_reports") == 1
    finally:
        await conn.close()


async def test_report_requires_existing_candidate(db_path) -> None:
    conn = await connect(db_path)
    try:
        with pytest.raises(aiosqlite.IntegrityError):
            async with UnitOfWork(conn) as uow:
                await uow.reports.claim(
                    999, "vac1", 10, "fp1", cooldown_days=_COOLDOWN_DAYS, now=_CLAIM_NOW
                )
    finally:
        await conn.close()


# --- Unit of Work: граница COMMIT/ROLLBACK ----------------------------------


async def test_uow_commits_on_success(db_path) -> None:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            cid = await uow.candidates.add(NewCandidate(telegram_user_id=5, name="C"))
            await uow.reports.claim(
                cid, "vac1", 7, "fp1", cooldown_days=_COOLDOWN_DAYS, now=_CLAIM_NOW
            )
        assert await SourceRepository(conn).get("s1") is not None
        cand = await CandidateRepository(conn).get(cid)
        assert cand is not None and cand.name == "C"
        assert await SentReportRepository(conn).get(cid, "vac1") is not None
    finally:
        await conn.close()


async def test_uow_rolls_back_whole_block_on_exception(db_path) -> None:
    """Любое исключение внутри блока откатывает все его записи (полный rollback)."""
    conn = await connect(db_path)
    try:
        with pytest.raises(RuntimeError):
            async with UnitOfWork(conn) as uow:
                await uow.sources.upsert(_source("s1", chat_id=1000))
                await uow.candidates.add(NewCandidate(telegram_user_id=1, name="x"))
                raise RuntimeError("boom")  # не связано с БД — всё равно откат
        assert await SourceRepository(conn).get("s1") is None
        assert await _count(conn, "candidates") == 0
    finally:
        await conn.close()


async def test_single_operation_commits_and_survives_reopen(db_path) -> None:
    """Одиночная безопасная операция: один блок UnitOfWork, данные переживают переоткрытие."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            await uow.messages.record(_message("s1", chat_id=1000, message_id=7))
    finally:
        await conn.close()

    conn2 = await connect(db_path)  # эмуляция повторного запуска процесса
    try:
        assert await ProcessedMessageRepository(conn2).get_by_key(1000, 7) is not None
        async with UnitOfWork(conn2) as uow:
            again = await uow.messages.record(_message("s1", chat_id=1000, message_id=7))
        assert again is None  # дедуп сохраняется между запусками
    finally:
        await conn2.close()


# --- webhook_nonces: атомарная регистрация, окно replay protection (ADR-0011) -


async def test_nonce_accepted_once(db_path) -> None:
    conn = await connect(db_path)
    try:
        now = datetime(2026, 7, 18, 12, 0, 0, tzinfo=UTC)
        async with UnitOfWork(conn) as uow:
            accepted = await uow.nonces.register("n1", now, now=now)
        assert accepted is True
        assert await WebhookNonceRepository(conn).get("n1") is not None
    finally:
        await conn.close()


async def test_replayed_nonce_is_rejected(db_path) -> None:
    """Повторное предъявление того же nonce отклоняется — без ошибки, без SELECT."""
    conn = await connect(db_path)
    try:
        now = datetime(2026, 7, 18, 12, 0, 0, tzinfo=UTC)
        async with UnitOfWork(conn) as uow:
            first = await uow.nonces.register("n1", now, now=now)
        async with UnitOfWork(conn) as uow:
            replay = await uow.nonces.register("n1", now, now=now + timedelta(seconds=1))
        assert first is True
        assert replay is False
        assert await _count(conn, "webhook_nonces") == 1
    finally:
        await conn.close()


async def test_nonce_within_window_boundary_is_accepted(db_path) -> None:
    """Ровно на границе окна (300с) nonce ещё принимается: «старше» — строго больше."""
    conn = await connect(db_path)
    try:
        timestamp = datetime(2026, 7, 18, 12, 0, 0, tzinfo=UTC)
        now = timestamp + timedelta(seconds=NONCE_REPLAY_WINDOW_SECONDS)
        async with UnitOfWork(conn) as uow:
            accepted = await uow.nonces.register("edge", timestamp, now=now)
        assert accepted is True
    finally:
        await conn.close()


async def test_nonce_outside_window_is_rejected(db_path) -> None:
    """timestamp старше окна (300с+1) отклоняется до вставки — nonce не сохраняется."""
    conn = await connect(db_path)
    try:
        timestamp = datetime(2026, 7, 18, 12, 0, 0, tzinfo=UTC)
        now = timestamp + timedelta(seconds=NONCE_REPLAY_WINDOW_SECONDS + 1)
        async with UnitOfWork(conn) as uow:
            accepted = await uow.nonces.register("expired", timestamp, now=now)
        assert accepted is False
        assert await WebhookNonceRepository(conn).get("expired") is None
    finally:
        await conn.close()


async def test_nonce_with_future_timestamp_within_window_is_accepted(db_path) -> None:
    """Окно симметрично: timestamp из ближайшего будущего — не только из прошлого."""
    conn = await connect(db_path)
    try:
        now = datetime(2026, 7, 18, 12, 0, 0, tzinfo=UTC)
        timestamp = now + timedelta(seconds=NONCE_REPLAY_WINDOW_SECONDS)
        async with UnitOfWork(conn) as uow:
            accepted = await uow.nonces.register("future-ok", timestamp, now=now)
        assert accepted is True
    finally:
        await conn.close()


async def test_nonce_with_future_timestamp_outside_window_is_rejected(db_path) -> None:
    """timestamp из будущего дальше окна (300с+1) отклоняется — nonce не сохраняется.

    Симметрия важна сама по себе: без неё штамп из будущего копил бы nonce-строки,
    которые ``purge_expired`` (``created_at < cutoff``) никогда бы не счёл протухшими.
    """
    conn = await connect(db_path)
    try:
        now = datetime(2026, 7, 18, 12, 0, 0, tzinfo=UTC)
        timestamp = now + timedelta(seconds=NONCE_REPLAY_WINDOW_SECONDS + 1)
        async with UnitOfWork(conn) as uow:
            accepted = await uow.nonces.register("future-bad", timestamp, now=now)
        assert accepted is False
        assert await WebhookNonceRepository(conn).get("future-bad") is None
    finally:
        await conn.close()


async def test_nonce_registration_rolls_back(db_path) -> None:
    """Исключение после регистрации откатывает саму регистрацию — nonce не занят."""
    conn = await connect(db_path)
    try:
        now = datetime(2026, 7, 18, 12, 0, 0, tzinfo=UTC)
        with pytest.raises(RuntimeError):
            async with UnitOfWork(conn) as uow:
                await uow.nonces.register("n1", now, now=now)
                raise RuntimeError("boom")
        assert await WebhookNonceRepository(conn).get("n1") is None
        async with UnitOfWork(conn) as uow:  # после отката nonce свободен
            accepted = await uow.nonces.register("n1", now, now=now)
        assert accepted is True
    finally:
        await conn.close()


async def test_nonce_persists_across_reopen(db_path) -> None:
    """Закоммиченный nonce переживает переоткрытие базы — replay остаётся отклонён."""
    conn = await connect(db_path)
    try:
        now = datetime(2026, 7, 18, 12, 0, 0, tzinfo=UTC)
        async with UnitOfWork(conn) as uow:
            await uow.nonces.register("n1", now, now=now)
    finally:
        await conn.close()

    conn2 = await connect(db_path)
    try:
        async with UnitOfWork(conn2) as uow:
            replay = await uow.nonces.register("n1", now, now=now + timedelta(seconds=1))
        assert replay is False
    finally:
        await conn2.close()


async def test_purge_expired_nonces_in_batches(db_path) -> None:
    conn = await connect(db_path)
    try:
        old = datetime(2020, 1, 1, tzinfo=UTC)
        async with UnitOfWork(conn) as uow:
            for i in range(5):
                await uow.nonces.register(f"old{i}", old, now=old)
        now = old + timedelta(days=1)  # далеко за окном 300с
        async with UnitOfWork(conn) as uow:
            first_batch = await uow.nonces.purge_expired(now=now, batch_size=3)
        async with UnitOfWork(conn) as uow:
            second_batch = await uow.nonces.purge_expired(now=now, batch_size=3)
        assert (first_batch, second_batch) == (3, 2)
        assert await _count(conn, "webhook_nonces") == 0
    finally:
        await conn.close()


async def test_purge_expired_nonces_keeps_fresh_ones(db_path) -> None:
    conn = await connect(db_path)
    try:
        old = datetime(2020, 1, 1, tzinfo=UTC)
        now = datetime(2026, 7, 18, tzinfo=UTC)
        async with UnitOfWork(conn) as uow:
            await uow.nonces.register("old", old, now=old)
            await uow.nonces.register("fresh", now, now=now)
            purged = await uow.nonces.purge_expired(now=now)
        assert purged == 1
        assert await WebhookNonceRepository(conn).get("old") is None
        assert await WebhookNonceRepository(conn).get("fresh") is not None
    finally:
        await conn.close()


# --- retention: чистит content, ключ и дедуп сохраняются (G-06) -------------


async def test_purge_content_clears_old_text(db_path) -> None:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            # status="report_sent": строка, ещё ожидающая ingestion-обработки
            # (received/processing), retention намеренно не трогает — см.
            # test_purge_content_skips_messages_awaiting_processing ниже.
            await uow.messages.record(
                _message("s1", chat_id=1000, message_id=1,
                          published_at=datetime(2020, 1, 1, tzinfo=UTC)),
                status="report_sent",
            )
        async with UnitOfWork(conn) as uow:
            purged = await uow.retention.purge_content(older_than=datetime(2025, 1, 1, tzinfo=UTC))
        assert purged == 1
        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
        assert stored is not None  # строка на месте
        row = await (await conn.execute(
            "SELECT original_text FROM processed_messages WHERE chat_id=? AND message_id=?",
            (1000, 1),
        )).fetchone()
        assert row[0] is None  # содержимое очищено
    finally:
        await conn.close()


async def test_purge_content_skips_recent_messages(db_path) -> None:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            await uow.messages.record(
                _message("s1", chat_id=1000, message_id=1,
                          published_at=datetime(2026, 7, 1, tzinfo=UTC))
            )
        async with UnitOfWork(conn) as uow:
            purged = await uow.retention.purge_content(older_than=datetime(2025, 1, 1, tzinfo=UTC))
        assert purged == 0
        row = await (await conn.execute(
            "SELECT original_text FROM processed_messages WHERE chat_id=? AND message_id=?",
            (1000, 1),
        )).fetchone()
        assert row[0] == "ищу работу"
    finally:
        await conn.close()


async def test_dedup_key_survives_retention(db_path) -> None:
    """G-06: после очистки контента повторный catch-up того же сообщения не создаёт
    новую строку и не запускает повторный анализ — ключ (chat_id, message_id) ловит дубль."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            original_id = await uow.messages.record(
                _message("s1", chat_id=1000, message_id=1,
                          published_at=datetime(2020, 1, 1, tzinfo=UTC)),
                status="report_sent",
            )
        async with UnitOfWork(conn) as uow:
            await uow.retention.purge_content(older_than=datetime(2025, 1, 1, tzinfo=UTC))

        # Повторный catch-up того же (chat_id, message_id) — как будто снова увидели сообщение.
        async with UnitOfWork(conn) as uow:
            replay_id = await uow.messages.record(
                _message("s1", chat_id=1000, message_id=1, text="снова тот же текст",
                          published_at=datetime(2020, 1, 1, tzinfo=UTC))
            )
        assert replay_id is None  # не новый анализ — дубль пойман по ключу, не по content
        assert await _count(conn, "processed_messages") == 1
        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
        assert stored is not None
        assert stored.id == original_id
    finally:
        await conn.close()


async def test_purge_content_respects_batch_size(db_path) -> None:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            for i in range(1, 6):
                await uow.messages.record(
                    _message("s1", chat_id=1000, message_id=i,
                              published_at=datetime(2020, 1, 1, tzinfo=UTC)),
                    status="report_sent",
                )
        cutoff = datetime(2025, 1, 1, tzinfo=UTC)
        async with UnitOfWork(conn) as uow:
            first = await uow.retention.purge_content(older_than=cutoff, batch_size=2)
        async with UnitOfWork(conn) as uow:
            second = await uow.retention.purge_content(older_than=cutoff, batch_size=2)
            third = await uow.retention.purge_content(older_than=cutoff, batch_size=2)
        assert (first, second, third) == (2, 2, 1)
    finally:
        await conn.close()


async def test_purge_content_rolls_back(db_path) -> None:
    """Исключение после purge откатывает очистку — original_text не теряется."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            await uow.messages.record(
                _message("s1", chat_id=1000, message_id=1, text="секретный текст",
                          published_at=datetime(2020, 1, 1, tzinfo=UTC)),
                status="report_sent",
            )
        with pytest.raises(RuntimeError):
            async with UnitOfWork(conn) as uow:
                await uow.retention.purge_content(older_than=datetime(2025, 1, 1, tzinfo=UTC))
                raise RuntimeError("boom")
        row = await (await conn.execute(
            "SELECT original_text FROM processed_messages WHERE chat_id=? AND message_id=?",
            (1000, 1),
        )).fetchone()
        assert row[0] == "секретный текст"  # откат вернул содержимое
    finally:
        await conn.close()


async def test_purge_content_persists_across_reopen(db_path) -> None:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            await uow.messages.record(
                _message("s1", chat_id=1000, message_id=1,
                          published_at=datetime(2020, 1, 1, tzinfo=UTC)),
                status="report_sent",
            )
        async with UnitOfWork(conn) as uow:
            await uow.retention.purge_content(older_than=datetime(2025, 1, 1, tzinfo=UTC))
    finally:
        await conn.close()

    conn2 = await connect(db_path)  # эмуляция повторного запуска процесса
    try:
        row = await (await conn2.execute(
            "SELECT original_text FROM processed_messages WHERE chat_id=? AND message_id=?",
            (1000, 1),
        )).fetchone()
        assert row[0] is None  # очистка пережила переоткрытие
        stored = await ProcessedMessageRepository(conn2).get_by_key(1000, 1)
        assert stored is not None  # ключ на месте
    finally:
        await conn2.close()


async def test_purge_content_skips_messages_awaiting_processing(db_path) -> None:
    """Требование 6: строка в `received` (ещё не прошла ingestion-retry) не
    теряет original_text под работающей retry-попыткой, даже если старая."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            await uow.messages.record(  # status по умолчанию — 'received'
                _message("s1", chat_id=1000, message_id=1,
                          published_at=datetime(2020, 1, 1, tzinfo=UTC))
            )
        async with UnitOfWork(conn) as uow:
            purged = await uow.retention.purge_content(older_than=datetime(2025, 1, 1, tzinfo=UTC))
        assert purged == 0
        row = await (await conn.execute(
            "SELECT original_text FROM processed_messages WHERE chat_id=? AND message_id=?",
            (1000, 1),
        )).fetchone()
        assert row[0] == "ищу работу"  # текст не тронут
    finally:
        await conn.close()


async def test_purge_content_skips_messages_currently_processing(db_path) -> None:
    """Строка, захваченная claim (`processing`), тоже не трогается retention —
    downstream может быть прямо сейчас в процессе выполнения."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            row_id = await uow.messages.record(
                _message("s1", chat_id=1000, message_id=1,
                          published_at=datetime(2020, 1, 1, tzinfo=UTC))
            )
        assert row_id is not None
        async with UnitOfWork(conn) as uow:
            claimed = await uow.messages.claim_for_processing(row_id)
        assert claimed is True

        async with UnitOfWork(conn) as uow:
            purged = await uow.retention.purge_content(older_than=datetime(2025, 1, 1, tzinfo=UTC))
        assert purged == 0
        row = await (await conn.execute(
            "SELECT original_text FROM processed_messages WHERE chat_id=? AND message_id=?",
            (1000, 1),
        )).fetchone()
        assert row[0] == "ищу работу"
    finally:
        await conn.close()


async def test_purge_content_also_clears_author_fields(db_path) -> None:
    """Требование 6: retention чистит данные автора вместе с текстом."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            await uow.messages.record(
                _message(
                    "s1", chat_id=1000, message_id=1,
                    published_at=datetime(2020, 1, 1, tzinfo=UTC),
                    author=AuthorMetadata(
                        telegram_user_id=42, username="jdoe", display_name="John Doe"
                    ),
                ),
                status="report_sent",
            )
        async with UnitOfWork(conn) as uow:
            purged = await uow.retention.purge_content(older_than=datetime(2025, 1, 1, tzinfo=UTC))
        assert purged == 1

        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
        assert stored is not None
        assert stored.author_telegram_user_id is None
        assert stored.author_username is None
        assert stored.author_display_name is None
    finally:
        await conn.close()


# --- retention (Phase 8): не чистит строки, ещё нужные любому из четырёх
# конвейеров либо ручному разбору identity_conflict/report_pending ------------


@pytest.mark.parametrize(
    "status",
    [
        "pending_analysis",
        "indexing_candidate",
        "reporting",
        "candidate_indexed",
        "identity_conflict",
        "report_pending",
        "report_dry_run",
    ],
)
async def test_purge_content_skips_statuses_still_needed_by_a_worker_or_manual_review(
    db_path, status: str
) -> None:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            await uow.messages.record(
                _message("s1", chat_id=1000, message_id=1,
                          published_at=datetime(2020, 1, 1, tzinfo=UTC)),
                status=status,
            )
        async with UnitOfWork(conn) as uow:
            purged = await uow.retention.purge_content(older_than=datetime(2025, 1, 1, tzinfo=UTC))
        assert purged == 0
        row = await (await conn.execute(
            "SELECT original_text FROM processed_messages WHERE chat_id=? AND message_id=?",
            (1000, 1),
        )).fetchone()
        assert row[0] == "ищу работу"  # текст не тронут
    finally:
        await conn.close()


async def test_purge_content_skips_analysis_completed_not_yet_seen_by_candidate_index(
    db_path,
) -> None:
    """`analysis_completed` с `candidate_indexed_at IS NULL` — строка ЕЩЁ ЖДЁТ
    Candidate Index (маркер «не рассмотрена», `migrations/010_...`), а не
    полностью терминальна — нельзя выразить простым `status NOT IN (...)`,
    т.к. `analysis_completed` одновременно и ожидающий, и терминальный статус
    в зависимости от `candidate_indexed_at`."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            await uow.messages.record(
                _message("s1", chat_id=1000, message_id=1,
                          published_at=datetime(2020, 1, 1, tzinfo=UTC)),
                status="analysis_completed",
            )
        async with UnitOfWork(conn) as uow:
            purged = await uow.retention.purge_content(older_than=datetime(2025, 1, 1, tzinfo=UTC))
        assert purged == 0
        row = await (await conn.execute(
            "SELECT original_text FROM processed_messages WHERE chat_id=? AND message_id=?",
            (1000, 1),
        )).fetchone()
        assert row[0] == "ищу работу"
    finally:
        await conn.close()


async def test_purge_content_still_purges_analysis_completed_already_seen_below_threshold(
    db_path,
) -> None:
    """Контраст с тестом выше: `analysis_completed` с `candidate_indexed_at`
    заполненным — Candidate Index её УЖЕ рассмотрел и сознательно пропустил
    (ниже порога `§9.3`, `candidate_id` остаётся `NULL` навсегда) — терминальна
    для всех четырёх конвейеров, содержимое больше никому не нужно, чистка
    разрешена как раньше."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            await uow.messages.record(
                _message("s1", chat_id=1000, message_id=1,
                          published_at=datetime(2020, 1, 1, tzinfo=UTC)),
                status="analysis_completed",
            )
        await conn.execute(
            "UPDATE processed_messages SET candidate_indexed_at = ? "
            "WHERE chat_id = ? AND message_id = ?",
            (datetime(2020, 1, 2, tzinfo=UTC).isoformat(), 1000, 1),
        )
        await conn.commit()

        async with UnitOfWork(conn) as uow:
            purged = await uow.retention.purge_content(older_than=datetime(2025, 1, 1, tzinfo=UTC))
        assert purged == 1
        row = await (await conn.execute(
            "SELECT original_text FROM processed_messages WHERE chat_id=? AND message_id=?",
            (1000, 1),
        )).fetchone()
        assert row[0] is None
    finally:
        await conn.close()


@pytest.mark.parametrize(
    "status",
    ["report_not_eligible", "report_suppressed", "report_sent", "analysis_failed",
     "prefilter_rejected", "ingestion_failed"],
)
async def test_purge_content_still_purges_fully_terminal_statuses(db_path, status: str) -> None:
    """Контраст: статусы, терминальные для ВСЕХ конвейеров без ручного
    разбора — покрывались чисткой до этого прохода и продолжают покрываться."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            await uow.messages.record(
                _message("s1", chat_id=1000, message_id=1,
                          published_at=datetime(2020, 1, 1, tzinfo=UTC)),
                status=status,
            )
        async with UnitOfWork(conn) as uow:
            purged = await uow.retention.purge_content(older_than=datetime(2025, 1, 1, tzinfo=UTC))
        assert purged == 1
        row = await (await conn.execute(
            "SELECT original_text FROM processed_messages WHERE chat_id=? AND message_id=?",
            (1000, 1),
        )).fetchone()
        assert row[0] is None
    finally:
        await conn.close()


# --- author metadata: сохранение и восстановление после reopen (требование 1) --


async def test_author_metadata_persisted_and_readable_after_reopen(db_path) -> None:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            await uow.messages.record(
                _message(
                    "s1", chat_id=1000, message_id=1,
                    author=AuthorMetadata(
                        telegram_user_id=777, username="candidate1", display_name="Иван Иванов"
                    ),
                )
            )
    finally:
        await conn.close()

    conn2 = await connect(db_path)  # эмуляция перезапуска процесса
    try:
        stored = await ProcessedMessageRepository(conn2).get_by_key(1000, 1)
        assert stored is not None
        assert stored.author_telegram_user_id == 777
        assert stored.author_username == "candidate1"
        assert stored.author_display_name == "Иван Иванов"
    finally:
        await conn2.close()


async def test_author_metadata_defaults_to_null_when_anonymous(db_path) -> None:
    """Анонимный автор/пост от имени канала (все поля AuthorMetadata пустые) —
    не выдумываем значения, сохраняем NULL как есть."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            await uow.messages.record(_message("s1", chat_id=1000, message_id=1))
        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
        assert stored is not None
        assert stored.author_telegram_user_id is None
        assert stored.author_username is None
        assert stored.author_display_name is None
    finally:
        await conn.close()


# --- url/has_attachment + полный round-trip SourceMessage (требования 1-2, 4-6) -


async def test_url_and_attachment_persisted_and_readable_after_reopen(db_path) -> None:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            await uow.messages.record(
                _message(
                    "s1", chat_id=1000, message_id=1,
                    url="https://t.me/c/1000/1", has_attachment=True,
                )
            )
    finally:
        await conn.close()

    conn2 = await connect(db_path)  # эмуляция перезапуска процесса
    try:
        stored = await ProcessedMessageRepository(conn2).get_by_key(1000, 1)
        assert stored is not None
        assert stored.url == "https://t.me/c/1000/1"
        assert stored.has_attachment is True
    finally:
        await conn2.close()


async def test_message_without_url_or_attachment_round_trips_as_such(db_path) -> None:
    """Отсутствие url/вложения — тоже валидное состояние, не подменяем на что-то."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            await uow.messages.record(
                _message("s1", chat_id=1000, message_id=1, url=None, has_attachment=False)
            )
        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
        assert stored is not None
        assert stored.url is None
        assert stored.has_attachment is False
    finally:
        await conn.close()


async def test_to_source_message_full_round_trip_with_attachment_and_url(db_path) -> None:
    """Требования 1/4: полный round-trip всех полей SourceMessage/AuthorMetadata
    через каноническую `to_source_message` — сообщение с вложением и ссылкой."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
        original = _message(
            "s1", chat_id=1000, message_id=1, text="ищу работу python, см. вложение",
            published_at=datetime(2026, 7, 18, 12, 30, tzinfo=UTC),
            author=AuthorMetadata(
                telegram_user_id=777, username="candidate1", display_name="Иван Иванов"
            ),
            url="https://t.me/c/1000/1",
            has_attachment=True,
        )
        async with UnitOfWork(conn) as uow:
            await uow.messages.record(original)

        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
        assert stored is not None
        reconstructed = to_source_message(stored)

        assert reconstructed is not None
        assert reconstructed.source_id == original.source_id
        assert reconstructed.chat_id == original.chat_id
        assert reconstructed.message_id == original.message_id
        assert reconstructed.text == original.text
        assert reconstructed.published_at == original.published_at
        assert reconstructed.url == original.url
        assert reconstructed.has_attachment == original.has_attachment
        assert reconstructed.author == original.author
    finally:
        await conn.close()


async def test_to_source_message_full_round_trip_without_attachment_or_url(db_path) -> None:
    """Тот же round-trip для «обычного» текстового сообщения без вложения и ссылки —
    отсутствие значений тоже должно восстанавливаться точно, не заменяться заглушкой."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
        original = _message(
            "s1", chat_id=1000, message_id=1, text="просто текст без вложения",
            author=AuthorMetadata(),
            url=None,
            has_attachment=False,
        )
        async with UnitOfWork(conn) as uow:
            await uow.messages.record(original)

        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
        assert stored is not None
        reconstructed = to_source_message(stored)

        assert reconstructed is not None
        assert reconstructed.url is None
        assert reconstructed.has_attachment is False
        assert reconstructed.author == AuthorMetadata()
        assert reconstructed == original
    finally:
        await conn.close()


async def test_to_source_message_returns_none_after_retention(db_path) -> None:
    """Retention стёрла содержимое (original_text/url/author) — восстановить
    сообщение нечем, `to_source_message` возвращает `None`, а не частичный объект."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            await uow.messages.record(
                _message(
                    "s1", chat_id=1000, message_id=1,
                    published_at=datetime(2020, 1, 1, tzinfo=UTC),
                    url="https://t.me/c/1000/1", has_attachment=True,
                ),
                status="report_sent",
            )
        async with UnitOfWork(conn) as uow:
            purged = await uow.retention.purge_content(older_than=datetime(2025, 1, 1, tzinfo=UTC))
        assert purged == 1

        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
        assert stored is not None
        assert stored.url is None  # retention чистит url вместе с текстом (требование 6)
        assert stored.has_attachment is True  # но не has_attachment — не PII, не текст

        assert to_source_message(stored) is None
    finally:
        await conn.close()


async def test_purge_content_clears_url_but_keeps_has_attachment(db_path) -> None:
    """Требование 6, отдельно от полного round-trip: url чистится вместе с
    original_text/author, has_attachment остаётся — непубличный, но не PII."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            await uow.messages.record(
                _message(
                    "s1", chat_id=1000, message_id=1,
                    published_at=datetime(2020, 1, 1, tzinfo=UTC),
                    url="https://t.me/c/1000/1", has_attachment=True,
                ),
                status="report_sent",
            )
        async with UnitOfWork(conn) as uow:
            purged = await uow.retention.purge_content(older_than=datetime(2025, 1, 1, tzinfo=UTC))
        assert purged == 1

        row = await (await conn.execute(
            "SELECT url, has_attachment FROM processed_messages WHERE chat_id=? AND message_id=?",
            (1000, 1),
        )).fetchone()
        assert row[0] is None
        assert row[1] == 1  # has_attachment не тронут retention'ом
    finally:
        await conn.close()


async def test_purge_content_skips_url_for_messages_awaiting_processing(db_path) -> None:
    """Требование 6, в связке с уже существующим исключением по статусу: url
    сообщения, ещё не прошедшего ingestion-retry, тоже не должен теряться."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            await uow.messages.record(  # status по умолчанию — 'received'
                _message(
                    "s1", chat_id=1000, message_id=1,
                    published_at=datetime(2020, 1, 1, tzinfo=UTC),
                    url="https://t.me/c/1000/1",
                )
            )
        async with UnitOfWork(conn) as uow:
            purged = await uow.retention.purge_content(older_than=datetime(2025, 1, 1, tzinfo=UTC))
        assert purged == 0

        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
        assert stored is not None
        assert stored.url == "https://t.me/c/1000/1"
    finally:
        await conn.close()


# --- claim/mark_processing_failed/recover_interrupted: терминальный статус,
# восстановление после краха (требования 3-5) ---------------------------------


async def test_mark_processing_failed_returns_to_received_when_attempts_remain(db_path) -> None:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            row_id = await uow.messages.record(_message("s1", chat_id=1000, message_id=1))
        assert row_id is not None
        async with UnitOfWork(conn) as uow:
            await uow.messages.claim_for_processing(row_id)
        async with UnitOfWork(conn) as uow:
            await uow.messages.mark_processing_failed(
                row_id, error_code="RuntimeError", max_attempts=3
            )
        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
        assert stored is not None
        assert stored.status == "received"
        assert stored.attempts == 1
    finally:
        await conn.close()


async def test_mark_processing_failed_transitions_to_terminal_status_when_exhausted(
    db_path,
) -> None:
    """Требования 4/5: последняя допустимая попытка сразу уходит в терминальный
    `ingestion_failed`, минуя `received` — строка никогда не выглядит «ещё
    доступной», хотя попытки уже исчерпаны."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            row_id = await uow.messages.record(_message("s1", chat_id=1000, message_id=1))
        assert row_id is not None
        async with UnitOfWork(conn) as uow:
            await uow.messages.claim_for_processing(row_id)
        async with UnitOfWork(conn) as uow:
            await uow.messages.mark_processing_failed(
                row_id, error_code="RuntimeError", max_attempts=1
            )
        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
        assert stored is not None
        assert stored.status == "ingestion_failed"
        assert stored.attempts == 1

        # Исчерпанная строка не попадает в выборку retry.
        retryable = await ProcessedMessageRepository(conn).list_retryable(max_attempts=1)
        assert retryable == []
    finally:
        await conn.close()


async def test_claim_for_processing_rejects_terminal_row(db_path) -> None:
    """Требование 4/8: строка, уже ушедшая в `ingestion_failed`, не может быть
    захвачена повторно — исключена «повторная передача» после исчерпания."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            row_id = await uow.messages.record(_message("s1", chat_id=1000, message_id=1))
        assert row_id is not None
        async with UnitOfWork(conn) as uow:
            await uow.messages.claim_for_processing(row_id)
        async with UnitOfWork(conn) as uow:
            await uow.messages.mark_processing_failed(
                row_id, error_code="RuntimeError", max_attempts=1
            )

        async with UnitOfWork(conn) as uow:
            claimed_again = await uow.messages.claim_for_processing(row_id)
        assert claimed_again is False
    finally:
        await conn.close()


async def test_recover_interrupted_returns_processing_rows_to_received(db_path) -> None:
    """Требование 3: имитация краха — claim получен, но исход так и не разрешён
    (процесс «упал»). Восстановление при старте возвращает строку в `received`."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            row_id = await uow.messages.record(_message("s1", chat_id=1000, message_id=1))
        assert row_id is not None
        async with UnitOfWork(conn) as uow:
            claimed = await uow.messages.claim_for_processing(row_id)
        assert claimed is True

        async with UnitOfWork(conn) as uow:
            recovered = await uow.messages.recover_interrupted(
                max_attempts=5, error_code="ProcessInterrupted"
            )
        assert recovered == 1

        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
        assert stored is not None
        assert stored.status == "received"
        assert stored.attempts == 1
        assert stored.error_code == "ProcessInterrupted"
    finally:
        await conn.close()


async def test_recover_interrupted_marks_exhausted_rows_terminal(db_path) -> None:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            row_id = await uow.messages.record(_message("s1", chat_id=1000, message_id=1))
        assert row_id is not None
        async with UnitOfWork(conn) as uow:
            await uow.messages.claim_for_processing(row_id)

        async with UnitOfWork(conn) as uow:
            recovered = await uow.messages.recover_interrupted(
                max_attempts=1, error_code="ProcessInterrupted"
            )
        assert recovered == 1

        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
        assert stored is not None
        assert stored.status == "ingestion_failed"
    finally:
        await conn.close()


async def test_recover_interrupted_ignores_received_and_terminal_rows(db_path) -> None:
    """Только `processing` восстанавливается — `received` (ничей claim) и уже
    терминальные строки не трогаются лишним `attempts + 1`."""
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.sources.upsert(_source("s1", chat_id=1000))
            await uow.messages.record(_message("s1", chat_id=1000, message_id=1))  # received

        async with UnitOfWork(conn) as uow:
            recovered = await uow.messages.recover_interrupted(
                max_attempts=5, error_code="ProcessInterrupted"
            )
        assert recovered == 0

        stored = await ProcessedMessageRepository(conn).get_by_key(1000, 1)
        assert stored is not None
        assert stored.status == "received"
        assert stored.attempts == 0
    finally:
        await conn.close()
