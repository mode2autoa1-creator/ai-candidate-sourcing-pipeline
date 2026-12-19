-- 004_processing_claim_status.sql — статус 'processing' для атомарного claim
-- перед downstream-обработкой (Phase 3, offline-resilience ingestion).
--
-- Существующих 8 статусов объективно недостаточно: ни один не различает
-- «доступно для попытки» (status='received') и «прямо сейчас обрабатывается
-- каким-то воркером» (claim занят, второй воркер обязан пропустить). Без
-- этого различия периодический retry и обычная доставка (live/catch-up)
-- могли бы одновременно вызвать downstream дважды для одной и той же строки.
--
-- SQLite не поддерживает ALTER TABLE ... ADD CONSTRAINT для CHECK, поэтому
-- статус добавляется пересозданием таблицы — официальная процедура SQLite
-- для смены схемы (docs: "Making Other Kinds Of Table Schema Changes").
-- 001/002/003 не редактируются (миграции append-only).
--
-- Данные копируются как есть. foreign_keys не трогаем: processed_messages
-- ссылается НА sources (не наоборот), ничего не ссылается на
-- processed_messages, а копия по построению валидна (была валидна в старой
-- таблице, sources не меняется).
--
-- AUTOINCREMENT: наивная пересборка сбросила бы sqlite_sequence на MAX(id)
-- скопированных строк, а не на исторический максимум — это позволило бы
-- переиспользовать id ранее удалённой строки (гарантию AUTOINCREMENT против
-- переиспользования id). У processed_messages сегодня строки не удаляются
-- (retention чистит только original_text, G-06), но миграция не должна
-- полагаться на это молча — старый sqlite_sequence перенесён явно.

CREATE TABLE processed_messages_new (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id     TEXT NOT NULL REFERENCES sources(id),
    chat_id       INTEGER NOT NULL,
    message_id    INTEGER NOT NULL,
    message_hash  TEXT,
    original_text TEXT,              -- NULL после retention, строка остаётся
    published_at  TEXT,
    processed_at  TEXT,
    status        TEXT NOT NULL DEFAULT 'received',
    error_code    TEXT,
    attempts      INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (chat_id, message_id),
    CHECK (status IN (
        'received', 'processing', 'prefilter_rejected', 'pending_analysis',
        'analysis_failed', 'analysis_completed', 'report_pending',
        'report_sent', 'report_failed'
    ))
);

INSERT INTO processed_messages_new
    (id, source_id, chat_id, message_id, message_hash, original_text,
     published_at, processed_at, status, error_code, attempts, created_at)
SELECT
    id, source_id, chat_id, message_id, message_hash, original_text,
    published_at, processed_at, status, error_code, attempts, created_at
FROM processed_messages;

-- Переносим накопленный AUTOINCREMENT-максимум на новое имя ДО DROP, пока
-- старая запись sqlite_sequence ещё жива. UPDATE (не INSERT OR REPLACE):
-- копирующий INSERT выше уже лениво завёл свою запись sqlite_sequence для
-- processed_messages_new, а name там не UNIQUE — INSERT OR REPLACE не нашёл
-- бы конфликт и оставил бы задвоенную запись (проверено вручную на fixture).
UPDATE sqlite_sequence
   SET seq = MAX(seq, COALESCE(
       (SELECT seq FROM sqlite_sequence WHERE name = 'processed_messages'), 0
   ))
 WHERE name = 'processed_messages_new';

DROP TABLE processed_messages;
ALTER TABLE processed_messages_new RENAME TO processed_messages;

-- Индексы жили на старой таблице и исчезли вместе с DROP — пересоздаём
-- дословно то же самое, что было в 002/003.
CREATE INDEX IF NOT EXISTS idx_processed_status
    ON processed_messages (status, created_at);

CREATE INDEX IF NOT EXISTS idx_processed_source_msg
    ON processed_messages (source_id, message_id DESC);

CREATE INDEX IF NOT EXISTS idx_processed_retention
    ON processed_messages (published_at)
    WHERE original_text IS NOT NULL;
