-- 010_candidate_index_claim_status.sql
-- Append-only: 001-009 не редактируются.
--
-- Интеграция Candidate Index в post-analysis pipeline: строки `analysis_completed`
-- с `message_class == "candidate"` и `candidate_confidence >= 0.60` (`PROJECT_LOGIC
-- §9.3`) проходят через `services/candidate_index_worker.py`, который вызывает
-- `CandidateIndexService.upsert` (`services/candidate_index.py`) и записывает
-- результат сюда же, в `processed_messages` — свой claim-статус и свои колонки,
-- тем же приёмом, что 008 развело ingestion- и analysis-конвейеры («не смешивать
-- attempts/status/error_code разных конвейеров одной строки»).
--
-- Дизайн (важно для понимания WHERE-условий в `storage/repositories.py`):
--
--   * успешное завершение НЕ уводит строку в новый терминальный статус — она
--     возвращается в УЖЕ существующий канонический `analysis_completed`
--     (задача явно просила: «перевести сообщение в существующий канонический
--     success-статус», не изобретать новый). Маркер «эта строка уже прошла
--     Candidate Index» — новая колонка `candidate_indexed_at` (не NULL) и,
--     при успехе, `candidate_id` (не NULL);
--   * `candidate_indexed_at IS NULL` — это ЕДИНСТВЕННОЕ условие, по которому
--     воркер выбирает строки для рассмотрения (`status = 'analysis_completed'
--     AND candidate_indexed_at IS NULL`). Оно верно как для «ещё не
--     рассмотрена», так и для «рассмотрена, ниже порога 0.60 — сознательно
--     пропущена» (в этом случае `candidate_indexed_at` тоже проставляется, но
--     `candidate_id` остаётся NULL) — без этого разделения строки ниже порога
--     пересканировались бы КАЖДЫЙ тик воркера НАВСЕГДА и, будучи самыми
--     старыми (`ORDER BY created_at`), вытесняли бы из LIMIT-порции реально
--     подходящие новые строки (голодание очереди);
--   * `indexing_candidate` — переходный claim-статус (`analysis_completed` →
--     `indexing_candidate` → `analysis_completed`/`identity_conflict`),
--     симметричен `analyzing` (008): атомарно защищает от повторного вызова
--     `CandidateIndexService.upsert` для одной и той же строки, пока первый
--     вызов ещё не разрешился (requirement «не создавать дубль при
--     concurrency»). Нужен только на время самого вызова `upsert` (единственная
--     точка, где есть await между чтением и записью строки) — решение «ниже
--     порога 0.60, пропустить» разрешается ОДНИМ атомарным UPDATE без
--     промежуточного claim (нет await между проверкой и записью);
--   * `identity_conflict` — новый терминальный статус (задача называет его
--     явно): `CandidateIdentityConflictError` из `services/candidate_index.py`
--     — типизированный, без автоматического разрешения (requirement «конфликт
--     идентификаторов никогда не разрешается автоматически»). `candidate_id`
--     остаётся NULL — конфликт означает, что мы НЕ решили, к какому кандидату
--     относится сообщение;
--   * сбой (SQLite/непредвиденное исключение) во время `indexing_candidate`
--     возвращает строку в `analysis_completed` С `candidate_indexed_at`,
--     остающимся NULL (не проставляется) — строка снова видна следующему
--     проходу воркера (requirement «безопасный retry»), `candidate_index_
--     attempts`/`candidate_index_error_code` — аудит попытки, тем же приёмом,
--     что `analysis_attempts`/`analysis_error_code` (008), но БЕЗ terminal-по-
--     исчерпанию-попыток семантики: в отличие от analysis (внешний, платный
--     DeepSeek-вызов), Candidate Index — чисто локальная SQLite-операция,
--     повторять её неограниченно безопасно и дёшево; жёсткий предел здесь не
--     заводился без явного запроса задачи (см. PROJECT_STATE.md — предложена
--     как альтернатива, не внедрена без согласования).
--
-- Новые колонки:
--   candidate_id                 — FK на candidates, NULL пока не решено
--                                   (или решено как identity_conflict/
--                                   below-threshold-skip).
--   candidate_index_attempts     — счётчик НЕПРЕДВИДЕННЫХ сбоев (не порога и
--                                   не конфликта — оба разрешаются с первой
--                                   попытки), аудит, не gate на terminal.
--   candidate_index_error_code   — класс последнего сбоя ИЛИ
--                                   'CandidateIdentityConflictError' на
--                                   identity_conflict, без текста (SECURITY.md §5).
--   candidate_index_conflict_ids — JSON-массив int `candidate_id` (внутренние
--                                   PK, НЕ PII), с которыми конфликтует эта
--                                   строка — для ручного разбора (requirement
--                                   «выборка identity_conflict для будущего
--                                   ручного разрешения»), NULL вне identity_conflict.
--   candidate_indexed_at         — когда этот шаг разрешился (успех ИЛИ
--                                   identity_conflict ИЛИ below-threshold-skip),
--                                   NULL пока не рассмотрена или после сбоя
--                                   (см. выше). Отдельно от `analyzed_at`
--                                   (Phase 5) — тот же принцип раздельных
--                                   меток разных конвейеров, что и везде в
--                                   этом файле.
--
-- Новый статус расширяет CHECK на `status` — SQLite не поддерживает ALTER
-- TABLE ... ADD CONSTRAINT, поэтому пересборка таблицы, тот же приём, что
-- 004/005/008/009.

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
    created_at               TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (chat_id, message_id),
    CHECK (status IN (
        'received', 'processing', 'ingestion_failed', 'prefilter_rejected',
        'pending_analysis', 'analyzing', 'analysis_failed', 'analysis_completed',
        'indexing_candidate', 'identity_conflict',
        'report_pending', 'report_sent', 'report_failed'
    ))
);

