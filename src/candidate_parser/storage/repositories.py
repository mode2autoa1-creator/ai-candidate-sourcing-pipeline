"""Async-репозитории и Unit of Work поверх aiosqlite (ADR-0004).

Вместе с ``migrations.py`` — единственное место, где живёт SQL. Один writer,
Python parser; n8n к базе не подключается. Правила слоя:

* доступ через ``aiosqlite``, чтобы не блокировать event loop Telethon;
* все значения идут параметрами ``?`` — пользовательский ввод в SQL не склеивается;
* репозитории ничего не логируют: ни текст сообщений, ни идентификаторы, ни PII;
* дедуп опирается на ``UNIQUE``-констрейнты и атомарный ``INSERT ... ON CONFLICT``
  без ``SELECT``-before-``INSERT`` (гонки live/catch-up ловит база, а не код).

**Транзакционная модель.** Методы репозиториев НЕ коммитят — они лишь готовят
изменения в открытой транзакции. Границу фиксации задаёт :class:`UnitOfWork`:

    async with UnitOfWork(conn) as uow:      # ← видимая граница транзакции
        cid = await uow.candidates.add(...)
        await uow.identifiers.add_many(cid, ...)
    # выход без ошибки → COMMIT; исключение внутри → ROLLBACK всего блока

Так несколько операций атомарны (создание кандидата с идентификаторами — одна
транзакция), а одиночная операция остаётся безопасной: это тот же блок с одним
вызовом. Наружу (в отчёт) данные уходят только после COMMIT — инвариант №1.

Реализованы sources, source_cursors, processed_messages, candidates,
candidate_identifiers, sent_reports (claim/mark_sent/mark_abandoned/
list_pending/record_send_error,
ADR-0008 + Phase 7.3 cooldown/история, ``migrations/009_...``), webhook_nonces,
retention (processed_messages). Backup/restore — в соседнем ``storage/backup.py``
(не async, разовая операция оператора). Оркестрация отправки (claim → send →
mark_sent) — ``services/report_delivery.py`` (Phase 7.2); ручное восстановление
зависших ``pending``-строк — ``scripts/report_recovery.py`` (Phase 7.3), не этот файл.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
from collections.abc import AsyncIterator, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from types import TracebackType

import aiosqlite

from candidate_parser.domain.models import AuthorMetadata, SourceConfig, SourceMessage
from candidate_parser.storage.db import BUSY_TIMEOUT_MS, FOREIGN_KEYS_ON, JOURNAL_MODE

# ADR-0011 / SECURITY.md §4: n8n отклоняет webhook, если |timestamp − now| больше
# 300 с — окно симметрично: и устаревший, и будущий timestamp отклоняются
# одинаково (иначе штамп из будущего копил бы nonce-строки, которые
# purge_expired никогда не сочтёт протухшими). Значение не изобретено, это
# системное требование протокола HMAC.
NONCE_REPLAY_WINDOW_SECONDS = 300


async def connect(path: str | Path) -> aiosqlite.Connection:
    """Открывает async-соединение и применяет PRAGMA из ADR-0004.

    Значения PRAGMA — константы из :mod:`candidate_parser.storage.db` (одна точка
    правды с sync-подключением миграций). PRAGMA не открывают транзакцию, поэтому
    выставляются сразу; commit/rollback дальше — забота :class:`UnitOfWork`.
    """
    conn = await aiosqlite.connect(path)
    try:
        await conn.execute(f"PRAGMA journal_mode={JOURNAL_MODE}")
        await conn.execute(f"PRAGMA foreign_keys={FOREIGN_KEYS_ON}")
        await conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    except Exception:
        await conn.close()
        raise
    return conn


# --- строки на чтение и на запись --------------------------------------------


@dataclass(frozen=True, slots=True)
class StoredSource:
    """Строка ``sources`` как её видит код (``enabled`` — уже bool)."""

    id: str
    name: str
    chat_id: int
    category: str | None
    enabled: bool
    created_at: str


@dataclass(frozen=True, slots=True)
class StoredMessage:
    """Подмножество ``processed_messages`` для чтения и восстановления обработки.

    Вместе с ``to_source_message`` — полный набор полей, необходимых, чтобы
    восстановить ``SourceMessage`` после retry/перезапуска без потерь
    (``migrations/006_url_and_attachment.sql``): ``original_text``/``attempts``
    нужны самому retry-проходу (``list_retryable``), ``author_*`` — минимальный
    ``AuthorMetadata`` (``migrations/005_...``), ``url``/``has_attachment`` —
    последние два поля ``SourceMessage``, которые раньше терялись при
    восстановлении.

    ``prefilter_decision``/``prefilter_signals`` (``migrations/
    007_prefilter_result.sql``) — аудит решения ``filtering.evaluate_prefilter``,
    НЕ часть ``SourceMessage`` (Phase 4: исходное сообщение не меняется, решение
    префильтра — факт об ОБРАБОТКЕ, как и ``status``/``attempts``). ``None`` у
    строк, ещё не дошедших до ``processing``, и у всех строк до этой миграции.

    ``analysis_attempts``/``analysis_error_code``/``analysis_result``/
    ``analyzed_at`` (``migrations/008_analysis_claim_status.sql``) — СВОЙ,
    отдельный от ``attempts``/``error_code`` счётчик и аудит для
    analysis-воркера (Phase 5): ingestion-retry (claim ``received ->
    processing``) и analysis-retry (claim ``pending_analysis -> analyzing``)
    — два независимых конвейера над одной строкой, каждый со своими
    попытками и своим terminal-статусом (требование задачи «не смешивать»).
    ``analysis_result`` — JSON провалидированного ``AnalysisResponse``,
    пишется один раз при переходе в ``analysis_completed``.
    ``analysis_error_detail`` (``migrations/014_...``, ADR-0013) — `str(exc)`
    для audited `N8n*Error`, `None` для непредвиденных исключений (политика
    `SECURITY.md §5` для тех не меняется).

    ``candidate_id``/``candidate_index_attempts``/``candidate_index_error_code``/
    ``candidate_index_conflict_ids``/``candidate_indexed_at``
    (``migrations/010_candidate_index_claim_status.sql``) — ТРЕТИЙ независимый
    конвейер над той же строкой (Candidate Index, поверх уже разрешённого
    ``analysis_completed``): claim ``analysis_completed -> indexing_candidate``,
    свои попытки/код ошибки, ``candidate_id`` заполняется один раз при успехе,
    успех уводит строку на ``candidate_indexed`` (``migrations/011_...`` —
    до неё успех оставался на ``analysis_completed``). ``candidate_index_
    conflict_ids`` — JSON-массив int PK кандидатов (не PII), с которыми
    конфликтует эта строка, только у ``identity_conflict``.

    ``report_attempts``/``report_error_code``/``report_skip_reason``/
    ``reported_at`` (``migrations/011_report_worker_claim_status.sql``) —
    ЧЕТВЁРТЫЙ независимый конвейер (Report Worker, ``services/
    report_worker.py``), поверх ``candidate_indexed``: claim ``candidate_
    indexed -> reporting``, затем один из четырёх терминальных исходов
    (``report_not_eligible``/``report_suppressed``/``report_pending``/
    ``report_sent``). ``report_attempts``/``report_error_code`` — только для
    НЕПРЕДВИДЕННЫХ сбоев ДО вызова ``ReportDeliveryService.deliver`` (сбой
    внутри/после — терминальный ``report_pending``, без retry, `sent_reports`
    остаётся источником истины). ``report_skip_reason`` — безопасная константа
    причины (`NOT_A_CANDIDATE`/`LOW_CANDIDATE_CONFIDENCE`/`NO_ELIGIBLE_VACANCY`),
    только у ``report_not_eligible``.
    """

    id: int
    source_id: str
    chat_id: int
    message_id: int
    status: str
    published_at: str | None
    original_text: str | None
    attempts: int
    error_code: str | None
    author_telegram_user_id: int | None
    author_username: str | None
    author_display_name: str | None
    url: str | None
    has_attachment: bool
    prefilter_decision: str | None
    prefilter_signals: list[str] | None
    analysis_attempts: int
    analysis_error_code: str | None
    analysis_error_detail: str | None
    analysis_result: str | None
    analyzed_at: str | None
    candidate_id: int | None
    candidate_index_attempts: int
    candidate_index_error_code: str | None
    candidate_index_conflict_ids: list[int] | None
    candidate_indexed_at: str | None
    report_attempts: int
    report_error_code: str | None
    report_skip_reason: str | None
    reported_at: str | None


@dataclass(frozen=True, slots=True)
class IdentityConflictRow:
    """Одна строка ``identity_conflict`` для ручного разбора (requirement
    задачи «выборка identity_conflict для будущего ручного разрешения»).

    Намеренно НЕ ``StoredMessage`` целиком: только то, что оператору
    действительно нужно и безопасно видеть — координаты сообщения (не PII) и
    аудит конфликта. Ни текста, ни username/email/display_name здесь нет.
    """

    id: int
    chat_id: int
    message_id: int
    error_code: str | None
    conflict_candidate_ids: list[int] | None
    candidate_indexed_at: str | None


@dataclass(frozen=True, slots=True)
class DryRunReportRow:
    """Одна строка ``report_dry_run`` для ручного просмотра/`requeue_dry_run`
    (`migrations/012_...`, `scripts/dry_run_recovery.py`).

    Намеренно НЕ ``StoredMessage`` целиком — те же безопасные поля, что
    ``IdentityConflictRow``: координаты сообщения (не PII) и когда решилось.
    """

    id: int
    chat_id: int
    message_id: int
    reported_at: str | None


@dataclass(frozen=True, slots=True)
class AnalysisFailedRow:
    """Одна строка ``analysis_failed`` для ручного просмотра/`requeue_analysis_failed`
    (`migrations/014_...`, `scripts/analysis_failed_recovery.py`, ADR-0013).

    В отличие от ``DryRunReportRow`` включает `error_code`/`error_detail` —
    оператору нужно увидеть причину сбоя ПЕРЕД решением requeue-ить (в отличие
    от dry-run, где содержательного решения по самой строке принимать не
    нужно, только «отправить по-настоящему или нет»). Оба поля уже безопасны
    для отображения (ADR-0013: `error_detail` — санитизированный `str(exc)`
    для audited `N8n*Error`, либо `None`).
    """

    id: int
    chat_id: int
    message_id: int
    error_code: str | None
    error_detail: str | None
    analysis_attempts: int
    analyzed_at: str | None


@dataclass(frozen=True, slots=True)
class NewCandidate:
    """Поля для вставки в ``candidates``. Профиль (roles_json и т.п.) заполнит
    анализ Phase 5-6; здесь — только identity, статус и code-вычисляемые метрики."""

    telegram_user_id: int | None = None
    telegram_username: str | None = None
    name: str | None = None
    status: str = "probable_candidate"
    profile_quality_score: int | None = None
    candidate_confidence: float | None = None


@dataclass(frozen=True, slots=True)
class StoredCandidate:
    """Подмножество ``candidates`` для чтения."""

    id: int
    telegram_user_id: int | None
    telegram_username: str | None
    name: str | None
    status: str
    profile_quality_score: int | None
    candidate_confidence: float | None
    first_seen_at: str
    last_seen_at: str


@dataclass(frozen=True, slots=True)
class NewIdentifier:
    """Идентификатор кандидата для дедупа (``kind`` ограничен CHECK в схеме)."""

    kind: str
    value: str
    confidence: float = 1.0


@dataclass(frozen=True, slots=True)
class StoredReport:
    """Одна строка (одна ПОПЫТКА доставки) ``sent_reports`` (Phase 7.3: append-only
    история, не одна строка на пару навсегда — см. докстринг класса-репозитория).

    ``status`` — ``REPORT_PENDING``/``REPORT_SENT``/``REPORT_ABANDONED``.
    ``error_code`` — класс ошибки без текста/PII (``SECURITY.md §5``). Пишется
    ``record_send_error`` (автоматически, сразу после неудачного `sender.send`,
    статус остаётся `pending` — Phase 7.4) либо ``mark_abandoned`` (оператором,
    после проверки, статус становится `abandoned` — Phase 7.3); последний
    вызов «выигрывает» строку, если оба когда-либо случались для одного `id`.
    """

    id: int
    candidate_id: int
    vacancy_id: str
    message_id: int
    fingerprint: str | None
    status: str
    telegram_message_id: int | None
    sent_at: str | None
    error_code: str | None
    claimed_at: str


@dataclass(frozen=True, slots=True)
class StoredNonce:
    """Строка ``webhook_nonces`` для чтения (диагностика/тесты)."""

    nonce: str
    created_at: str


def _to_source(row: sqlite3.Row) -> StoredSource:
    return StoredSource(
        id=str(row[0]),
        name=str(row[1]),
        chat_id=int(row[2]),
        category=None if row[3] is None else str(row[3]),
        enabled=bool(row[4]),
        created_at=str(row[5]),
    )


def _parse_prefilter_signals(raw: object) -> list[str] | None:
    """Десериализует ``prefilter_signals`` (JSON-массив тегов, без PII).

    Строки в ``processed_messages`` пишет только этот файл (``json.dumps`` в
    ``mark_processing_succeeded``), поэтому битый JSON не ожидается — но чтение
    не должно падать на неожиданном содержимом внешней колонки: ``None``, а не
    исключение, симметрично остальным ``_to_message``-полям.
    """
    if raw is None:
        return None
    try:
        parsed = json.loads(str(raw))
    except ValueError:
        return None
    if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
        return None
    return parsed


def _parse_conflict_ids(raw: object) -> list[int] | None:
    """Десериализует ``candidate_index_conflict_ids`` (JSON-массив int PK, не PII).

    Тот же оборонительный приём, что ``_parse_prefilter_signals``: пишет
    только этот файл, битый JSON не ожидается, но чтение не падает на
    неожиданном содержимом колонки.
    """
    if raw is None:
        return None
    try:
        parsed = json.loads(str(raw))
    except ValueError:
        return None
    if not isinstance(parsed, list) or not all(isinstance(item, int) for item in parsed):
        return None
    return parsed


# Столбцы `StoredMessage`/`_to_message`, в этом самом порядке (индексы 0-24).
# Один список на все запросы, читающие полную строку (`get_by_key`/
# `list_retryable`/`list_analysis_retryable`/`list_candidate_index_retryable`)
# — раньше (до Phase 5) он был продублирован в первых двух местах; при
# добавлении analysis_*/candidate_index_* колонок дублирование выросло бы
# дальше, и рассинхронизация списка с `_to_message` перестала бы падать явно
# (просто молча сдвинула бы индексы) — вынесено в константу, чтобы копии не
# могли разойтись.
_MESSAGE_COLUMNS = (
    "id, source_id, chat_id, message_id, status, published_at, "
    "original_text, attempts, error_code, "
    "author_telegram_user_id, author_username, author_display_name, "
    "url, has_attachment, prefilter_decision, prefilter_signals, "
    "analysis_attempts, analysis_error_code, analysis_error_detail, "
    "analysis_result, analyzed_at, "
    "candidate_id, candidate_index_attempts, candidate_index_error_code, "
    "candidate_index_conflict_ids, candidate_indexed_at, "
    "report_attempts, report_error_code, report_skip_reason, reported_at"
)


def _to_message(row: sqlite3.Row) -> StoredMessage:
    return StoredMessage(
        id=int(row[0]),
        source_id=str(row[1]),
        chat_id=int(row[2]),
        message_id=int(row[3]),
        status=str(row[4]),
        published_at=None if row[5] is None else str(row[5]),
        original_text=None if row[6] is None else str(row[6]),
        attempts=int(row[7]),
        error_code=None if row[8] is None else str(row[8]),
        author_telegram_user_id=None if row[9] is None else int(row[9]),
        author_username=None if row[10] is None else str(row[10]),
        author_display_name=None if row[11] is None else str(row[11]),
        url=None if row[12] is None else str(row[12]),
        has_attachment=bool(row[13]),
        prefilter_decision=None if row[14] is None else str(row[14]),
        prefilter_signals=_parse_prefilter_signals(row[15]),
        analysis_attempts=int(row[16]),
        analysis_error_code=None if row[17] is None else str(row[17]),
        analysis_error_detail=None if row[18] is None else str(row[18]),
        analysis_result=None if row[19] is None else str(row[19]),
        analyzed_at=None if row[20] is None else str(row[20]),
        candidate_id=None if row[21] is None else int(row[21]),
        candidate_index_attempts=int(row[22]),
        candidate_index_error_code=None if row[23] is None else str(row[23]),
        candidate_index_conflict_ids=_parse_conflict_ids(row[24]),
        candidate_indexed_at=None if row[25] is None else str(row[25]),
        report_attempts=int(row[26]),
        report_error_code=None if row[27] is None else str(row[27]),
        report_skip_reason=None if row[28] is None else str(row[28]),
        reported_at=None if row[29] is None else str(row[29]),
    )


def to_source_message(stored: StoredMessage) -> SourceMessage | None:
    """Единственная точка преобразования DB-row → ``SourceMessage`` (требование 4).

    И ``services/ingestion.py::retry_received_messages``, и любой будущий
    читатель ``processed_messages`` (Phase 4+ retry/переобработка) обязаны
    восстанавливать сообщение через эту функцию, а не изобретать свою — иначе
    свежая доставка (объект, который `ProcessedMessageRepository.record`
    сохранил как есть) и восстановленный из БД объект могут разойтись по
    формату при следующем изменении схемы. Симметрична `record`: те же поля,
    что пишутся при вставке (``author_*``/``url``/``has_attachment``,
    ``migrations/005_...``, ``006_...``), читаются обратно здесь.

    ``None`` — если ``original_text``/``published_at`` уже недоступны
    (retention, G-06, чистит содержимое, но не строку — и не трогает
    ``received``/``processing``, см. ``MessageRetentionRepository.purge_content``):
    такую строку повторно не обработать, восстанавливать нечего.
    """
    if stored.original_text is None or stored.published_at is None:
        return None
    try:
        return SourceMessage(
            source_id=stored.source_id,
            chat_id=stored.chat_id,
            message_id=stored.message_id,
            text=stored.original_text,
            published_at=datetime.fromisoformat(stored.published_at),
            url=stored.url,
            has_attachment=stored.has_attachment,
            author=AuthorMetadata(
                telegram_user_id=stored.author_telegram_user_id,
                username=stored.author_username,
                display_name=stored.author_display_name,
            ),
        )
    except ValueError:
        return None


_CANDIDATE_COLUMNS = (
    "id, telegram_user_id, telegram_username, name, status, "
    "profile_quality_score, candidate_confidence, first_seen_at, last_seen_at"
)


def _to_candidate(row: sqlite3.Row) -> StoredCandidate:
    return StoredCandidate(
        id=int(row[0]),
        telegram_user_id=None if row[1] is None else int(row[1]),
        telegram_username=None if row[2] is None else str(row[2]),
        name=None if row[3] is None else str(row[3]),
        status=str(row[4]),
        profile_quality_score=None if row[5] is None else int(row[5]),
        candidate_confidence=None if row[6] is None else float(row[6]),
        first_seen_at=str(row[7]),
        last_seen_at=str(row[8]),
    )


_REPORT_COLUMNS = (
    "id, candidate_id, vacancy_id, message_id, fingerprint, status, "
    "telegram_message_id, sent_at, error_code, claimed_at"
)


def _to_report(row: sqlite3.Row) -> StoredReport:
    return StoredReport(
        id=int(row[0]),
        candidate_id=int(row[1]),
        vacancy_id=str(row[2]),
        message_id=int(row[3]),
        fingerprint=None if row[4] is None else str(row[4]),
        status=str(row[5]),
        telegram_message_id=None if row[6] is None else int(row[6]),
        sent_at=None if row[7] is None else str(row[7]),
        error_code=None if row[8] is None else str(row[8]),
        claimed_at=str(row[9]),
    )


def _to_nonce(row: sqlite3.Row) -> StoredNonce:
    return StoredNonce(nonce=str(row[0]), created_at=str(row[1]))


def _to_identity_conflict(row: sqlite3.Row) -> IdentityConflictRow:
    return IdentityConflictRow(
        id=int(row[0]),
        chat_id=int(row[1]),
        message_id=int(row[2]),
        error_code=None if row[3] is None else str(row[3]),
        conflict_candidate_ids=_parse_conflict_ids(row[4]),
        candidate_indexed_at=None if row[5] is None else str(row[5]),
    )


def _to_dry_run_report(row: sqlite3.Row) -> DryRunReportRow:
    return DryRunReportRow(
        id=int(row[0]),
        chat_id=int(row[1]),
        message_id=int(row[2]),
        reported_at=None if row[3] is None else str(row[3]),
    )


def _to_analysis_failed_row(row: sqlite3.Row) -> AnalysisFailedRow:
    return AnalysisFailedRow(
        id=int(row[0]),
        chat_id=int(row[1]),
        message_id=int(row[2]),
        error_code=None if row[3] is None else str(row[3]),
        error_detail=None if row[4] is None else str(row[4]),
        analysis_attempts=int(row[5]),
        analyzed_at=None if row[6] is None else str(row[6]),
    )


def _require_rowid(cursor: aiosqlite.Cursor) -> int:
    """rowid только что вставленной строки. ``None`` невозможен для наших INSERT
    (у всех таблиц ``INTEGER PRIMARY KEY AUTOINCREMENT``), но сузим тип для mypy."""
    rowid = cursor.lastrowid
    if rowid is None:  # pragma: no cover
        raise RuntimeError("INSERT не вернул rowid")
    return rowid


# --- репозитории (не коммитят; границу задаёт UnitOfWork) ---------------------


class SourceRepository:
    """Зеркалит источники из ``sources.yaml`` в базу — для FK и статистики."""

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._conn = conn

    async def upsert(self, source: SourceConfig) -> None:
        """Готовит вставку/обновление источника по ``id`` (без COMMIT)."""
        await self._conn.execute(
            "INSERT INTO sources (id, name, chat_id, category, enabled) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET "
            "name = excluded.name, chat_id = excluded.chat_id, "
            "category = excluded.category, enabled = excluded.enabled",
            (
                source.id,
                source.name,
                source.telegram_chat_id,
                source.category,
                int(source.enabled),
            ),
        )

    async def get(self, source_id: str) -> StoredSource | None:
        cur = await self._conn.execute(
            "SELECT id, name, chat_id, category, enabled, created_at "
            "FROM sources WHERE id = ?",
            (source_id,),
        )
        row = await cur.fetchone()
        return None if row is None else _to_source(row)

    async def list_enabled(self) -> list[StoredSource]:
        cur = await self._conn.execute(
            "SELECT id, name, chat_id, category, enabled, created_at "
            "FROM sources WHERE enabled = 1 ORDER BY id"
        )
        rows = await cur.fetchall()
        return [_to_source(row) for row in rows]


class SourceCursorRepository:
    """Курсор «что видели»: монотонно вперёд, никогда назад (G-05)."""

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._conn = conn

    async def get(self, source_id: str) -> int:
        """Последний виденный ``message_id``; 0, если источник ещё не виден."""
        cur = await self._conn.execute(
            "SELECT last_seen_message_id FROM source_cursors WHERE source_id = ?",
            (source_id,),
        )
        row = await cur.fetchone()
        return 0 if row is None else int(row[0])

    async def advance(self, source_id: str, message_id: int) -> int:
        """Готовит сдвиг курсора вперёд до ``message_id`` (без COMMIT) и
        возвращает его значение в текущей транзакции.

        Назад не двигает: ``WHERE excluded > текущего`` гасит откат курсора, а
        ``updated_at`` меняется только при реальном сдвиге. Требует существующего
        источника (FK).
        """
        await self._conn.execute(
            "INSERT INTO source_cursors (source_id, last_seen_message_id) "
            "VALUES (?, ?) "
            "ON CONFLICT(source_id) DO UPDATE SET "
            "last_seen_message_id = excluded.last_seen_message_id, "
            "updated_at = datetime('now') "
            "WHERE excluded.last_seen_message_id > source_cursors.last_seen_message_id",
            (source_id, message_id),
        )
        return await self.get(source_id)


class ProcessedMessageRepository:
    """Идемпотентный журнал обработки. Ключ ``(chat_id, message_id)`` — ``UNIQUE``."""

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._conn = conn

    async def record(self, message: SourceMessage, *, status: str = "received") -> int | None:
        """Готовит вставку нового сообщения; ``None`` — если это дубль (без COMMIT).

        Дедуп опирается на ``UNIQUE(chat_id, message_id)`` и ``INSERT ... ON
        CONFLICT DO NOTHING`` без предварительного ``SELECT``: строка либо
        появляется, либо уже была (повторного платного анализа не будет, G-06).
        ``id`` действителен в рамках транзакции; наружу уходит после COMMIT UnitOfWork
        (инвариант №1). Требует существующего источника (FK).

        ``author_*`` — минимальный ``AuthorMetadata`` (``migrations/005_...``),
        те же три публичных поля, что уже нормализует ``telegram/normalize.py``:
        нужен, чтобы retry/перезапуск мог восстановить сообщение с автором, а
        не подставлять пустого. ``url``/``has_attachment``
        (``migrations/006_...``) — последние два поля ``SourceMessage``,
        необходимые для полного восстановления; ``url`` — уже нормализованная
        ссылка (``telegram/telethon_client.py::_build_url``), не сырой объект
        Telethon (требование 5).
        """
        cur = await self._conn.execute(
            "INSERT INTO processed_messages "
            "(source_id, chat_id, message_id, original_text, published_at, status, "
            "author_telegram_user_id, author_username, author_display_name, "
            "url, has_attachment) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(chat_id, message_id) DO NOTHING",
            (
                message.source_id,
                message.chat_id,
                message.message_id,
                message.text,
                message.published_at.isoformat(),
                status,
                message.author.telegram_user_id,
                message.author.username,
                message.author.display_name,
                message.url,
                int(message.has_attachment),
            ),
        )
        return cur.lastrowid if cur.rowcount == 1 else None

    async def get_by_key(self, chat_id: int, message_id: int) -> StoredMessage | None:
        cur = await self._conn.execute(
            f"SELECT {_MESSAGE_COLUMNS} "  # noqa: S608 -- константа, не пользовательский ввод
            "FROM processed_messages WHERE chat_id = ? AND message_id = ?",
            (chat_id, message_id),
        )
        row = await cur.fetchone()
        return None if row is None else _to_message(row)

    async def claim_for_processing(self, row_id: int) -> bool:
        """Атомарно захватывает строку для попытки downstream: ``received`` → ``processing``.

        ``True`` — claim получен, эта попытка теперь единственный владелец
        строки. ``False`` — строка уже не в ``received`` (в работе у другого
        воркера, либо уже разрешена) — вызывающий обязан пропустить её без
        вызова downstream (требование 4: исключить одновременную повторную
        передачу одного сообщения). Атомарность даёт ``WHERE status =
        'received'`` в самом UPDATE — без предварительного ``SELECT``, как и
        остальной dedup в этом файле.
        """
        cur = await self._conn.execute(
            "UPDATE processed_messages SET status = 'processing' "
            "WHERE id = ? AND status = 'received'",
            (row_id,),
        )
        return cur.rowcount == 1

    async def mark_processing_succeeded(
        self,
        row_id: int,
        *,
        status: str = "pending_analysis",
        prefilter_decision: str | None = None,
        prefilter_signals: Sequence[str] | None = None,
    ) -> None:
        """``processing`` → ``status`` (по умолчанию ``pending_analysis``) + ``processed_at``.

        Вызывать только после успешного ``claim_for_processing`` для этой же
        строки — ``WHERE status = 'processing'`` делает вызов без активного
        claim безопасным no-op, а не порчей чужого состояния.

        Обобщено в Phase 4: раньше единственным исходом успешного downstream
        был ``pending_analysis`` (заглушка Phase 3 ничего не решала). Теперь
        решение — за самим downstream (``services/prefilter_downstream.py``):
        ``status`` может быть и ``prefilter_rejected`` (терминальный статус
        фильтрации, уже был в CHECK ``001_initial.sql``). ``prefilter_decision``/
        ``prefilter_signals`` — аудит (``migrations/007_...``): ``None``, если
        downstream их не передал (совместимо с любым downstream, которому
        нечего аудировать — сигналы пишутся ровно один раз, в тот же атомарный
        ``UPDATE``, что и статус, а не отдельной операцией).
        """
        signals_json = (
            None if prefilter_signals is None
            else json.dumps(list(prefilter_signals), ensure_ascii=False)
        )
        await self._conn.execute(
            "UPDATE processed_messages "
            "SET status = ?, processed_at = datetime('now'), "
            "prefilter_decision = ?, prefilter_signals = ? "
            "WHERE id = ? AND status = 'processing'",
            (status, prefilter_decision, signals_json, row_id),
        )

    async def mark_processing_failed(
        self, row_id: int, *, error_code: str, max_attempts: int
    ) -> None:
        """``processing`` → ``received`` (снова доступна для повтора) либо
        ``ingestion_failed`` (терминально, попытки исчерпаны), ``attempts`` + 1.

        Оба исхода — один атомарный ``UPDATE`` (``CASE`` в ``SET``): нет окна,
        где ``attempts`` уже ``>= max_attempts``, а статус ещё ``received`` —
        исчерпанная строка никогда не остаётся видна под видом «ещё
        доступной» (требование 5). ``error_code`` — класс исключения без
        текста/PII (`SECURITY.md §5`), не текст исключения: он может
        содержать данные сообщения.
        """
        await self._conn.execute(
            "UPDATE processed_messages "
            "SET status = CASE WHEN attempts + 1 >= ? THEN 'ingestion_failed' ELSE 'received' END, "
            "attempts = attempts + 1, error_code = ? "
            "WHERE id = ? AND status = 'processing'",
            (max_attempts, error_code, row_id),
        )

    async def recover_interrupted(self, *, max_attempts: int, error_code: str) -> int:
        """Восстанавливает ``processing``-строки, оставшиеся от прерванного процесса.

        Вызывать один раз при старте writer'а. Single-writer (ADR-0004): к
        моменту старта ничто не может держать активный claim — единственный
        источник ``processing``-строк это предыдущий процесс (упавший или
        остановленный посреди попытки), которого уже нет. Поэтому безопасен
        один детерминированный сброс при старте, а не lease с произвольным
        timeout (требование 3): нет способа отличить «зависший» claim от
        «ещё идущего», кроме факта, что процесс только что запустился.

        Тот же переход и та же атомарность, что в ``mark_processing_failed``
        (``CASE`` в одном ``UPDATE``, без id — сразу для всех таких строк):
        исчерпанные попытки уходят в ``ingestion_failed``, а не зависают в
        ``received`` (требование 5). Возвращает число восстановленных строк
        (для лога — только счётчик, без идентификаторов сообщений).
        """
        cur = await self._conn.execute(
            "UPDATE processed_messages "
            "SET status = CASE WHEN attempts + 1 >= ? THEN 'ingestion_failed' ELSE 'received' END, "
            "attempts = attempts + 1, error_code = ? "
            "WHERE status = 'processing'",
            (max_attempts, error_code),
        )
        return cur.rowcount

    async def list_retryable(self, *, max_attempts: int, limit: int = 100) -> list[StoredMessage]:
        """Строки ``received`` с запасом попыток, старые сначала (индекс ``idx_processed_status``).

        ``attempts < max_attempts`` в WHERE — оборона в глубину: после
        добавления атомарного перехода в ``ingestion_failed`` (см.
        ``mark_processing_failed``/``recover_interrupted``) строка ``received``
        с исчерпанными попытками в норме не должна существовать, но фильтр не
        удаляем — он ничего не стоит и не полагается вслепую на то, что
        единственный путь в ``received`` — через эти два метода.
        """
        cur = await self._conn.execute(
            f"SELECT {_MESSAGE_COLUMNS} "  # noqa: S608 -- константа, не пользовательский ввод
            "FROM processed_messages WHERE status = 'received' AND attempts < ? "
            "ORDER BY created_at LIMIT ?",
            (max_attempts, limit),
        )
        rows = await cur.fetchall()
        return [_to_message(row) for row in rows]

    # --- Analysis-конвейер (Phase 5): claim `pending_analysis` -> `analyzing`,
    # СВОИ attempts/error_code, полностью независимые от ingestion выше. -----

    async def claim_for_analysis(self, row_id: int) -> bool:
        """Атомарно захватывает строку для анализа: ``pending_analysis`` → ``analyzing``.

        Симметрично ``claim_for_processing``, но другая пара статусов и не
        затрагивает ``attempts``/``error_code`` (те принадлежат ingestion-
        конвейеру, требование задачи «не смешивать»). ``True`` — claim
        получен; ``False`` — строка уже не в ``pending_analysis`` (в работе у
        другого воркера, либо уже разрешена, либо ещё не прошла ingestion) —
        вызывающий обязан пропустить её без вызова `N8nAnalysisClient`.
        """
        cur = await self._conn.execute(
            "UPDATE processed_messages SET status = 'analyzing' "
            "WHERE id = ? AND status = 'pending_analysis'",
            (row_id,),
        )
        return cur.rowcount == 1

    async def mark_analysis_succeeded(self, row_id: int, *, analysis_result_json: str) -> None:
        """``analyzing`` → ``analysis_completed`` + сохранённый `AnalysisResponse`.

        ``analysis_result_json`` обязан быть JSON уже провалидированного
        (`integrations.n8n_client.N8nAnalysisClient.analyze`) и проверенного
        на принадлежность ``vacancy_id`` отправленному набору ответа —
        репозиторий этого не проверяет и не обязан (граница валидации —
        `services/`, PROJECT_RULES §4). ``WHERE status = 'analyzing'`` делает
        вызов без активного claim безопасным no-op.
        """
        await self._conn.execute(
            "UPDATE processed_messages "
            "SET status = 'analysis_completed', analysis_result = ?, "
            "analyzed_at = datetime('now') "
            "WHERE id = ? AND status = 'analyzing'",
            (analysis_result_json, row_id),
        )

    async def mark_analysis_failed(
        self, row_id: int, *, error_code: str, error_detail: str | None = None
    ) -> None:
        """``analyzing`` → ``analysis_failed`` немедленно (терминально, без повтора).

        Для окончательно невалидного ответа модели после предусмотренного
        внутреннего повтора (`N8nResponseError`) или ответа с ``vacancy_id``
        вне отправленного набора: `N8nAnalysisClient` (и повтор внутри него)
        уже исчерпаны или неприменимы — дальнейшие попытки не изменят исход
        (`PROJECT_LOGIC §19.4`: «после повторной ошибки сохранить статус
        analysis_failed»), поэтому здесь нет альтернативы ``pending_analysis``
        как в ``mark_analysis_retry_or_failed``. ``analysis_attempts``
        всё равно инкрементируется — для аудита, не для решения о повторе.

        ``error_detail`` — `str(exc)` для audited `N8n*Error` (ADR-0013,
        `migrations/014_...`); `None` для непредвиденных исключений, где
        `SECURITY.md §5` продолжает требовать только класс.
        """
        await self._conn.execute(
            "UPDATE processed_messages "
            "SET status = 'analysis_failed', analysis_attempts = analysis_attempts + 1, "
            "analysis_error_code = ?, analysis_error_detail = ?, analyzed_at = datetime('now') "
            "WHERE id = ? AND status = 'analyzing'",
            (error_code, error_detail, row_id),
        )

    async def mark_analysis_retry_or_failed(
        self,
        row_id: int,
        *,
        error_code: str,
        max_attempts: int,
        error_detail: str | None = None,
    ) -> None:
        """``analyzing`` → ``pending_analysis`` (ещё есть попытки) либо
        ``analysis_failed`` (терминально, исчерпаны), ``analysis_attempts`` + 1.

        Для временных отказов: недоступность n8n (`N8nConnectionError`) и
        исчерпанные upstream-повторы самого клиента (`N8nUpstreamError`) —
        оба «возвращай в очередь согласно существующей политике» (требование
        задачи), тем же приёмом, что ``mark_processing_failed`` (``CASE`` в
        одном атомарном ``UPDATE``, нет окна с исчерпанными попытками под
        видом «ещё доступной»), но на СВОИХ колонках.

        ``error_detail`` — см. ``mark_analysis_failed`` (ADR-0013).
        """
        await self._conn.execute(
            "UPDATE processed_messages "
            "SET status = CASE WHEN analysis_attempts + 1 >= ? "
            "THEN 'analysis_failed' ELSE 'pending_analysis' END, "
            "analysis_attempts = analysis_attempts + 1, analysis_error_code = ?, "
            "analysis_error_detail = ? "
            "WHERE id = ? AND status = 'analyzing'",
            (max_attempts, error_code, error_detail, row_id),
        )

    async def recover_interrupted_analysis(self, *, max_attempts: int, error_code: str) -> int:
        """Восстанавливает ``analyzing``-строки, оставшиеся от прерванного процесса.

        Симметрично ``recover_interrupted``, но для analysis-конвейера и его
        собственных ``analysis_attempts``/``analysis_error_code``. Вызывать
        один раз при старте воркера, до первого прохода
        ``list_analysis_retryable`` — тот же аргумент безопасности без
        lease-timeout: single writer (ADR-0004) гарантирует, что на момент
        старта нового процесса ни один claim ``analyzing`` не может быть
        активным.
        """
        cur = await self._conn.execute(
            "UPDATE processed_messages "
            "SET status = CASE WHEN analysis_attempts + 1 >= ? "
            "THEN 'analysis_failed' ELSE 'pending_analysis' END, "
            "analysis_attempts = analysis_attempts + 1, analysis_error_code = ? "
            "WHERE status = 'analyzing'",
            (max_attempts, error_code),
        )
        return cur.rowcount

    async def mark_analysis_rate_limited(self, row_id: int) -> None:
        """``analyzing`` → ``pending_analysis`` (откат claim'а, без инкремента).

        `AnalysisPipeline.attempt_analysis` (``services/analysis_worker.py``)
        вызывает это ПОСЛЕ успешного ``claim_for_analysis``, но ПЕРЕД вызовом
        ``handler`` (а значит, до HTTP-вызова n8n/DeepSeek), если `AnalysisRate
        LimitRepository` отклонил попытку — дневной или часовой-на-источник
        лимит исчерпан (`migrations/013_analysis_rate_limits.sql`,
        `docs/COST_MODEL.md §6`). В отличие от ``mark_analysis_retry_or_failed``
        НЕ трогает ``analysis_attempts``/``analysis_error_code`` — это не
        ошибка анализа и не попытка, которая была предпринята и не удалась,
        а сознательная отсрочка ДО того, как что-либо было отправлено. Строка
        снова становится видна ``list_analysis_retryable`` на следующем
        проходе, когда окно счётчика сбросится — требование «лимит не теряет
        сообщения» дословно (`docs/COST_MODEL.md §6`).
        """
        await self._conn.execute(
            "UPDATE processed_messages SET status = 'pending_analysis' "
            "WHERE id = ? AND status = 'analyzing'",
            (row_id,),
        )

    async def list_analysis_retryable(
        self, *, max_attempts: int, limit: int = 100
    ) -> list[StoredMessage]:
        """Строки ``pending_analysis`` с запасом попыток, СПРАВЕДЛИВО по
        источникам (ADR-0014), старые сначала В ПРЕДЕЛАХ каждого источника.

        До ADR-0014 сортировка была чистым ``ORDER BY created_at`` —
        глобальный FIFO без учёта ``source_id``. Часовой лимит на источник
        (``AnalysisPipeline._consume_rate_limit``,
        ``MAX_ANALYSES_PER_SOURCE_PER_HOUR``) защищает бюджет ИСПОЛНЕНИЯ (не
        даёт один источник анализировать сверх лимита), но не защищает саму
        ВЫБОРКУ: источник с большим бэклогом старых строк — например, после
        ручного requeue исторических ``analysis_failed``
        (``scripts/analysis_failed_recovery.py``) — глобально самый старый,
        поэтому монополизировал бы все ``limit`` слотов каждый тик, пока сам
        не иссякнет; сообщения ДРУГИХ источников не просто не анализировались
        бы — они даже не попадали бы в батч, чтобы быть отклонёнными
        rate-limit'ом (тот же класс инцидента, что 2026-08-04, но на уровне
        analysis, не ingestion — см. ``services/ingestion.py::seed_cursor``,
        `docs/COST_MODEL.md §6`).

        Решение: ``ROW_NUMBER() OVER (PARTITION BY source_id ORDER BY
        created_at)`` даёт каждой строке ранг «N-я по старшинству СВОЕГО
        источника», финальная сортировка — ``(source_rank, created_at)``.
        Результат: сначала берутся самые старые строки ВСЕХ источников (ранг
        1 у каждого), затем вторые по старшинству у всех, и так далее —
        источник с большим бэклогом получает не больше одного слота в батче
        на каждый слот, доступный остальным источникам за тот же проход, а
        не все свободные слоты подряд. С единственным активным источником
        вырождается в прежний чистый FIFO (ранги 1..N совпадают с порядком
        ``created_at``) — поведение при типичном сегодняшнем профиле нагрузки
        (мало источников с одновременным бэклогом) не меняется на практике.

        ``idx_processed_pending_analysis_source (source_id, created_at)
        WHERE status = 'pending_analysis'`` (``migrations/015_...``) — тот же
        приём, что ``idx_processed_candidate_index_pending``: покрывает и
        ``WHERE``, и порядок, нужный оконной функции, без отдельной
        сортировки на каждый тик. ``idx_processed_status (status,
        created_at)`` (использовался до ADR-0014) для ЭТОГО запроса больше не
        подходит — он не группирует по ``source_id``.

        ``analysis_attempts < max_attempts`` — та же оборона в глубину, что
        в ``list_retryable``.
        """
        cur = await self._conn.execute(
            f"SELECT {_MESSAGE_COLUMNS} FROM ("  # noqa: S608 -- константа, не пользовательский ввод
            f"  SELECT {_MESSAGE_COLUMNS}, created_at, "
            "          ROW_NUMBER() OVER ("
            "              PARTITION BY source_id ORDER BY created_at"
            "          ) AS source_rank "
            "   FROM processed_messages "
            "   WHERE status = 'pending_analysis' AND analysis_attempts < ?"
            ") ORDER BY source_rank, created_at LIMIT ?",
            (max_attempts, limit),
        )
        rows = await cur.fetchall()
        return [_to_message(row) for row in rows]

    # --- Candidate Index-конвейер: claim `analysis_completed` ->
    # `indexing_candidate`, СВОИ attempts/error_code, независимые от analysis
    # и ingestion выше (`migrations/010_candidate_index_claim_status.sql`). --

    async def list_candidate_index_retryable(self, *, limit: int = 100) -> list[StoredMessage]:
        """Строки ``analysis_completed``, ещё не рассмотренные Candidate Index
        (``candidate_indexed_at IS NULL``), старые сначала.

        Единственное условие отбора — ``candidate_indexed_at IS NULL``, БЕЗ
        порога ``candidate_confidence``: порог живёт в ``AnalysisResponse``
        (JSON внутри ``analysis_result``), не в отдельной колонке — решение
        «ниже порога, не индексировать» принимает вызывающий код
        (``services/candidate_index_worker.py``), читая уже полученную строку,
        а не эта выборка. ``candidate_indexed_at IS NULL`` — общий маркер
        «ещё не рассмотрена ЛИБО рассмотрена и сознательно пропущена» (см.
        ``migrations/010_...`` докстринг: без этого разделения строки ниже
        порога пересканировались бы каждый тик навсегда и вытесняли бы из
        LIMIT-порции реально подходящие новые строки).
        """
        cur = await self._conn.execute(
            f"SELECT {_MESSAGE_COLUMNS} "  # noqa: S608 -- константа, не пользовательский ввод
            "FROM processed_messages WHERE status = 'analysis_completed' "
            "AND candidate_indexed_at IS NULL "
            "ORDER BY created_at LIMIT ?",
            (limit,),
        )
        rows = await cur.fetchall()
        return [_to_message(row) for row in rows]

    async def claim_for_candidate_indexing(self, row_id: int) -> bool:
        """Атомарно захватывает строку для Candidate Index: ``analysis_completed``
        → ``indexing_candidate``.

        Симметрично ``claim_for_analysis``. Нужен только на время самого
        вызова ``CandidateIndexService.upsert`` (единственная точка с ``await``
        между чтением и записью решения по этой строке) — решение «ниже
        порога, пропустить» не требует claim вовсе (см.
        ``mark_candidate_below_threshold``, один атомарный ``UPDATE`` без
        промежуточного состояния). ``True`` — claim получен; ``False`` —
        строка уже не в ``analysis_completed`` с пустым ``candidate_indexed_at``
        (в работе у другого воркера, либо уже рассмотрена) — вызывающий обязан
        пропустить её без вызова ``upsert``.
        """
        cur = await self._conn.execute(
            "UPDATE processed_messages SET status = 'indexing_candidate' "
            "WHERE id = ? AND status = 'analysis_completed' AND candidate_indexed_at IS NULL",
            (row_id,),
        )
        return cur.rowcount == 1

    async def mark_candidate_below_threshold(self, row_id: int, *, now: datetime) -> None:
        """Сознательный пропуск: ``candidate_confidence`` ниже порога
        Candidate Index (``PROJECT_LOGIC §9.3``) либо ``message_class`` не
        ``candidate`` — статус НЕ меняется (строка остаётся
        ``analysis_completed``), только проставляется ``candidate_indexed_at``,
        чтобы строка больше не попадала в ``list_candidate_index_retryable``
        (см. докстринг миграции 010 — иначе голодание очереди). Ни кандидат,
        ни идентификатор не создаются — это НЕ вызов ``CandidateIndexService``,
        поэтому claim (``indexing_candidate``) не нужен: между проверкой
        порога и этой записью нет ``await`` на внешний вызов.
        """
        await self._conn.execute(
            "UPDATE processed_messages SET candidate_indexed_at = ? "
            "WHERE id = ? AND status = 'analysis_completed' AND candidate_indexed_at IS NULL",
            (now.isoformat(), row_id),
        )

    async def mark_candidate_indexed(
        self, row_id: int, *, candidate_id: int, now: datetime
    ) -> None:
        """``indexing_candidate`` → ``candidate_indexed`` (новый терминальный
        успех-статус, ``migrations/011_...``) + ``candidate_id``.

        До ``migrations/011_...`` успех возвращал строку на
        ``analysis_completed`` (предыдущая задача явно просила «не изобретать
        статус успеха»). Владелец пересмотрел это архитектурное решение для
        интеграции Report Worker: «после успешной индексации сообщение должно
        переходить из analysis_completed в явный статус candidate_indexed,
        чтобы оно не выбиралось повторно и не смешивалось с уже обработанными»
        — ``candidate_indexed`` теперь и есть канонический успех-статус
        Candidate Index, единственный источник для ``list_report_retryable``
        (Report Worker, ``services/report_worker.py``).

        ``WHERE status = 'indexing_candidate'`` делает вызов без активного
        claim безопасным no-op, тот же приём, что и остальные переходы этого
        файла.
        """
        await self._conn.execute(
            "UPDATE processed_messages "
            "SET status = 'candidate_indexed', candidate_id = ?, candidate_indexed_at = ? "
            "WHERE id = ? AND status = 'indexing_candidate'",
            (candidate_id, now.isoformat(), row_id),
        )

    async def mark_candidate_identity_conflict(
        self, row_id: int, *, conflict_candidate_ids: Sequence[int], now: datetime
    ) -> None:
        """``indexing_candidate`` → ``identity_conflict`` (новый терминальный
        статус, requirement задачи): ``candidate_id`` остаётся ``NULL`` —
        конфликт означает, что мы НЕ решили, к какому кандидату относится
        сообщение (requirement «конфликт никогда не разрешается автоматически»).

        ``conflict_candidate_ids`` — ``CandidateIdentityConflictError.
        candidate_ids`` (внутренние PK, НЕ PII) вызвавшего конфликт исключения,
        сохраняются как JSON-массив для будущей ручной проверки (requirement
        «выборка identity_conflict для ручного разрешения») — без них оператору
        пришлось бы искать конфликтующих кандидатов вручную по всей таблице.
        """
        await self._conn.execute(
            "UPDATE processed_messages "
            "SET status = 'identity_conflict', "
            "candidate_index_error_code = 'CandidateIdentityConflictError', "
            "candidate_index_conflict_ids = ?, "
            "candidate_index_attempts = candidate_index_attempts + 1, "
            "candidate_indexed_at = ? "
            "WHERE id = ? AND status = 'indexing_candidate'",
            (json.dumps(list(conflict_candidate_ids)), now.isoformat(), row_id),
        )

    async def mark_candidate_indexing_retry(self, row_id: int, *, error_code: str) -> None:
        """``indexing_candidate`` → ``analysis_completed`` после НЕПРЕДВИДЕННОГО
        сбоя (не порога, не типизированного конфликта — оба разрешаются с
        первой попытки без исключения) — ``candidate_indexed_at`` НЕ
        проставляется (остаётся ``NULL``), поэтому строка снова видна
        ``list_candidate_index_retryable`` на следующем проходе (requirement
        «безопасный retry»). ``candidate_index_attempts`` — аудит попытки, БЕЗ
        terminal-по-исчерпанию: Candidate Index — чисто локальная SQLite-
        операция (в отличие от analysis, платного внешнего DeepSeek-вызова),
        неограниченный безопасный retry не тратит ничего дороже CPU (см.
        докстринг миграции 010 и предложенную, но не внедрённую без
        согласования, альтернативу в PROJECT_STATE.md).
        """
        await self._conn.execute(
            "UPDATE processed_messages "
            "SET status = 'analysis_completed', "
            "candidate_index_attempts = candidate_index_attempts + 1, "
            "candidate_index_error_code = ? "
            "WHERE id = ? AND status = 'indexing_candidate'",
            (error_code, row_id),
        )

    async def recover_interrupted_candidate_indexing(self, *, error_code: str) -> int:
        """Восстанавливает ``indexing_candidate``-строки, оставшиеся от
        прерванного процесса — той же самой логикой, что
        ``mark_candidate_indexing_retry``, но для ВСЕХ таких строк сразу, без
        ``id`` (тот же приём, что ``recover_interrupted_analysis``). Вызывать
        один раз при старте воркера, до первого прохода
        ``list_candidate_index_retryable`` — single writer (ADR-0004)
        гарантирует, что на момент старта нового процесса ни один claim
        ``indexing_candidate`` не может быть активным. Возвращает число
        восстановленных строк (для лога-счётчика).
        """
        cur = await self._conn.execute(
            "UPDATE processed_messages "
            "SET status = 'analysis_completed', "
            "candidate_index_attempts = candidate_index_attempts + 1, "
            "candidate_index_error_code = ? "
            "WHERE status = 'indexing_candidate'",
            (error_code,),
        )
        return cur.rowcount

    async def list_identity_conflicts(self, *, limit: int = 100) -> list[IdentityConflictRow]:
        """Строки ``identity_conflict`` для будущего ручного разрешения
        (requirement задачи), старые сначала. Возвращает ТОЛЬКО безопасные для
        отображения поля: внутренний ``id``, координаты сообщения
        (``chat_id``/``message_id`` — не PII, нужны, чтобы оператор мог найти
        исходное сообщение в Telegram), класс ошибки и JSON конфликтующих
        ``candidate_id`` — НИКОГДА текст, username, email или другие значения
        идентификаторов (requirement «без PII в логах», тот же принцип
        применён и здесь, хотя это не лог, а выборка для интерфейса оператора).
        """
        cur = await self._conn.execute(
            "SELECT id, chat_id, message_id, candidate_index_error_code, "
            "candidate_index_conflict_ids, candidate_indexed_at "
            "FROM processed_messages WHERE status = 'identity_conflict' "
            "ORDER BY created_at LIMIT ?",
            (limit,),
        )
        rows = await cur.fetchall()
        return [_to_identity_conflict(row) for row in rows]

    # --- Report Worker-конвейер: claim `candidate_indexed` -> `reporting`,
    # СВОИ attempts/error_code, независимые от остальных трёх выше
    # (`migrations/011_report_worker_claim_status.sql`). -------------------

    async def list_report_retryable(self, *, limit: int = 100) -> list[StoredMessage]:
        """Строки ``candidate_indexed``, ещё не рассмотренные Report Worker,
        старые сначала.

        В отличие от ``list_candidate_index_retryable``, здесь НЕ нужен
        отдельный «рассмотрена и пропущена» маркер: каждый из четырёх
        терминальных исходов Report Worker (``report_not_eligible``/
        ``report_suppressed``/``report_pending``/``report_sent``) уводит
        строку с ``candidate_indexed`` на другой статус — голодания очереди
        нет по конструкции (см. докстринг ``migrations/011_...``).
        """
        cur = await self._conn.execute(
            f"SELECT {_MESSAGE_COLUMNS} "  # noqa: S608 -- константа, не пользовательский ввод
            "FROM processed_messages WHERE status = 'candidate_indexed' "
            "ORDER BY created_at LIMIT ?",
            (limit,),
        )
        rows = await cur.fetchall()
        return [_to_message(row) for row in rows]

    async def claim_for_reporting(self, row_id: int) -> bool:
        """Атомарно захватывает строку для Report Worker: ``candidate_indexed``
        → ``reporting``.

        Держится на всё время вызова ``ReportDeliveryService.deliver`` (гейт +
        claim в ``sent_reports`` + сетевой вызов n8n + ``mark_sent``) — самый
        долгий claim из всех четырёх конвейеров этого файла, ровно потому что
        включает внешний I/O. ``True`` — claim получен; ``False`` — строка уже
        не в ``candidate_indexed`` (в работе у другого вызова, либо уже
        разрешена) — вызывающий обязан пропустить её без вызова ``deliver``.
        """
        cur = await self._conn.execute(
            "UPDATE processed_messages SET status = 'reporting' "
            "WHERE id = ? AND status = 'candidate_indexed'",
            (row_id,),
        )
        return cur.rowcount == 1

    async def mark_report_not_eligible(
        self, row_id: int, *, reason: str | None, now: datetime
    ) -> None:
        """``reporting`` → ``report_not_eligible`` (терминально): гейт
        (``matching/report_decision.py::build_eligible_candidate_report``)
        решил, что отчёт строить не из чего — не кандидат, низкая
        ``candidate_confidence`` для отчёта (0.75, отдельный от порога
        Candidate Index 0.60) либо ни одна вакансия не прошла eligibility.
        ``reason`` — одна из безопасных констант ``matching.report_decision``
        (``NOT_A_CANDIDATE``/``LOW_CANDIDATE_CONFIDENCE``/``NO_ELIGIBLE_VACANCY``),
        не текст и не PII.
        """
        await self._conn.execute(
            "UPDATE processed_messages "
            "SET status = 'report_not_eligible', report_skip_reason = ?, reported_at = ? "
            "WHERE id = ? AND status = 'reporting'",
            (reason, now.isoformat(), row_id),
        )

    async def mark_report_suppressed(self, row_id: int, *, now: datetime) -> None:
        """``reporting`` → ``report_suppressed`` (терминально): гейт прошёл,
        но ``SentReportRepository.claim`` отклонил попытку — уже есть
        незакрытая ``pending``-попытка ЛИБО cooldown для этой пары ``(candidate_id,
        vacancy_id)`` ещё не истёк (``services/report_delivery.py::
        SKIPPED_DUPLICATE`` не различает эти два случая на своём уровне —
        не изобретено здесь, см. докстринг ``migrations/011_...``).
        """
        await self._conn.execute(
            "UPDATE processed_messages "
            "SET status = 'report_suppressed', reported_at = ? "
            "WHERE id = ? AND status = 'reporting'",
            (now.isoformat(), row_id),
        )

    async def mark_report_pending(self, row_id: int, *, error_code: str, now: datetime) -> None:
        """``reporting`` → ``report_pending`` (терминально для ЭТОГО конвейера,
        НЕ для доставки): ``SentReportRepository.claim`` внутри ``deliver``
        успел закоммититься, но исход отправки не подтверждён — исключение из
        ``sender.send`` (сеть/n8n) либо крах процесса между claim и
        подтверждением (см. ``recover_interrupted_reporting``).

        Requirement задачи «без автоматической повторной отправки»:
        ``list_report_retryable`` выбирает только ``candidate_indexed`` — эта
        строка больше НИКОГДА не будет подобрана автоматически. Разрешение —
        ручное, через ``sent_reports``/``scripts/report_recovery.py`` (Phase
        7.3, источник истины по доставке, requirement задачи «sent_reports
        остаётся источником истины») — эта таблица не хранит ссылку на
        конкретную строку ``sent_reports``, только факт «нужна проверка».
        ``error_code`` — класс исключения без текста/PII (SECURITY.md §5).
        """
        await self._conn.execute(
            "UPDATE processed_messages "
            "SET status = 'report_pending', report_error_code = ?, reported_at = ? "
            "WHERE id = ? AND status = 'reporting'",
            (error_code, now.isoformat(), row_id),
        )

    async def mark_report_sent(self, row_id: int, *, now: datetime) -> None:
        """``reporting`` → ``report_sent`` (терминально, успех): ``deliver``
        вернул ``SENT`` — ``sent_reports`` уже несёт ``telegram_message_id``/
        ``sent_at`` для этой пары (источник истины), здесь только отражение
        факта на message-driven строке этого конвейера.
        """
        await self._conn.execute(
            "UPDATE processed_messages SET status = 'report_sent', reported_at = ? "
            "WHERE id = ? AND status = 'reporting'",
            (now.isoformat(), row_id),
        )

    async def mark_report_dry_run(self, row_id: int, *, now: datetime) -> None:
        """``reporting`` → ``report_dry_run`` (терминально, `migrations/012_...`):
        гейт решил бы отправить (``decision.report is not None``), но
        ``ReportDeliveryService`` работает с ``dry_run=True`` — ни
        ``sent_reports.claim``, ни ``sender.send`` не вызывались этой попыткой.

        ТЕРМИНАЛЬНО, как и три соседних исхода: ``list_report_retryable``
        выбирает только ``candidate_indexed``, поэтому ни рестарт процесса, ни
        последующее переключение ``DRY_RUN=false`` НЕ подбирают эту строку
        заново автоматически. Единственный путь к реальной отправке —
        явный ``requeue_dry_run`` (ниже), вызываемый оператором.
        """
        await self._conn.execute(
            "UPDATE processed_messages SET status = 'report_dry_run', reported_at = ? "
            "WHERE id = ? AND status = 'reporting'",
            (now.isoformat(), row_id),
        )

    async def list_dry_run_reports(self, *, limit: int = 100) -> list[DryRunReportRow]:
        """Строки ``report_dry_run`` для ручного просмотра/`requeue_dry_run`
        (`scripts/dry_run_recovery.py`), старые сначала. Симметрично
        ``list_identity_conflicts``: только безопасные для отображения поля
        (координаты сообщения, не PII) — никакого текста/username/email.
        """
        cur = await self._conn.execute(
            "SELECT id, chat_id, message_id, reported_at "
            "FROM processed_messages WHERE status = 'report_dry_run' "
            "ORDER BY created_at LIMIT ?",
            (limit,),
        )
        rows = await cur.fetchall()
        return [_to_dry_run_report(row) for row in rows]

    async def requeue_dry_run(self, row_id: int) -> bool:
        """Явный РУЧНОЙ requeue: ``report_dry_run`` → ``candidate_indexed``.

        Единственный способ заставить Report Worker рассмотреть эту строку
        снова (``list_report_retryable`` подбирает только ``candidate_indexed``)
        — требование задачи «повторная отправка возможна только через явное
        ручное requeue», буквально: ни воркер, ни переключение ``DRY_RUN``
        сами этот метод не вызывают, только оператор (`scripts/
        dry_run_recovery.py requeue`). Атомарно: ``True`` — строка была
        ``report_dry_run`` и переведена; ``False`` — строка не найдена или уже
        не в этом статусе (повторный вызов безопасен, не двойной requeue).
        """
        cur = await self._conn.execute(
            "UPDATE processed_messages SET status = 'candidate_indexed' "
            "WHERE id = ? AND status = 'report_dry_run'",
            (row_id,),
        )
        return cur.rowcount == 1

    async def list_analysis_failed(
        self,
        *,
        limit: int = 100,
        error_code: str | None = None,
        created_after: str | None = None,
    ) -> list[AnalysisFailedRow]:
        """Строки ``analysis_failed`` для ручного просмотра/`requeue_analysis_failed`
        (`scripts/analysis_failed_recovery.py`, ADR-0013), старые сначала.

        В отличие от ``list_dry_run_reports`` включает `analysis_error_code`/
        `analysis_error_detail`/`analysis_attempts` — оператору нужна причина
        сбоя, не только координаты сообщения (docstring `AnalysisFailedRow`).

        `error_code`/`created_after` — опциональные фильтры для
        `scripts/analysis_failed_recovery.py requeue-batch` (не заводят новый
        индекс: `analysis_failed` остаётся небольшим терминальным множеством,
        в отличие от `pending_analysis`, который защищает ADR-0014, поэтому
        существующего `idx_processed_status(status, created_at)` достаточно).
        `None` — фильтр не применяется, поведение как раньше (обратная
        совместимость: старые вызовы без этих параметров работают идентично).
        """
        cur = await self._conn.execute(
            "SELECT id, chat_id, message_id, analysis_error_code, analysis_error_detail, "
            "analysis_attempts, analyzed_at "
            "FROM processed_messages WHERE status = 'analysis_failed' "
            "AND (? IS NULL OR analysis_error_code = ?) "
            "AND (? IS NULL OR created_at >= ?) "
            "ORDER BY created_at LIMIT ?",
            (error_code, error_code, created_after, created_after, limit),
        )
        rows = await cur.fetchall()
        return [_to_analysis_failed_row(row) for row in rows]

    async def requeue_analysis_failed(self, row_id: int) -> bool:
        """Явный РУЧНОЙ requeue: ``analysis_failed`` → ``pending_analysis``
        (ADR-0013 — закрывает отсутствие recovery-пути, обнаруженное на Stage 8:
        семь реальных сообщений `javascript_jobs` остались в `analysis_failed`
        без способа вернуть их в очередь).

        Симметрично ``requeue_dry_run``: единственный способ заставить
        Analysis Pipeline рассмотреть строку снова (`claim_for_analysis`
        подбирает только `pending_analysis`) — оператор решает явно, ни
        рестарт, ни периодический воркер сами эту строку не трогают.
        `analysis_attempts`/`analysis_error_code`/`analysis_error_detail` НЕ
        сбрасываются — это аудит истории попыток, не счётчик для новой
        попытки (тот же аргумент, что `mark_analysis_rate_limited` не трогает
        `analysis_attempts`: только `claim_for_analysis`/повторный проход
        решают, что делать с уже накопленным счётчиком). Атомарно: ``True`` —
        строка была ``analysis_failed`` и переведена; ``False`` — не найдена
        или уже не в этом статусе (повторный вызов безопасен).
        """
        cur = await self._conn.execute(
            "UPDATE processed_messages SET status = 'pending_analysis' "
            "WHERE id = ? AND status = 'analysis_failed'",
            (row_id,),
        )
        return cur.rowcount == 1

    async def mark_reporting_retry(self, row_id: int, *, error_code: str) -> None:
        """``reporting`` → ``candidate_indexed`` после НЕПРЕДВИДЕННОГО сбоя
        ДО вызова ``ReportDeliveryService.deliver`` (например, SQLite-сбой на
        самом ``claim_for_reporting``, либо на подготовке входных данных —
        ``to_source_message``/``evaluate_talent_pool``) — ``deliver`` НЕ был
        вызван, значит в ``sent_reports`` ничего не заклеймлено, безопасный
        неограниченный retry (тот же аргумент, что
        ``mark_candidate_indexing_retry``: чисто локальная операция ДО этой
        точки). В отличие от ``mark_report_pending`` — та терминальна именно
        потому, что ``deliver`` УЖЕ был вызван и его исход не подтверждён.
        """
        await self._conn.execute(
            "UPDATE processed_messages "
            "SET status = 'candidate_indexed', "
            "report_attempts = report_attempts + 1, report_error_code = ? "
            "WHERE id = ? AND status = 'reporting'",
            (error_code, row_id),
        )

    async def recover_interrupted_reporting(self, *, error_code: str, now: datetime) -> int:
        """Восстанавливает ``reporting``-строки, оставшиеся от прерванного
        процесса — ВСЕГДА в ``report_pending``, НИКОГДА обратно в
        ``candidate_indexed`` (см. докстринг ``migrations/011_...``,
        «Восстановление после краха»): claim держится на всё время вызова
        ``deliver``, включая сетевой вызов n8n, поэтому дёшево отличить «крах
        до claim в sent_reports» от «крах после» нельзя — всегда выбирается
        безопасный вариант, требующий ручной проверки
        (``SentReportRepository.list_pending``/``scripts/report_recovery.py``).
        Вызывать один раз при старте воркера, до первого прохода
        ``list_report_retryable``. Возвращает число восстановленных строк.
        """
        cur = await self._conn.execute(
            "UPDATE processed_messages "
            "SET status = 'report_pending', report_error_code = ?, reported_at = ? "
            "WHERE status = 'reporting'",
            (error_code, now.isoformat()),
        )
        return cur.rowcount


class CandidateRepository:
    """Candidate Index — все вероятные кандидаты (не база рекрутера, ADR-0007)."""

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._conn = conn

    async def add(self, candidate: NewCandidate) -> int:
        """Готовит вставку кандидата (без COMMIT). Возвращает его ``id``.

        ``telegram_user_id`` — ``UNIQUE``: повторная вставка того же пользователя
        поднимет ``IntegrityError`` (внутри UnitOfWork откатит транзакцию целиком).
        """
        cur = await self._conn.execute(
            "INSERT INTO candidates "
            "(telegram_user_id, telegram_username, name, status, "
            "profile_quality_score, candidate_confidence) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                candidate.telegram_user_id,
                candidate.telegram_username,
                candidate.name,
                candidate.status,
                candidate.profile_quality_score,
                candidate.candidate_confidence,
            ),
        )
        return _require_rowid(cur)

    async def get(self, candidate_id: int) -> StoredCandidate | None:
        cur = await self._conn.execute(
            f"SELECT {_CANDIDATE_COLUMNS} "  # noqa: S608 -- константа, не пользовательский ввод
            "FROM candidates WHERE id = ?",
            (candidate_id,),
        )
        row = await cur.fetchone()
        return None if row is None else _to_candidate(row)

    async def get_by_user_id(self, telegram_user_id: int) -> StoredCandidate | None:
        cur = await self._conn.execute(
            f"SELECT {_CANDIDATE_COLUMNS} "  # noqa: S608 -- константа, не пользовательский ввод
            "FROM candidates WHERE telegram_user_id = ?",
            (telegram_user_id,),
        )
        row = await cur.fetchone()
        return None if row is None else _to_candidate(row)

    async def touch_last_seen(self, candidate_id: int, *, now: datetime) -> None:
        """Продлевает ``last_seen_at`` уже существующего кандидата.

        ``services/candidate_index.py`` (PROJECT_LOGIC §10, «Правило
        объединения»: повторное сообщение того же человека обновляет
        `last_seen_at`, не создаёт новую строку). Не трогает
        ``first_seen_at``/профиль/статус — единственная ответственность этого
        метода. Не коммитит (как и весь остальной репозиторий) — фиксация за
        объемлющим ``UnitOfWork``.
        """
        await self._conn.execute(
            "UPDATE candidates SET last_seen_at = ? WHERE id = ?",
            (now.isoformat(), candidate_id),
        )


class CandidateIdentifierRepository:
    """Идентификаторы для дедупа кандидатов (``UNIQUE(kind, value)``, ADR §10)."""

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._conn = conn

    async def add(self, candidate_id: int, identifier: NewIdentifier) -> int:
        """Готовит вставку идентификатора (без COMMIT). Возвращает его ``id``.

        Конфликт по ``UNIQUE(kind, value)`` НЕ гасится: он означает, что
        идентификатор уже принадлежит кому-то — ``IntegrityError`` поднимается и
        (внутри UnitOfWork) откатывает всю транзакцию, включая самого кандидата.
        """
        cur = await self._conn.execute(
            "INSERT INTO candidate_identifiers (candidate_id, kind, value, confidence) "
            "VALUES (?, ?, ?, ?)",
            (candidate_id, identifier.kind, identifier.value, identifier.confidence),
        )
        return _require_rowid(cur)

    async def add_many(self, candidate_id: int, identifiers: Iterable[NewIdentifier]) -> None:
        for identifier in identifiers:
            await self.add(candidate_id, identifier)

    async def find_candidate(self, kind: str, value: str) -> int | None:
        """``candidate_id`` по идентификатору либо ``None``. Чтение для дедупа."""
        cur = await self._conn.execute(
            "SELECT candidate_id FROM candidate_identifiers WHERE kind = ? AND value = ?",
            (kind, value),
        )
        row = await cur.fetchone()
        return None if row is None else int(row[0])


REPORT_PENDING = "pending"
REPORT_SENT = "sent"
REPORT_ABANDONED = "abandoned"


class SentReportRepository:
    """Антидубль + история отправок (ADR-0008 + Phase 7.3, ``migrations/009_...``).

    Append-only: одна строка на КАЖДУЮ попытку доставки для пары
    ``(candidate_id, vacancy_id)``, а не одна строка на пару навсегда (это и было
    расхождение, зафиксированное в Phase 7.2 между `PROJECT_LOGIC §8`/ADR-0008 —
    «после `report_cooldown_days` можно снова» — и старой схемой без временного
    окна). Инварианты, которые обязана держать эта таблица одновременно:

    * не более ОДНОЙ ``pending``-попытки на пару одновременно — структурный,
      не временной инвариант, выражен частичным `UNIQUE`-индексом
      ``idx_sent_reports_one_pending`` (requirement 2 задачи), а не проверкой в
      коде — тот же принцип, что и весь остальной дедуп в этом файле;
    * повторная успешная отправка для пары со `sent_at` свежее
      `report_cooldown_days` отклоняется — временное условие, которое индекс
      выразить не может, поэтому проверяется предикатом внутри самого `claim`
      (см. докстринг метода).
    """

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._conn = conn

    async def claim(
        self,
        candidate_id: int,
        vacancy_id: str,
        message_id: int,
        fingerprint: str,
        *,
        cooldown_days: int,
        now: datetime,
    ) -> int | None:
        """Атомарно резервирует НОВУЮ строку `pending` для попытки доставки.

        `None` — попытка отклонена, ровно по двум причинам (requirement 3):

        1. для этой пары уже есть незакрытая `pending`-строка (предыдущая попытка
           ещё не разрешилась в `sent`/`abandoned`) — блокирует частичный
           `UNIQUE`-индекс `idx_sent_reports_one_pending`, конфликт гасится
           `ON CONFLICT ... DO NOTHING` (requirement 2, requirement 5: сбой между
           `claim` и `mark_sent` оставляет `pending` и НИКОГДА не повторяется
           автоматически — новый `claim` для той же пары будет отклонён этим же
           путём, пока оператор явно не вызовет `mark_sent`/`mark_abandoned`);
        2. для этой пары есть УСПЕШНАЯ (`status = 'sent'`) попытка с `sent_at`
           свежее `cooldown_days` от `now` — буквально формула `PROJECT_LOGIC §8
           шаг 11`/ADR-0008. Проверяется предикатом `WHERE NOT EXISTS (...)`
           внутри ОДНОГО атомарного `INSERT ... SELECT` (не отдельным
           `SELECT`-before-`INSERT`: это единственный оператор SQL, гонки на два
           круговых пути здесь нет).

        Если успешных отправок нет вовсе, либо cooldown истёк (`sent_at <=
        now - cooldown_days`) — вставляется новая `pending`-строка, история
        предыдущих попыток (`sent`/`abandoned`) не трогается и не удаляется
        (requirement 6: «историю не удалять»). `abandoned`-строки не участвуют
        ни в одной из двух проверок выше (ни `status='pending'`, ни `status=
        'sent'`) — оператор, отпустивший зависшую попытку, тем самым разрешает
        новый `claim` немедленно, независимо от cooldown.

        Пишется ДО отправки, в той же транзакции, что и решение (ADR-0008).
        COMMIT — в `UnitOfWork`, до фактической отправки (инвариант №1).
        """
        cutoff = (now - timedelta(days=cooldown_days)).isoformat()
        cur = await self._conn.execute(
            "INSERT INTO sent_reports "
            "(candidate_id, vacancy_id, message_id, fingerprint, status, claimed_at) "
            "SELECT ?, ?, ?, ?, 'pending', ? "
            "WHERE NOT EXISTS ("
            "    SELECT 1 FROM sent_reports "
            "    WHERE candidate_id = ? AND vacancy_id = ? "
            "      AND status = 'sent' AND sent_at > ?"
            ") "
            "ON CONFLICT (candidate_id, vacancy_id) WHERE status = 'pending' DO NOTHING",
            (
                candidate_id,
                vacancy_id,
                message_id,
                fingerprint,
                now.isoformat(),
                candidate_id,
                vacancy_id,
                cutoff,
            ),
        )
        return cur.lastrowid if cur.rowcount == 1 else None

    async def get(self, candidate_id: int, vacancy_id: str) -> StoredReport | None:
        """Самая последняя попытка (по `claimed_at`) для пары, либо `None`.

        История хранит несколько строк на пару (Phase 7.3) — этот метод даёт
        текущее состояние («что происходит с этой парой прямо сейчас»), а не
        полный аудит; для аудита всех попыток см. `list_pending` (только
        незакрытые) — полного `list_history` в Phase 7.3 не заводилось за
        отсутствием вызывающего кода, которому он был бы нужен.
        """
        cur = await self._conn.execute(
            f"SELECT {_REPORT_COLUMNS} FROM sent_reports "  # noqa: S608 -- константа
            "WHERE candidate_id = ? AND vacancy_id = ? "
            "ORDER BY claimed_at DESC, id DESC LIMIT 1",
            (candidate_id, vacancy_id),
        )
        row = await cur.fetchone()
        return None if row is None else _to_report(row)

    async def list_pending(self) -> list[StoredReport]:
        """Все незакрытые (`status = 'pending'`) попытки — для ручного восстановления
        (requirement 6, `scripts/report_recovery.py`). Оператор решает по каждой
        строке: подтвердить (`mark_sent`, если отчёт реально дошёл) или отпустить
        (`mark_abandoned`, если нет) — эта функция сама ничего не решает и не
        трогает."""
        cur = await self._conn.execute(
            f"SELECT {_REPORT_COLUMNS} FROM sent_reports "  # noqa: S608 -- константа
            "WHERE status = 'pending' ORDER BY claimed_at",
        )
        rows = await cur.fetchall()
        return [_to_report(row) for row in rows]

    async def mark_sent(self, report_id: int, telegram_message_id: int, sent_at: datetime) -> None:
        """`pending` → `sent` для КОНКРЕТНОЙ строки (по `id` из `claim`/`list_pending`,
        не по паре — Phase 7.3 хранит несколько строк на пару, ADR-0008: шаг «запись
        message_id», выполняется ПОСЛЕ фактической отправки, а не вместе с `claim`).

        `WHERE status = 'pending'` делает вызов без активного `pending` безопасным
        no-op (тот же приём, что переходы `ProcessedMessageRepository`) — повторный
        вызов на уже разрешённой строке ничего не портит.
        """
        await self._conn.execute(
            "UPDATE sent_reports SET status = 'sent', telegram_message_id = ?, sent_at = ? "
            "WHERE id = ? AND status = 'pending'",
            (telegram_message_id, sent_at.isoformat(), report_id),
        )

    async def mark_abandoned(self, report_id: int, *, error_code: str | None = None) -> None:
        """`pending` → `abandoned` — РУЧНАЯ операция восстановления (requirement 6:
        «только после проверки оператором»), не автоматический retry (requirement 8:
        задача прямо просила не подключать автоматический recovery).

        Отпускает частичный `UNIQUE`-индекс `idx_sent_reports_one_pending` для этой
        пары — следующий `claim` для той же пары больше не блокируется этой строкой
        (requirement 7: «abandoned разрешает новый claim»). Строка НЕ удаляется
        (requirement 6: «историю не удалять») — она остаётся в таблице как
        `abandoned`, аудитом того, что эта попытка не была подтверждена доставленной.
        `error_code` — класс ошибки/причина оператора без текста сообщения/PII
        (`SECURITY.md §5`, тот же приём, что `processed_messages.error_code`),
        необязателен: оператор мог отпустить строку без диагностируемой причины
        (например, вручную проверил в Telegram, что сообщение не дошло).
        """
        await self._conn.execute(
            "UPDATE sent_reports SET status = 'abandoned', error_code = ? "
            "WHERE id = ? AND status = 'pending'",
            (error_code, report_id),
        )

    async def record_send_error(self, report_id: int, error_code: str) -> None:
        """Пишет `error_code` на ещё НЕ разрешённой (`pending`) строке, НЕ меняя
        статус (Phase 7.4, requirement 7: «сохранить в pending только
        error_code, не меняя статус на abandoned»).

        Вызывается `services/report_delivery.py::ReportDeliveryService.deliver`
        сразу после того, как `sender.send` бросил исключение ПОСЛЕ закоммиченного
        `claim` — это диагностика для оператора (`scripts/report_recovery.py`,
        какой класс ошибки остановил отправку), а НЕ решение о судьбе попытки:
        `pending` остаётся `pending`, отклонить (`mark_abandoned`) или
        подтвердить (`mark_sent`) её по-прежнему может только оператор вручную,
        после проверки (Phase 7.3). `WHERE status = 'pending'` — тот же приём,
        что и другие переходы этого класса: вызов на уже разрешённой строке
        (`sent`/`abandoned`) — безопасный no-op, не перезаписывает чужой результат.
        """
        await self._conn.execute(
            "UPDATE sent_reports SET error_code = ? WHERE id = ? AND status = 'pending'",
            (error_code, report_id),
        )


class WebhookNonceRepository:
    """Replay-protection для HMAC-webhook (ADR-0011): ``nonce`` — ``PRIMARY KEY``."""

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._conn = conn

    async def register(self, nonce: str, timestamp: datetime, *, now: datetime) -> bool:
        """Атомарно регистрирует nonce. ``True`` — принят, ``False`` — отклонён.

        Отклоняется в двух случаях: ``timestamp`` вне окна ADR-0011/SECURITY §4
        (``|now - timestamp| > NONCE_REPLAY_WINDOW_SECONDS``, окно симметрично —
        и устаревший, и будущий timestamp отклоняются одинаково) — тогда запрос
        уже невалиден и до вставки не доходит; либо ``nonce`` уже был использован —
        тогда ``INSERT ... ON CONFLICT(nonce) DO NOTHING`` не вставляет строку
        (``rowcount == 0``), без предварительного ``SELECT``.
        """
        if abs(now - timestamp) > timedelta(seconds=NONCE_REPLAY_WINDOW_SECONDS):
            return False
        cur = await self._conn.execute(
            "INSERT INTO webhook_nonces (nonce, created_at) VALUES (?, ?) "
            "ON CONFLICT(nonce) DO NOTHING",
            (nonce, now.isoformat()),
        )
        return cur.rowcount == 1

    async def get(self, nonce: str) -> StoredNonce | None:
        cur = await self._conn.execute(
            "SELECT nonce, created_at FROM webhook_nonces WHERE nonce = ?",
            (nonce,),
        )
        row = await cur.fetchone()
        return None if row is None else _to_nonce(row)

    async def purge_expired(self, *, now: datetime, batch_size: int = 500) -> int:
        """Удаляет nonce вне окна replay protection одной ограниченной порцией.

        Вызывающий код повторяет вызов, пока результат не станет 0 — так чистка
        остаётся ограниченной batch-операцией даже на большой таблице. SQLite (в
        сборке по умолчанию) не поддерживает ``DELETE ... LIMIT`` напрямую, поэтому
        порция выбирается подзапросом по индексу ``idx_nonces_created``.
        """
        cutoff = (now - timedelta(seconds=NONCE_REPLAY_WINDOW_SECONDS)).isoformat()
        cur = await self._conn.execute(
            "DELETE FROM webhook_nonces WHERE nonce IN ("
            "SELECT nonce FROM webhook_nonces WHERE created_at < ? LIMIT ?)",
            (cutoff, batch_size),
        )
        return cur.rowcount


class MessageRetentionRepository:
    """Retention для ``processed_messages``: чистит содержимое, не ключ (G-06).

    Точные сроки хранения по статусам — конфигурация вызывающей стороны (Phase 9,
    `BUILD_SPEC §13.6`: «точные сроки брать из PROJECT_LOGIC или конфигурации»),
    здесь не зашиты числом. Репозиторий даёт только безопасный примитив очистки.
    """

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._conn = conn

    async def purge_content(
        self, *, older_than: datetime, batch_size: int = 500
    ) -> int:
        """Обнуляет ``original_text``, ``url`` и данные автора у сообщений
        старше ``older_than``, порцией.

        Строка и ключ идемпотентности ``(chat_id, message_id)`` НЕ удаляются —
        только содержимое (BUILD_SPEC §13.6.1): повторный catch-up того же
        сообщения после очистки по-прежнему ловится ``UNIQUE(chat_id, message_id)``
        и не запускает повторный платный анализ (G-06). Ограниченная порция —
        как и в :meth:`WebhookNonceRepository.purge_expired`, через подзапрос с
        ``LIMIT`` (partial-индекс ``idx_processed_retention`` уже под этот запрос).

        **Не активирована нигде** (Phase 8, requirement задачи «retention пока
        не активировать») — ``purge_content`` по-прежнему не вызывается ни из
        одного воркера/периодической задачи (`bootstrap.py`), метод существует
        как безопасный примитив на будущее (Phase 9 задаёт точные сроки по
        статусам, не выдумываются здесь).

        Исключение из чистки — ДВЕ независимые категории строк, обе обязаны
        сохранить содержимое (требование задачи «не должен очищать данные
        строк, которые ещё нужны ingestion/analysis/index/report workers либо
        ручному разбору identity_conflict/report_pending»):

        1. **Строка ещё не терминальна хотя бы для ОДНОГО из четырёх
           конвейеров** — `status IN (...)` ниже перечисляет буквально все
           нетерминальные статусы всех четырёх независимых конвейеров этой
           таблицы (`status, created_at` — `idx_processed_status`, тот же
           список статусов, что и CHECK-констрейнт `migrations/011_...`, минус
           терминальные):

           - ``received`` — ждёт ingestion-retry (уже было исключено);
           - ``processing`` — активный ingestion-claim (уже было исключено);
           - ``pending_analysis`` — ждёт analysis-воркер; **был известным,
             задокументированным дефектом с Phase 5** («Известное следствие
             для Phase 5» ниже в истории git — старая `pending_analysis`
             строка теряла контент и становилась невосстановимой,
             `to_source_message` тихо возвращала `None`) — закрыто здесь;
           - ``analyzing`` — активный analysis-claim (уже было исключено);
           - ``indexing_candidate`` — активный Candidate Index-claim;
           - ``reporting`` — активный Report Worker-claim (самый долгий claim
             из всех — держится на весь вызов `deliver`, включая сетевой
             вызов n8n; обнулить контент под ним было бы худшим случаем);
           - ``candidate_indexed`` — **промежуточное устойчивое состояние**
             (requirement 1 задачи, см. `ARCHITECTURE.md`/PROJECT_STATE.md):
             Candidate Index уже разрешил строку успешно, но Report Worker
             ЕЩЁ НЕ рассмотрел её — `to_source_message` нужен целиком
             (`services/report_worker.py::attempt_reporting`), не только
             `author_*` (в отличие от Candidate Index, который читает
             `author_*` напрямую и не заметил бы очистки текста — но заметил
             бы очистку `author_*`, которая раньше НЕ была защищена для
             `analysis_completed AND candidate_indexed_at IS NULL`, см. п.2).

        2. **Строка терминальна для автоматики, но ждёт РУЧНОГО разбора**
           (requirement задачи, явно по имени) — `identity_conflict`
           (`ProcessedMessageRepository.list_identity_conflicts`, оператор
           сверяет исходное сообщение), `report_pending` (`report_pending`
           — терминальный для АВТОМАТИКИ статус этого конвейера, но
           разрешаемый ТОЛЬКО вручную через `SentReportRepository.
           list_pending`/`scripts/report_recovery.py`, requirement «sent_reports
           остаётся источником истины», Phase 7.3) и `report_dry_run`
           (Defect B fix, 2026-07-21, `migrations/012_...` — та же категория:
           терминально для автоматики, разрешается только явным
           `requeue_dry_run`/`scripts/dry_run_recovery.py`) — во всех трёх
           случаях оператору нужен контекст сообщения, чтобы решить осознанно,
           не вслепую по одному только `candidate_id`/`vacancy_id`.

        Отдельно — ``status = 'analysis_completed' AND candidate_indexed_at IS
        NULL``: та же строка формально в статусе ``analysis_completed``, но
        Candidate Index её ЕЩЁ НЕ рассмотрел (``candidate_indexed_at IS NULL``
        — маркер «не рассмотрена», `migrations/010_...`) — этот случай нельзя
        выразить простым `status NOT IN (...)`, потому что `analysis_completed`
        одновременно и активно ожидаемый статус (не рассмотрена), и полностью
        терминальный (рассмотрена, но ниже порога `§9.3` — `candidate_id`
        остаётся `NULL` навсегда, Candidate Index её больше никогда не
        откроет) — раздельная проверка на `candidate_indexed_at`, тот же
        принцип, что уже применяет ``idx_processed_candidate_index_pending``.
        Строки, рассмотренные и ниже порога, ПОКРЫВАЮТСЯ чисткой (терминальны
        для всех четырёх конвейеров, содержимое больше никому не нужно).

        Не исключены (терминальны для ВСЕХ конвейеров, автоматическое
        разрешение, содержимое больше никому не нужно, продолжают чиститься
        как раньше): ``ingestion_failed``, ``prefilter_rejected``,
        ``analysis_failed``, ``identity_conflict`` — нет, этот в исключении
        (см. выше); ``report_not_eligible``, ``report_suppressed``,
        ``report_sent``, ``report_failed`` (зарезервирован, не используется).
        ``report_dry_run`` — ИСКЛЮЧЕНО (см. п.2 выше, добавлено вместе с
        ``migrations/012_...``, та же причина, что ``report_pending``).

        ``has_attachment`` НЕ чистится — это не текст и не PII, а просто bool
        (требование 6): у него нет содержимого, которое могло бы утечь, и он
        остаётся полезен для статистики даже после очистки текста/автора.
        """
        cur = await self._conn.execute(
            "UPDATE processed_messages SET "
            "original_text = NULL, url = NULL, author_telegram_user_id = NULL, "
            "author_username = NULL, author_display_name = NULL "
            "WHERE id IN ("
            "SELECT id FROM processed_messages "
            "WHERE original_text IS NOT NULL AND published_at < ? "
            "AND status NOT IN ("
            "    'received', 'processing', 'pending_analysis', 'analyzing', "
            "    'indexing_candidate', 'reporting', 'candidate_indexed', "
            "    'identity_conflict', 'report_pending', 'report_dry_run'"
            ") "
            "AND NOT (status = 'analysis_completed' AND candidate_indexed_at IS NULL) "
            "LIMIT ?)",
            (older_than.isoformat(), batch_size),
        )
        return cur.rowcount


class AnalysisRateLimitRepository:
    """Счётчики фиксированных календарных (UTC) окон для защиты бюджета
    DeepSeek (`migrations/013_analysis_rate_limits.sql`, `docs/COST_MODEL.md
    §6`, `build spec §12.1.1`).

    Два независимых счётчика: дневной (глобальный, все источники вместе) и
    часовой-на-источник. `window_date`/`window_hour` — строки, посчитанные
    вызывающим кодом из инжектируемого `now` (тот же приём, что
    ``SentReportRepository.claim``), не ``datetime('now')`` внутри SQL —
    нужна детерминированная проверка граничных значений окна в тестах.

    Атомарность «прочитать оба счётчика → решить → инкрементировать оба»
    обеспечивает НЕ эта пара методов по отдельности, а вызывающий код
    (`AnalysisPipeline.attempt_analysis`), выполняющий всю последовательность
    внутри ОДНОГО ``WriteCoordinator.transaction()`` — тот же приём, что
    ``UnitOfWork.add_candidate_with_identifiers``: атомарность через границу
    транзакции (single writer, ADR-0004), а не через единственный SQL-
    оператор, потому что решение здесь зависит от ДВУХ независимых таблиц
    одновременно (дневной лимит не должен расходоваться, если заблокировал
    часовой лимит источника, и наоборот — см. докстринг миграции).

    `event_logged` (0/1, на той же строке счётчика) — дедуп записи в
    `system_events`: заблокированное сообщение остаётся `pending_analysis` и
    рассматривается заново каждым проходом воркера, пока лимит не сброшен —
    без дедупа это писало бы одно и то же событие на каждый такой проход
    (`try_mark_daily_event_logged`/`try_mark_source_hourly_event_logged`
    ниже, guarded `UPDATE`, не read-then-write).
    """

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._conn = conn

    async def get_daily_count(self, window_date: str) -> int:
        """Текущий счётчик за `window_date`, заводит строку с 0, если её ещё нет.

        ``INSERT ... ON CONFLICT DO NOTHING`` — идемпотентно, безопасно
        вызывать много раз подряд для одного окна (не гонка: сериализовано
        координатором, см. докстринг класса).
        """
        await self._conn.execute(
            "INSERT INTO analysis_rate_daily_counter (window_date, count) "
            "VALUES (?, 0) ON CONFLICT (window_date) DO NOTHING",
            (window_date,),
        )
        cur = await self._conn.execute(
            "SELECT count FROM analysis_rate_daily_counter WHERE window_date = ?",
            (window_date,),
        )
        row = await cur.fetchone()
        assert row is not None  # только что вставили или уже была строка
        return int(row[0])

    async def increment_daily(self, window_date: str) -> None:
        await self._conn.execute(
            "UPDATE analysis_rate_daily_counter SET count = count + 1 WHERE window_date = ?",
            (window_date,),
        )

    async def get_source_hourly_count(self, source_id: str, window_hour: str) -> int:
        """Симметрично ``get_daily_count``, на пару (`source_id`, `window_hour`)."""
        await self._conn.execute(
            "INSERT INTO analysis_rate_source_hourly_counter (source_id, window_hour, count) "
            "VALUES (?, ?, 0) ON CONFLICT (source_id, window_hour) DO NOTHING",
            (source_id, window_hour),
        )
        cur = await self._conn.execute(
            "SELECT count FROM analysis_rate_source_hourly_counter "
            "WHERE source_id = ? AND window_hour = ?",
            (source_id, window_hour),
        )
        row = await cur.fetchone()
        assert row is not None
        return int(row[0])

    async def increment_source_hourly(self, source_id: str, window_hour: str) -> None:
        await self._conn.execute(
            "UPDATE analysis_rate_source_hourly_counter SET count = count + 1 "
            "WHERE source_id = ? AND window_hour = ?",
            (source_id, window_hour),
        )

    async def try_mark_daily_event_logged(self, window_date: str) -> bool:
        """Атомарно решает, КОМУ писать `system_events` за это дневное окно.

        Guarded ``UPDATE ... WHERE event_logged = 0`` — тот же идиом, что
        ``claim_for_analysis``/``claim_for_reporting``/``requeue_dry_run``
        (guarded update + ``rowcount``, НЕ read-then-write: отдельный
        ``SELECT event_logged`` перед ``UPDATE`` открыл бы TOCTOU-окно между
        конкурентными вызовами даже под замком координатора — один SQL-
        оператор снимает гонку структурно, см. докстринг миграции). ``True``
        — этот вызов первым установил флаг в этом окне, это ЕМУ писать
        событие; ``False`` — уже отмечено (кем-то раньше в этом же окне),
        событие писать не нужно. Строка должна уже существовать
        (``get_daily_count`` вызывается раньше в `_consume_rate_limit`).
        """
        cur = await self._conn.execute(
            "UPDATE analysis_rate_daily_counter SET event_logged = 1 "
            "WHERE window_date = ? AND event_logged = 0",
            (window_date,),
        )
        return cur.rowcount == 1

    async def try_mark_source_hourly_event_logged(self, source_id: str, window_hour: str) -> bool:
        """Симметрично ``try_mark_daily_event_logged``, на пару (`source_id`, `window_hour`)."""
        cur = await self._conn.execute(
            "UPDATE analysis_rate_source_hourly_counter SET event_logged = 1 "
            "WHERE source_id = ? AND window_hour = ? AND event_logged = 0",
            (source_id, window_hour),
        )
        return cur.rowcount == 1


class SystemEventRepository:
    """``system_events`` — heartbeat/срабатывание лимитов/ошибки
    (``migrations/001_initial.sql``, комментарий «Основа healthcheck»).

    До этой задачи таблица существовала в схеме, но ни один Python-путь в неё
    не писал (аудит перед Phase 10, 2026-07-22) — первый реальный writer:
    `AnalysisPipeline` (``services/analysis_worker.py``), факт срабатывания
    rate-limit'а (`docs/COST_MODEL.md §6`: «Срабатывание лимита пишется в
    system_events»). `payload_json` — только безопасные для диагностики поля
    (счётчики, идентификаторы источника из конфига, не PII), сериализуется
    вызывающим кодом, не этим методом (репозиторий не решает, что безопасно
    класть в payload — та же граница ответственности, что и везде в этом файле).
    """

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._conn = conn

    async def record(self, event_type: str, payload_json: str | None = None) -> None:
        await self._conn.execute(
            "INSERT INTO system_events (event_type, payload_json) VALUES (?, ?)",
            (event_type, payload_json),
        )


class UnitOfWork:
    """Явная граница транзакции над одним соединением (один writer, ADR-0004).

    Репозитории готовят изменения, но не коммитят. Выход из ``async with`` без
    ошибки фиксирует всё (COMMIT), исключение внутри — откатывает всё (ROLLBACK).
    Соединение живёт дольше UnitOfWork и здесь не закрывается: за его жизненный
    цикл отвечает вызывающий (long-lived writer).
    """

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._conn = conn
        self.sources = SourceRepository(conn)
        self.cursors = SourceCursorRepository(conn)
        self.messages = ProcessedMessageRepository(conn)
        self.candidates = CandidateRepository(conn)
        self.identifiers = CandidateIdentifierRepository(conn)
        self.reports = SentReportRepository(conn)
        self.nonces = WebhookNonceRepository(conn)
        self.retention = MessageRetentionRepository(conn)
        self.rate_limits = AnalysisRateLimitRepository(conn)
        self.events = SystemEventRepository(conn)

    async def __aenter__(self) -> UnitOfWork:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        # Возвращаем None (не подавляем исключение): ошибка внутри блока
        # откатывается и пробрасывается наверх.
        if exc_type is None:
            await self._conn.commit()
        else:
            await self._conn.rollback()

    async def commit(self) -> None:
        await self._conn.commit()

    async def rollback(self) -> None:
        await self._conn.rollback()

    async def add_candidate_with_identifiers(
        self, candidate: NewCandidate, identifiers: Iterable[NewIdentifier]
    ) -> int:
        """Создаёт кандидата и его идентификаторы в текущей транзакции.

        Сам не коммитит: атомарность даёт объемлющий ``async with`` — конфликт
        любого идентификатора откатывает и кандидата (требование 4). Возвращает
        ``id`` кандидата.
        """
        candidate_id = await self.candidates.add(candidate)
        await self.identifiers.add_many(candidate_id, identifiers)
        return candidate_id


class WriteCoordinator:
    """Единственная точка сериализации записи на одном ``aiosqlite.Connection`` (ADR-0004).

    До этого шага ``IngestionPipeline`` и (Phase 5, второй шаг) ``AnalysisPipeline``
    заводили СВОЙ ``asyncio.Lock`` каждый — верно в изоляции (когда на соединении
    работает только один из них, как во всех существующих тестах), но при
    совместном запуске на ОДНОМ ``aiosqlite.Connection`` два независимых лока не
    сериализуют транзакции друг против друга: конкурентные ``UnitOfWork`` из
    разных задач, каждая под своим локом, могут перемежать свои ``execute``/
    ``commit``/``rollback`` на общем соединении — ADR-0004 («один writer на
    соединение») нарушается молча, без исключения, а не с ошибкой.

    Оба pipeline обязаны получать ОДИН и тот же ``WriteCoordinator``, построенный
    вызывающим кодом один раз на соединение (composition root), а не создавать
    свой сами — конструкторы ``IngestionPipeline``/``AnalysisPipeline`` требуют
    его явно, без запасного варианта по умолчанию: необязательный параметр с
    тихим fallback на собственный координатор воспроизвёл бы тот же риск на
    уровень выше (тот, кто забыл передать общий инстанс, узнал бы об этом только
    по факту гонки, а не по сигнатуре). ``transaction()`` — единственный способ
    открыть ``UnitOfWork`` для записи через координатор.
    """

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._conn = conn
        self._lock = asyncio.Lock()

    @property
    def conn(self) -> aiosqlite.Connection:
        return self._conn

    @contextlib.asynccontextmanager
    async def transaction(self) -> AsyncIterator[UnitOfWork]:
        """Открывает ``UnitOfWork``, сериализованный общим локом координатора."""
        async with self._lock, UnitOfWork(self._conn) as uow:
            yield uow
