-- 012_report_dry_run_status.sql
-- Append-only: 001-011 не редактируются.
--
-- Закрывает Defect B (аудит "Продолжи проект", 2026-07-21): `DRY_RUN`/
-- `MAX_ANALYSES_*` были задокументированы (`.env.example`, `docs/COST_MODEL.md
-- §6`, Phase 10 план в `docs/phases/phase-10.md`) как реальная защита, но
-- НИ ОДИН из них нигде не читался кодом — первый же eligible-кандидат при
-- живом запуске получил бы настоящую отправку в Telegram независимо от
-- `DRY_RUN=true`. Эта миграция закрывает DRY_RUN-часть (rate-limit —
-- отдельный, не заявленный в этой задаче гэп, остаётся зафиксированным).
--
-- ## Разбор существующих статусов (владелец явно попросил показать
-- ## противоречие ДО миграции, если оно есть — противоречия НЕТ)
--
-- Ни один из существующих report_*-статусов не подходит:
--   * `report_not_eligible`/`report_suppressed` — оба означают «гейт решил не
--     отправлять» (не кандидат/низкий порог/нет eligible-вакансии — либо уже
--     есть pending/cooldown). DRY_RUN — противоположный случай: гейт РЕШИЛ
--     отправить, но конфигурация запрещает реальный I/O. Смешать их значило
--     бы потерять именно то различие, ради которого DRY_RUN включают
--     (Phase 10: «отчёты не отправляются, ВСЁ ОСТАЛЬНОЕ работает» — оператор
--     должен видеть, что бы РЕАЛЬНО ушло, не то, что было отклонено гейтом);
--   * `report_pending` — означает «claim в sent_reports закоммичен, исход
--     отправки не подтверждён» (ADR-0008: «не разрешай безопасный retry для
--     возможно уже отправленного»). DRY_RUN намеренно НЕ создаёт claim вообще
--     (requirement: «sent_reports claim не создаётся») — переиспользование
--     этого имени подразумевало бы риск дубля, которого структурно нет;
--   * `report_sent` — означает подтверждённую реальную отправку. DRY_RUN — по
--     определению не отправка;
--   * `report_failed` — уже задокументирован (`migrations/011_...`) как
--     зарезервированный без точного эквивалента и НЕ переиспользуется здесь
--     по той же причине: подразумевает техническую неудачу с уместным
--     retry-подтекстом, а DRY_RUN — не сбой, а сознательный, ожидаемый пропуск.
--
-- Тот же принцип, что уже применялся дважды в `migrations/011_...`
-- («необходимых итоговых report-статусов, если точных эквивалентов ещё
-- нет» — добавлены `report_not_eligible`/`report_suppressed» как новые,
-- явно названные статусы): новый терминальный статус `report_dry_run`,
-- названный буквально словом задачи, не переиспользование существующего.
--
-- ## Инварианты (requirement задачи)
--
--   * `reporting` → `report_dry_run` — ставится ТОЛЬКО когда
--     `ReportDeliveryService.deliver` вычислил, что кандидат ПРОШЁЛ бы гейт
--     (`decision.report is not None`), но `dry_run=True` остановил ДО
--     `SentReportRepository.claim` и ДО `sender.send` — ни строки в
--     `sent_reports`, ни сетевого вызова (`services/report_delivery.py`);
--   * ТЕРМИНАЛЬНЫЙ: `list_report_retryable` (`storage/repositories.py`)
--     выбирает только `status = 'candidate_indexed'` — `report_dry_run`-строка
--     НИКОГДА не подбирается автоматически повторно, в т.ч. после рестарта
--     процесса и/или переключения `DRY_RUN=false` (requirement: «после
--     отключения DRY_RUN старые dry-run записи не должны внезапно
--     отправляться автоматически») — это свойство того же класса, что уже
--     обеспечивает `report_pending`/`report_sent`/`report_not_eligible`/
--     `report_suppressed`, не новый механизм;
--   * повторная РЕАЛЬНАЯ отправка — только явный ручной `requeue_dry_run`
--     (`ProcessedMessageRepository`, новый метод) — `report_dry_run` →
--     `candidate_indexed`, атомарно, только по явному id, вызывается
--     оператором (`scripts/dry_run_recovery.py`), не воркером.
--
-- Новых колонок не требуется: `reported_at` (уже существует, `migrations/
-- 011_...`) используется как есть — тот же аудит-таймстамп, что для
-- report_sent/report_suppressed/report_not_eligible (когда этот шаг
-- разрешился). `report_skip_reason`/`report_error_code` для
-- `report_dry_run` не пишутся (не отказ гейта, не ошибка).
--
-- SQLite не поддерживает ALTER TABLE ... ADD CONSTRAINT — пересборка
-- таблицы, тот же приём, что 004/005/008/009/010/011.

CREATE TABLE processed_messages_new (
    id                       INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id                TEXT NOT NULL REFERENCES sources(id),
    chat_id                  INTEGER NOT NULL,
    message_id               INTEGER NOT NULL,
    message_hash             TEXT,
    original_text            TEXT,
    published_at             TEXT,
    processed_at             TEXT,
    status                   TEXT NOT NULL DEFAULT 'received',
    error_code               TEXT,
    attempts                 INTEGER NOT NULL DEFAULT 0,
    author_telegram_user_id  INTEGER,
    author_username          TEXT,
    author_display_name      TEXT,
    url                      TEXT,
    has_attachment           INTEGER NOT NULL DEFAULT 0,
    prefilter_decision       TEXT
        CHECK (prefilter_decision IS NULL OR prefilter_decision IN ('reject', 'analyze', 'strong_analyze')),
    prefilter_signals        TEXT,
    analysis_attempts        INTEGER NOT NULL DEFAULT 0,
    analysis_error_code      TEXT,
    analysis_result          TEXT,
    analyzed_at               TEXT,
    candidate_id              INTEGER REFERENCES candidates(id),
    candidate_index_attempts  INTEGER NOT NULL DEFAULT 0,
    candidate_index_error_code TEXT,
    candidate_index_conflict_ids TEXT,
    candidate_indexed_at      TEXT,
    report_attempts           INTEGER NOT NULL DEFAULT 0,
    report_error_code         TEXT,
    report_skip_reason        TEXT,
    reported_at                TEXT,
    created_at               TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (chat_id, message_id),
    CHECK (status IN (
        'received', 'processing', 'ingestion_failed', 'prefilter_rejected',
        'pending_analysis', 'analyzing', 'analysis_failed', 'analysis_completed',
        'indexing_candidate', 'identity_conflict', 'candidate_indexed',
        'reporting', 'report_not_eligible', 'report_suppressed',
        'report_pending', 'report_sent', 'report_failed', 'report_dry_run'
    ))
);

INSERT INTO processed_messages_new (
    id, source_id, chat_id, message_id, message_hash, original_text,
    published_at, processed_at, status, error_code, attempts,
    author_telegram_user_id, author_username, author_display_name,
    url, has_attachment, prefilter_decision, prefilter_signals,
    analysis_attempts, analysis_error_code, analysis_result, analyzed_at,
    candidate_id, candidate_index_attempts, candidate_index_error_code,
    candidate_index_conflict_ids, candidate_indexed_at,
    report_attempts, report_error_code, report_skip_reason, reported_at,
    created_at
)
SELECT
    id, source_id, chat_id, message_id, message_hash, original_text,
    published_at, processed_at, status, error_code, attempts,
    author_telegram_user_id, author_username, author_display_name,
    url, has_attachment, prefilter_decision, prefilter_signals,
    analysis_attempts, analysis_error_code, analysis_result, analyzed_at,
    candidate_id, candidate_index_attempts, candidate_index_error_code,
    candidate_index_conflict_ids, candidate_indexed_at,
    report_attempts, report_error_code, report_skip_reason, reported_at,
    created_at
FROM processed_messages;

UPDATE sqlite_sequence
   SET seq = MAX(seq, COALESCE((SELECT seq FROM sqlite_sequence WHERE name = 'processed_messages'), 0))
 WHERE name = 'processed_messages_new';

DROP TABLE processed_messages;
ALTER TABLE processed_messages_new RENAME TO processed_messages;

CREATE INDEX IF NOT EXISTS idx_processed_status ON processed_messages (status, created_at);
CREATE INDEX IF NOT EXISTS idx_processed_source_msg ON processed_messages (source_id, message_id DESC);
CREATE INDEX IF NOT EXISTS idx_processed_retention ON processed_messages (published_at) WHERE original_text IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_processed_candidate_index_pending
    ON processed_messages (created_at)
    WHERE status = 'analysis_completed' AND candidate_indexed_at IS NULL;

CREATE INDEX IF NOT EXISTS idx_processed_identity_conflict
    ON processed_messages (created_at)
    WHERE status = 'identity_conflict';

CREATE INDEX IF NOT EXISTS idx_processed_report_pending
    ON processed_messages (created_at)
    WHERE status = 'candidate_indexed';

-- Под ручную выборку `scripts/dry_run_recovery.py list` (симметрично
-- idx_processed_identity_conflict — та же причина: список для оператора,
-- старые сначала).
CREATE INDEX IF NOT EXISTS idx_processed_report_dry_run
    ON processed_messages (created_at)
    WHERE status = 'report_dry_run';
