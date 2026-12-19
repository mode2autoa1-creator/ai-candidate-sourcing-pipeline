-- 008_analysis_claim_status.sql
-- Append-only: 001-007 не редактируются.
--
-- Phase 5, второй шаг: offline analysis-worker для строк `pending_analysis`.
-- Требование задачи: не смешивать analysis attempts/status/error_code с
-- ingestion-retry (`attempts`/`error_code`/статусы `received`/`processing`/
-- `ingestion_failed`, которыми управляет `services/ingestion.py` и только
-- он). Без отдельного набора колонок и отдельного claim-статуса это было бы
-- неизбежно: reuse `processing`/`attempts` для анализа означал бы, что
-- `IngestionPipeline.recover_interrupted`/`list_retryable` (Phase 3, уже
-- протестированы против СВОЕЙ семантики — транспортный отказ downstream, не
-- отказ анализа) начали бы видеть и трогать analysis-in-flight строки чужими
-- правилами (свой `max_attempts`, свой terminal `ingestion_failed`) — тихая
-- порча состояния, а не баг, который сразу заметен.
--
-- Два изменения одной пересборкой (тот же приём и обоснование, что 005:
-- «раз рядом всё равно нужна пересборка под статус — делаем оба изменения
-- одной пересборкой, а не двумя миграциями подряд»):
--
--   1. новый статус 'analyzing' — расширяет уже существующий CHECK на
--      status, поэтому ADD COLUMN (как в 006/007) не годится: SQLite не
--      поддерживает ALTER TABLE ... ADD CONSTRAINT, только пересборка
--      таблицы (официальная процедура SQLite, та же, что 004/005);
--   2. analysis_attempts / analysis_error_code / analysis_result /
--      analyzed_at — отдельные от ingestion колонки со своей собственной
--      семантикой:
--        * analysis_attempts (INTEGER NOT NULL DEFAULT 0) — сколько раз
--          `N8nAnalysisClient.analyze()` вызывался и не завершился успехом
--          ДЛЯ ЭТОЙ строки. Симметрична `attempts`, но считает СВОЁ.
--        * analysis_error_code (TEXT) — класс исключения последней неудачи
--          анализа (`N8nConnectionError`/`N8nUpstreamError`/...), НЕ текст
--          (SECURITY.md §5 — тот же приём, что `error_code`).
--        * analysis_result (TEXT) — провалидированный `AnalysisResponse`
--          (JSON, `model_dump_json()`), записывается ОДИН раз при переходе
--          в `analysis_completed`. Уже прошёл Pydantic-границу
--          `integrations/` (PROJECT_RULES §4) и проверку принадлежности
--          `vacancy_id` отправленному набору вакансий — сюда не попадает
--          непровалидированный ответ модели.
--        * analyzed_at (TEXT) — когда решился анализ (успех или окончательный
--          отказ); отдельно от `processed_at` (тот уже занят ingestion-
--          переходом `processing -> status`, Phase 3/4) — тот же принцип
--          раздельных меток, что и для attempts/error_code.
--
-- Существующий индекс `idx_processed_status (status, created_at)` уже
-- покрывает выборку `WHERE status = 'pending_analysis' ORDER BY created_at`
-- (то же самое применение, для которого он изначально заведён в 002/003 —
-- «воркер повтора», теперь ещё для одного воркера) — новый индекс не нужен.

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
    analyzed_at              TEXT,
    created_at               TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (chat_id, message_id),
    CHECK (status IN (
        'received', 'processing', 'ingestion_failed', 'prefilter_rejected',
        'pending_analysis', 'analyzing', 'analysis_failed', 'analysis_completed',
        'report_pending', 'report_sent', 'report_failed'
    ))
);

INSERT INTO processed_messages_new (
    id, source_id, chat_id, message_id, message_hash, original_text,
    published_at, processed_at, status, error_code, attempts,
    author_telegram_user_id, author_username, author_display_name,
    url, has_attachment, prefilter_decision, prefilter_signals, created_at
)
SELECT
    id, source_id, chat_id, message_id, message_hash, original_text,
    published_at, processed_at, status, error_code, attempts,
    author_telegram_user_id, author_username, author_display_name,
    url, has_attachment, prefilter_decision, prefilter_signals, created_at
FROM processed_messages;

-- Тот же приём, что 004/005: перенести исторический high-water-mark
-- AUTOINCREMENT, а не пересчитывать его из MAX(id) скопированных строк.
UPDATE sqlite_sequence
   SET seq = MAX(seq, COALESCE((SELECT seq FROM sqlite_sequence WHERE name = 'processed_messages'), 0))
 WHERE name = 'processed_messages_new';

DROP TABLE processed_messages;
ALTER TABLE processed_messages_new RENAME TO processed_messages;

CREATE INDEX IF NOT EXISTS idx_processed_status ON processed_messages (status, created_at);
CREATE INDEX IF NOT EXISTS idx_processed_source_msg ON processed_messages (source_id, message_id DESC);
CREATE INDEX IF NOT EXISTS idx_processed_retention ON processed_messages (published_at) WHERE original_text IS NOT NULL;
