-- 002_indexes.sql — индексы под реальные запросы.
-- Индекс добавляется под конкретный запрос, а не «на всякий случай»:
-- лишний индекс замедляет запись и раздувает файл.

-- Воркер повтора: выбрать сообщения, застрявшие в незавершённых статусах.
-- Основной горячий запрос фонового цикла.
CREATE INDEX IF NOT EXISTS idx_processed_status
    ON processed_messages (status, created_at);

-- Catch-up: последний виденный message_id по источнику.
CREATE INDEX IF NOT EXISTS idx_processed_source_msg
    ON processed_messages (source_id, message_id DESC);

-- Дедупликация: поиск кандидата по идентификатору.
CREATE INDEX IF NOT EXISTS idx_identifiers_lookup
    ON candidate_identifiers (kind, value);

-- Дедупликация по username (нижний приоритет, чем user_id).
CREATE INDEX IF NOT EXISTS idx_candidates_username
    ON candidates (telegram_username)
    WHERE telegram_username IS NOT NULL;

-- Retention и отчёт /last: свежие кандидаты.
CREATE INDEX IF NOT EXISTS idx_candidates_last_seen
    ON candidates (last_seen_at DESC);

-- История публикаций кандидата.
CREATE INDEX IF NOT EXISTS idx_candidate_messages_candidate
    ON candidate_messages (candidate_id, published_at DESC);

-- Совпадения по кандидату.
CREATE INDEX IF NOT EXISTS idx_matches_candidate
    ON vacancy_matches (candidate_id, created_at DESC);

-- Калибровка: разбор результатов по вакансии и порогам.
CREATE INDEX IF NOT EXISTS idx_matches_vacancy
    ON vacancy_matches (vacancy_id, relevance DESC);

-- Проверка cooldown перед отправкой отчёта (ADR-0008).
-- UNIQUE(candidate_id, vacancy_id) уже даёт индекс для поиска,
-- этот — для запросов «что отправляли за последние N дней».
CREATE INDEX IF NOT EXISTS idx_sent_reports_sent_at
    ON sent_reports (sent_at DESC);

-- Чистка протухших nonce по TTL.
CREATE INDEX IF NOT EXISTS idx_nonces_created
    ON webhook_nonces (created_at);

-- Healthcheck: последний heartbeat нужного типа.
CREATE INDEX IF NOT EXISTS idx_events_type_created
    ON system_events (event_type, created_at DESC);
