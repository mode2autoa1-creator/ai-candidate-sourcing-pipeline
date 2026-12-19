-- 005_author_and_ingestion_failed_status.sql
-- Append-only: 001-004 не редактируются.
--
-- Два родственных изменения к processed_messages, оба требуют пересборки
-- таблицы (SQLite не поддерживает ALTER TABLE ... ADD CONSTRAINT для CHECK;
-- колонки без CHECK можно было бы добавить обычным ADD COLUMN, но раз рядом
-- всё равно нужна пересборка под статус — делаем оба изменения одной
-- пересборкой, а не двумя миграциями подряд):
--
-- 1. author_telegram_user_id / author_username / author_display_name —
--    минимальный AuthorMetadata (те же три поля, что domain.models.
--    AuthorMetadata уже нормализует из публичных данных Telegram). Нужен для
--    точного восстановления SourceMessage при retry/перезапуске —
--    reconstruct раньше всегда подставлял пустого автора. Ничего сверх уже
--    проходящего через normalize.py публично — не новый источник PII.
--
-- 2. status 'ingestion_failed' — терминальный статус для строки, исчерпавшей
--    max_attempts на уровне ingestion-retry (claim/downstream). Отдельный от
--    'analysis_failed' (Phase 4+: контентная причина отказа модели) —
--    'ingestion_failed' про транспорт/доступность downstream, не про
--    содержимое сообщения.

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
    created_at               TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (chat_id, message_id),
    CHECK (status IN (
        'received', 'processing', 'ingestion_failed', 'prefilter_rejected',
        'pending_analysis', 'analysis_failed', 'analysis_completed',
        'report_pending', 'report_sent', 'report_failed'
    ))
);

INSERT INTO processed_messages_new (
    id, source_id, chat_id, message_id, message_hash, original_text,
    published_at, processed_at, status, error_code, attempts, created_at
)
SELECT
    id, source_id, chat_id, message_id, message_hash, original_text,
    published_at, processed_at, status, error_code, attempts, created_at
FROM processed_messages;

-- Тот же приём, что 004: перенести исторический high-water-mark AUTOINCREMENT,
-- а не пересчитывать его из MAX(id) скопированных строк (иначе можно
-- переиспользовать id ранее удалённой строки).
UPDATE sqlite_sequence
   SET seq = MAX(seq, COALESCE((SELECT seq FROM sqlite_sequence WHERE name = 'processed_messages'), 0))
 WHERE name = 'processed_messages_new';

DROP TABLE processed_messages;
ALTER TABLE processed_messages_new RENAME TO processed_messages;

CREATE INDEX IF NOT EXISTS idx_processed_status ON processed_messages (status, created_at);
CREATE INDEX IF NOT EXISTS idx_processed_source_msg ON processed_messages (source_id, message_id DESC);
CREATE INDEX IF NOT EXISTS idx_processed_retention ON processed_messages (published_at) WHERE original_text IS NOT NULL;