INSERT INTO processed_messages_new (
    id, source_id, chat_id, message_id, message_hash, original_text,
    published_at, processed_at, status, error_code, attempts,
    author_telegram_user_id, author_username, author_display_name,
    url, has_attachment, prefilter_decision, prefilter_signals,
    analysis_attempts, analysis_error_code, analysis_result, analyzed_at,
    created_at
)
SELECT
    id, source_id, chat_id, message_id, message_hash, original_text,
    published_at, processed_at, status, error_code, attempts,
    author_telegram_user_id, author_username, author_display_name,
    url, has_attachment, prefilter_decision, prefilter_signals,
    analysis_attempts, analysis_error_code, analysis_result, analyzed_at,
    created_at
FROM processed_messages;

-- Тот же приём, что 004/005/008/009: перенести исторический high-water-mark
-- AUTOINCREMENT, а не пересчитывать его из MAX(id) скопированных строк.
UPDATE sqlite_sequence
   SET seq = MAX(seq, COALESCE((SELECT seq FROM sqlite_sequence WHERE name = 'processed_messages'), 0))
 WHERE name = 'processed_messages_new';

DROP TABLE processed_messages;
ALTER TABLE processed_messages_new RENAME TO processed_messages;

CREATE INDEX IF NOT EXISTS idx_processed_status ON processed_messages (status, created_at);
CREATE INDEX IF NOT EXISTS idx_processed_source_msg ON processed_messages (source_id, message_id DESC);
CREATE INDEX IF NOT EXISTS idx_processed_retention ON processed_messages (published_at) WHERE original_text IS NOT NULL;

-- Под горячий запрос воркера: `status = 'analysis_completed' AND
-- candidate_indexed_at IS NULL ORDER BY created_at LIMIT ?` — общий индекс
-- `idx_processed_status (status, created_at)` уже покрывает `status`+сортировку,
-- но не умеет отфильтровать `candidate_indexed_at IS NULL` без полного скана
-- совпадений по статусу (после того как параллельно растёт и history полностью
-- индексированных analysis_completed строк). Частичный индекс — тот же приём,
-- что `idx_processed_retention` (001) и `idx_sent_reports_one_pending` (009).
CREATE INDEX IF NOT EXISTS idx_processed_candidate_index_pending
    ON processed_messages (created_at)
    WHERE status = 'analysis_completed' AND candidate_indexed_at IS NULL;

-- Под выборку identity_conflict для ручного разбора (requirement 6).
CREATE INDEX IF NOT EXISTS idx_processed_identity_conflict
    ON processed_messages (created_at)
    WHERE status = 'identity_conflict';
