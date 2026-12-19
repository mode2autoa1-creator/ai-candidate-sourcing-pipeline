"""`CandidateIndexService.upsert` — детерминированный dedup/upsert (`PROJECT_LOGIC
§9.1`/`§10`). Всё против реальной временной SQLite (`tmp_path`, `migrate()`),
без Telegram/n8n/DeepSeek — этот слой их не знает вообще.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

import pytest

from candidate_parser.domain.models import AuthorMetadata
from candidate_parser.logging_config import configure_logging
from candidate_parser.services.candidate_index import (
    STATUS_PROBABLE_CANDIDATE,
    STATUS_UNCERTAIN,
    CandidateIdentityConflictError,
    CandidateIndexService,
)
from candidate_parser.storage.migrations import migrate
from candidate_parser.storage.repositories import (
    CandidateIdentifierRepository,
    CandidateRepository,
    NewIdentifier,
    WriteCoordinator,
    connect,
)

NOW = datetime(2026, 7, 20, 12, 0, 0, tzinfo=UTC)
LATER = datetime(2026, 7, 20, 13, 0, 0, tzinfo=UTC)

SENTINEL_USERNAME = "sentinel_username_do_not_leak"
SENTINEL_EMAIL = "sentinel-do-not-leak@example.com"
SENTINEL_DISPLAY_NAME = "Sentinel Display Name Do Not Leak"


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "app.db"
    migrate(path)
    return path


def _author(
    *, telegram_user_id: int | None = None, username: str | None = None
) -> AuthorMetadata:
    return AuthorMetadata(
        telegram_user_id=telegram_user_id,
        username=username,
        display_name=SENTINEL_DISPLAY_NAME,
    )


# --- новый кандидат -----------------------------------------------------------


async def test_new_candidate_with_telegram_user_id_gets_probable_status(db_path) -> None:
    conn = await connect(db_path)
    try:
        service = CandidateIndexService(WriteCoordinator(conn))
        result = await service.upsert(author=_author(telegram_user_id=1), now=NOW)

        assert result.created is True
        stored = await CandidateRepository(conn).get(result.candidate_id)
        assert stored is not None
        assert stored.status == STATUS_PROBABLE_CANDIDATE
        assert stored.telegram_user_id == 1
        identifier_owner = await CandidateIdentifierRepository(conn).find_candidate(
            "telegram_user_id", "1"
        )
        assert identifier_owner == result.candidate_id
    finally:
        await conn.close()


async def test_new_candidate_attaches_both_user_id_and_username_identifiers(db_path) -> None:
    conn = await connect(db_path)
    try:
        service = CandidateIndexService(WriteCoordinator(conn))
        result = await service.upsert(
            author=_author(telegram_user_id=1, username=SENTINEL_USERNAME), now=NOW
        )

        idents = CandidateIdentifierRepository(conn)
        assert await idents.find_candidate("telegram_user_id", "1") == result.candidate_id
        assert (
            await idents.find_candidate("telegram_username", SENTINEL_USERNAME)
            == result.candidate_id
        )
    finally:
        await conn.close()


async def test_no_reliable_identifier_creates_uncertain_candidate_without_merging(
    db_path,
) -> None:
    """Requirement 5: канонический случай "нет надёжного идентификатора" —
    `status="uncertain"` (PROJECT_LOGIC §9.1), НЕ попытка fuzzy-объединения по
    display_name (requirement 2) — два анонимных сообщения дают ДВЕ разные
    строки, а не одну."""
    conn = await connect(db_path)
    try:
        service = CandidateIndexService(WriteCoordinator(conn))
        anonymous = _author()  # ни telegram_user_id, ни username

        first = await service.upsert(author=anonymous, now=NOW)
        second = await service.upsert(author=anonymous, now=LATER)

        assert first.created is True
        assert second.created is True
        assert first.candidate_id != second.candidate_id  # НЕ объединены по display_name

        for candidate_id in (first.candidate_id, second.candidate_id):
            stored = await CandidateRepository(conn).get(candidate_id)
            assert stored is not None
            assert stored.status == STATUS_UNCERTAIN
            assert stored.telegram_user_id is None
    finally:
        await conn.close()


# --- requirement 3: повторный upsert -------------------------------------------


async def test_repeated_message_from_same_person_returns_existing_candidate_id(db_path) -> None:
    conn = await connect(db_path)
    try:
        service = CandidateIndexService(WriteCoordinator(conn))
        author = _author(telegram_user_id=42, username=SENTINEL_USERNAME)

        first = await service.upsert(author=author, now=NOW)
        second = await service.upsert(author=author, now=LATER)

        assert first.candidate_id == second.candidate_id
        assert first.created is True
        assert second.created is False

        candidates_count_row = await conn.execute("SELECT COUNT(*) FROM candidates")
        (count,) = await candidates_count_row.fetchone()
        assert count == 1

        stored = await CandidateRepository(conn).get(first.candidate_id)
        assert stored is not None
        assert stored.first_seen_at != stored.last_seen_at  # last_seen_at продвинут
    finally:
        await conn.close()


async def test_repeated_upsert_does_not_duplicate_identifier_rows(db_path) -> None:
    conn = await connect(db_path)
    try:
        service = CandidateIndexService(WriteCoordinator(conn))
        author = _author(telegram_user_id=42, username=SENTINEL_USERNAME)

        await service.upsert(author=author, now=NOW)
        await service.upsert(author=author, now=LATER)

        count_row = await conn.execute("SELECT COUNT(*) FROM candidate_identifiers")
        (count,) = await count_row.fetchone()
        assert count == 2  # telegram_user_id + telegram_username, не 4
    finally:
        await conn.close()


async def test_username_only_repeat_without_user_id_merges_into_same_candidate(db_path) -> None:
    """Если `telegram_user_id` вообще ОТСУТСТВУЕТ в обоих сообщениях (анонимный
    автор/канал), username остаётся единственным доступным сигналом и
    противоречить ему нечему — повтор безопасно сливается в того же
    кандидата."""
    conn = await connect(db_path)
    try:
        service = CandidateIndexService(WriteCoordinator(conn))

        first = await service.upsert(author=_author(username=SENTINEL_USERNAME), now=NOW)
        second = await service.upsert(author=_author(username=SENTINEL_USERNAME), now=LATER)

        assert second.candidate_id == first.candidate_id
        assert second.created is False
    finally:
        await conn.close()


# --- identity policy: telegram_username — вторичный, не объединяет сам -----


async def test_new_user_id_with_reused_username_does_not_merge_into_old_owner(db_path) -> None:
    """Identity policy (второй проход интеграции): `telegram_username` —
    изменяемый вторичный идентификатор. Кандидат A когда-то держал
    `SENTINEL_USERNAME`. Позже совсем ДРУГОЙ человек (новый, ранее неизвестный
    `telegram_user_id`) публикует сообщение с ТЕМ ЖЕ username — Telegram
    разрешает переиспользовать освобождённый handle. Username НЕ должен сам
    по себе объединить это сообщение с A: должен появиться ОТДЕЛЬНЫЙ новый
    кандидат, а устаревшая привязка username к A — остаться нетронутой."""
    conn = await connect(db_path)
    try:
        service = CandidateIndexService(WriteCoordinator(conn))

        original_owner = await service.upsert(
            author=_author(telegram_user_id=1, username=SENTINEL_USERNAME), now=NOW
        )

        new_person = await service.upsert(
            author=_author(telegram_user_id=999, username=SENTINEL_USERNAME), now=LATER
        )

        assert new_person.created is True
        assert new_person.candidate_id != original_owner.candidate_id

        idents = CandidateIdentifierRepository(conn)
        # Устаревшая привязка username по-прежнему указывает на исходного
        # владельца — переиспользованный handle НЕ "украден" у него молча.
        assert (
            await idents.find_candidate("telegram_username", SENTINEL_USERNAME)
            == original_owner.candidate_id
        )
        assert await idents.find_candidate("telegram_user_id", "999") == new_person.candidate_id

        new_stored = await CandidateRepository(conn).get(new_person.candidate_id)
        assert new_stored is not None
        assert new_stored.telegram_user_id == 999
        assert new_stored.telegram_username is None  # не унаследован от чужого username
    finally:
        await conn.close()


async def test_different_user_ids_sharing_one_username_produce_separate_candidates(
    db_path,
) -> None:
    """Явное покрытие «разные user_id при одинаковом username», отдельно от
    сценария выше: ДВА разных человека, оба публикуются с одним и тем же
    username (не обязательно в духе «переезда» — просто оба сообщения несут
    один и тот же handle), но с разными `telegram_user_id` — обязаны остаться
    двумя разными кандидатами, не одним."""
    conn = await connect(db_path)
    try:
        service = CandidateIndexService(WriteCoordinator(conn))

        first_person = await service.upsert(
            author=_author(telegram_user_id=10, username=SENTINEL_USERNAME), now=NOW
        )
        second_person = await service.upsert(
            author=_author(telegram_user_id=20, username=SENTINEL_USERNAME), now=NOW
        )

        assert first_person.candidate_id != second_person.candidate_id
        assert first_person.created is True
        assert second_person.created is True

        count = await _count(conn, "candidates")
        assert count == 2
    finally:
        await conn.close()


async def test_known_user_id_with_unclaimed_username_still_attaches_it(db_path) -> None:
    """Контрастный тест: если username ЕЩЁ никому не принадлежит (не
    переиспользован), а `telegram_user_id` уже известен системе — обычное
    накопление идентификаторов по-прежнему работает (это НЕ то же самое, что
    запрет на объединение через чужой username)."""
    conn = await connect(db_path)
    try:
        service = CandidateIndexService(WriteCoordinator(conn))

        first = await service.upsert(author=_author(telegram_user_id=42), now=NOW)
        second = await service.upsert(
            author=_author(telegram_user_id=42, username=SENTINEL_USERNAME), now=LATER
        )

        assert second.candidate_id == first.candidate_id
        assert second.created is False
        idents = CandidateIdentifierRepository(conn)
        assert (
            await idents.find_candidate("telegram_username", SENTINEL_USERNAME)
            == first.candidate_id
        )
    finally:
        await conn.close()


# --- requirement 2: разные источники (одна и та же личность, разные "сообщения") --


async def test_same_identity_across_different_sources_resolves_to_one_candidate(db_path) -> None:
    conn = await connect(db_path)
    try:
        service = CandidateIndexService(WriteCoordinator(conn))
        author = _author(telegram_user_id=99, username=SENTINEL_USERNAME)

        from_source_a = await service.upsert(author=author, now=NOW)
        from_source_b = await service.upsert(author=author, now=LATER)

        assert from_source_a.candidate_id == from_source_b.candidate_id
    finally:
        await conn.close()


# --- extra_identifiers (email/phone/linkedin) — точка расширения ------------


async def test_extra_identifier_is_used_for_matching_when_caller_supplies_it(db_path) -> None:
    conn = await connect(db_path)
    try:
        service = CandidateIndexService(WriteCoordinator(conn))
        email = NewIdentifier(kind="email", value=SENTINEL_EMAIL)

        first = await service.upsert(
            author=_author(telegram_user_id=5), extra_identifiers=[email], now=NOW
        )
        # Второе сообщение: ДРУГОЙ telegram_user_id (например, второй аккаунт),
        # но ТОТ ЖЕ подтверждённый email — должно смёрджиться в одного.
        second = await service.upsert(
            author=_author(telegram_user_id=6), extra_identifiers=[email], now=LATER
        )

        assert second.candidate_id == first.candidate_id
        assert second.created is False
    finally:
        await conn.close()


# --- requirement 4: typed conflict, полный rollback ----------------------------


async def test_conflicting_identifiers_raise_typed_error_without_writing_anything(
    db_path,
) -> None:
    """Реалистичный конфликт: `telegram_user_id` сообщения резолвится в
    кандидата A, но подтверждённый email из того же сообщения уже привязан к
    ДРУГОМУ, ранее известному кандидату B — два независимых идентификатора
    одного сообщения не могут указывать на двух разных людей одновременно."""
    conn = await connect(db_path)
    try:
        service = CandidateIndexService(WriteCoordinator(conn))
        candidate_a = await service.upsert(author=_author(telegram_user_id=1), now=NOW)
        candidate_b = await service.upsert(
            author=_author(telegram_user_id=2),
            extra_identifiers=[NewIdentifier(kind="email", value=SENTINEL_EMAIL)],
            now=NOW,
        )

        before_candidates = await _count(conn, "candidates")
        before_identifiers = await _count(conn, "candidate_identifiers")

        with pytest.raises(CandidateIdentityConflictError) as exc_info:
            await service.upsert(
                author=_author(telegram_user_id=1),
                extra_identifiers=[NewIdentifier(kind="email", value=SENTINEL_EMAIL)],
                now=NOW,
            )

        error = exc_info.value
        assert set(error.candidate_ids) == {candidate_a.candidate_id, candidate_b.candidate_id}
        assert error.conflicting_kinds == ("email", "telegram_user_id")

        # requirement 4: ПОЛНЫЙ rollback — ни одна строка не изменилась.
        assert await _count(conn, "candidates") == before_candidates
        assert await _count(conn, "candidate_identifiers") == before_identifiers
        untouched = await CandidateRepository(conn).get(candidate_a.candidate_id)
        assert untouched is not None
        assert untouched.last_seen_at == untouched.first_seen_at  # touch_last_seen НЕ применился
    finally:
        await conn.close()


async def test_conflict_error_never_contains_raw_identifier_values(db_path) -> None:
    """Requirement 6: только ID и КАТЕГОРИИ (`kind`) в исключении, никогда
    значения (username/email/phone)."""
    conn = await connect(db_path)
    try:
        service = CandidateIndexService(WriteCoordinator(conn))
        await service.upsert(author=_author(telegram_user_id=1, username="alice_real"), now=NOW)
        await service.upsert(author=_author(telegram_user_id=2, username="bob_real"), now=NOW)

        with pytest.raises(CandidateIdentityConflictError) as exc_info:
            await service.upsert(
                author=_author(telegram_user_id=1, username="bob_real"), now=NOW
            )

        message = str(exc_info.value)
        assert "alice_real" not in message
        assert "bob_real" not in message
    finally:
        await conn.close()


# --- concurrency ---------------------------------------------------------------


async def test_concurrent_upserts_for_the_same_identity_create_exactly_one_candidate(
    db_path,
) -> None:
    """`WriteCoordinator` сериализует все транзакции на одном соединении
    (ADR-0004) — N конкурентных `upsert()` для ОДНОЙ и той же личности обязаны
    дать ровно одного кандидата, не гонку с несколькими INSERT."""
    conn = await connect(db_path)
    try:
        coordinator = WriteCoordinator(conn)
        service = CandidateIndexService(coordinator)
        author = _author(telegram_user_id=123, username=SENTINEL_USERNAME)

        results = await asyncio.gather(
            *(service.upsert(author=author, now=NOW) for _ in range(20))
        )

        candidate_ids = {result.candidate_id for result in results}
        assert len(candidate_ids) == 1
        assert sum(1 for result in results if result.created) == 1

        count = await _count(conn, "candidates")
        assert count == 1
        idents_count = await _count(conn, "candidate_identifiers")
        assert idents_count == 2  # telegram_user_id + telegram_username, не 40
    finally:
        await conn.close()


async def test_concurrent_upserts_for_different_identities_create_separate_candidates(
    db_path,
) -> None:
    conn = await connect(db_path)
    try:
        coordinator = WriteCoordinator(conn)
        service = CandidateIndexService(coordinator)

        results = await asyncio.gather(
            *(
                service.upsert(author=_author(telegram_user_id=i), now=NOW)
                for i in range(1, 11)
            )
        )

        assert len({result.candidate_id for result in results}) == 10
        assert all(result.created for result in results)
    finally:
        await conn.close()


# --- retry/restart: новый инстанс сервиса на том же соединении -----------------


async def test_new_service_instance_on_restart_still_dedupes_correctly(db_path) -> None:
    """Симулирует перезапуск процесса: сервис не хранит своё состояние — вся
    правда в БД, поэтому свежий `CandidateIndexService` на том же соединении
    обязан вести себя идентично уже работавшему."""
    conn = await connect(db_path)
    try:
        coordinator = WriteCoordinator(conn)
        author = _author(telegram_user_id=42, username=SENTINEL_USERNAME)

        first_service = CandidateIndexService(coordinator)
        first_result = await first_service.upsert(author=author, now=NOW)

        # "Перезапуск" — новый объект сервиса, то же соединение/координатор
        # (в реальном процессе это была бы новая aiosqlite.Connection к тому
        # же файлу; здесь координатор переиспользуется, чтобы не тянуть в тест
        # ещё один migrate()/connect() ради того же самого файла).
        restarted_service = CandidateIndexService(coordinator)
        second_result = await restarted_service.upsert(author=author, now=LATER)

        assert second_result.candidate_id == first_result.candidate_id
        assert second_result.created is False
    finally:
        await conn.close()


async def test_retry_after_transient_failure_does_not_duplicate_candidate(db_path) -> None:
    """Если вызывающий код (вне этого модуля) повторяет `upsert()` после
    сбоя где-то ПОСЛЕ успешного COMMIT (например, процесс упал до того, как
    прочитал результат) — повторный вызов не должен создать дубль. Сервис не
    хранит промежуточного состояния, поэтому "retry" здесь неотличим от
    "второе сообщение того же человека", что и требуется."""
    conn = await connect(db_path)
    try:
        service = CandidateIndexService(WriteCoordinator(conn))
        author = _author(telegram_user_id=1)

        first = await service.upsert(author=author, now=NOW)
        # Повтор той же логической операции ("ретрай").
        retried = await service.upsert(author=author, now=NOW)

        assert retried.candidate_id == first.candidate_id
        assert await _count(conn, "candidates") == 1
    finally:
        await conn.close()


# --- requirement 6: отсутствие PII в логах -------------------------------------


async def test_no_pii_in_logs_across_new_repeat_and_conflict_paths(
    db_path, caplog: pytest.LogCaptureFixture
) -> None:
    """`candidate_index.py` сам никогда не логирует identifier-значения — но
    сторонний `aiosqlite` на `DEBUG` логирует их как параметры SQL-запроса
    (`logging_config.py`, задокументированный риск). Реальный процесс всегда
    проходит через `bootstrap()`, который вызывает `configure_logging()`
    ДО первого обращения к БД (`bootstrap.py`, шаг 0) — этот тест
    воспроизводит ту же настройку явно, а не тестирует нереалистичный
    сценарий «БД используется без централизованного logging bootstrap»."""
    conn = await connect(db_path)
    try:
        configure_logging(level=logging.INFO)
        service = CandidateIndexService(WriteCoordinator(conn))

        with caplog.at_level(logging.DEBUG):
            # Путь 1: новый кандидат.
            a = await service.upsert(
                author=_author(telegram_user_id=1, username=SENTINEL_USERNAME), now=NOW
            )
            # Путь 2: повтор (touch_last_seen).
            await service.upsert(
                author=_author(telegram_user_id=1, username=SENTINEL_USERNAME), now=LATER
            )
            # Путь 3: конфликт (логирует WARNING).
            b = await service.upsert(author=_author(telegram_user_id=2), now=NOW)
            with pytest.raises(CandidateIdentityConflictError):
                await service.upsert(
                    author=_author(telegram_user_id=1),
                    extra_identifiers=[NewIdentifier(kind="telegram_user_id", value="2")],
                    now=NOW,
                )

        assert a.candidate_id and b.candidate_id  # (использовано, чтобы линтер не жаловался)
        _assert_no_sentinel_leak(caplog.records, SENTINEL_USERNAME, SENTINEL_EMAIL)
        _assert_no_sentinel_leak(caplog.records, SENTINEL_DISPLAY_NAME)
    finally:
        await conn.close()


def _assert_no_sentinel_leak(records: list[logging.LogRecord], *sentinels: str) -> None:
    for record in records:
        haystack = record.getMessage()
        for key, value in record.__dict__.items():
            haystack += f" {key}={value!r}"
        for sentinel in sentinels:
            assert sentinel not in haystack, f"leaked {sentinel!r} in log record: {haystack!r}"


async def _count(conn, table: str) -> int:
    cur = await conn.execute(f"SELECT COUNT(*) FROM {table}")
    (count,) = await cur.fetchone()
    return int(count)
