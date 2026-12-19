-- 001_initial.sql — базовая схема.
-- Применяется один раз в транзакции своим runner'ом (ADR-0004). Alembic не используется.
-- Модель данных: PROJECT_LOGIC §15, ARCHITECTURE.md §4.

-- Источники из sources.yaml, зеркалируются в базу для FK и статистики.
CREATE TABLE IF NOT EXISTS sources (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    chat_id     INTEGER NOT NULL UNIQUE,
    category    TEXT,
    enabled     INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Курсор = «что мы ВИДЕЛИ». Двигается монотонно вперёд сразу после записи
-- строки в processed_messages и НИКОГДА не откатывается.
-- Что мы «обработали» — это processed_messages.status, отдельный механизм.
-- Совмещение этих двух понятий вешает поток на первом analysis_failed (G-05).
CREATE TABLE IF NOT EXISTS source_cursors (
    source_id            TEXT PRIMARY KEY REFERENCES sources(id) ON DELETE CASCADE,
    last_seen_message_id INTEGER NOT NULL DEFAULT 0,
    updated_at           TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Идемпотентность. Ключ (chat_id, message_id).
-- Live listener и catch-up намеренно пересекаются — дубль ловит UNIQUE, а не
-- координация между ними.
--
-- ВНИМАНИЕ: retention чистит original_text, но НИКОГДА не удаляет строку.
-- Удалённый ключ = повторный платный анализ при следующем catch-up (G-06).
CREATE TABLE IF NOT EXISTS processed_messages (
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
        'received', 'prefilter_rejected', 'pending_analysis', 'analysis_failed',
        'analysis_completed', 'report_pending', 'report_sent', 'report_failed'
    ))
);

-- Candidate Index: ВСЕ вероятные кандидаты. Это не база рекрутера (ADR-0007).
CREATE TABLE IF NOT EXISTS candidates (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_user_id      INTEGER UNIQUE,
    telegram_username     TEXT,
    name                  TEXT,
    roles_json            TEXT,
    skills_json           TEXT,
    industries_json       TEXT,
    location              TEXT,
    work_modes_json       TEXT,
    languages_json        TEXT,
    experience_years      REAL,
    contact_links_json    TEXT,
    profile_quality_score INTEGER,   -- считает Python по §9.4, не модель (ADR-0006)
    candidate_confidence  REAL,
    first_seen_at         TEXT NOT NULL DEFAULT (datetime('now')),
    last_seen_at          TEXT NOT NULL DEFAULT (datetime('now')),
    last_open_to_work_at  TEXT,
    status                TEXT NOT NULL DEFAULT 'probable_candidate',
    CHECK (status IN ('probable_candidate', 'uncertain', 'rejected_noise'))
);

-- Идентификаторы для дедупликации, по приоритету (PROJECT_LOGIC §10).
-- Слабый fuzzy-match НЕ должен автоматически объединять двух людей.
CREATE TABLE IF NOT EXISTS candidate_identifiers (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_id INTEGER NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    kind         TEXT NOT NULL,
    value        TEXT NOT NULL,
    confidence   REAL NOT NULL DEFAULT 1.0,
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (kind, value),
    CHECK (kind IN ('telegram_user_id', 'telegram_username', 'email', 'linkedin', 'phone'))
);

-- История публикаций одного человека, в том числе в разных чатах.
CREATE TABLE IF NOT EXISTS candidate_messages (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_id  INTEGER NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    source_id     TEXT NOT NULL REFERENCES sources(id),
    chat_id       INTEGER NOT NULL,
    message_id    INTEGER NOT NULL,
    original_text TEXT,
    message_url   TEXT,
    published_at  TEXT,
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (chat_id, message_id)
);

-- Результат скоринга. relevance и coverage хранятся РАЗДЕЛЬНО (ADR-0005):
-- схлопнуть в одно число нельзя — обратно не восстановить, а калибровка
-- требует обеих величин.
CREATE TABLE IF NOT EXISTS vacancy_matches (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_id    INTEGER NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    vacancy_id      TEXT NOT NULL,
    message_id      INTEGER NOT NULL,
    relevance       INTEGER NOT NULL,
    coverage        INTEGER NOT NULL,
    scoring_version TEXT NOT NULL,
    matched_json    TEXT,
    conflicts_json  TEXT,
    unknown_json    TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (candidate_id, vacancy_id, message_id),
    CHECK (relevance BETWEEN 0 AND 100),
    CHECK (coverage  BETWEEN 0 AND 100)
);

-- Talent Pool: только прошедшие quality gate (ADR-0007).
-- message_class='candidate' НЕ означает попадания сюда.
CREATE TABLE IF NOT EXISTS talent_pool (
    candidate_id          INTEGER PRIMARY KEY REFERENCES candidates(id) ON DELETE CASCADE,
    recommended_roles_json TEXT,
    reason                TEXT,
    quality_score         INTEGER NOT NULL,
    status                TEXT NOT NULL DEFAULT 'active',
    saved_at              TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at            TEXT NOT NULL DEFAULT (datetime('now')),
    CHECK (status IN ('active', 'possibly_inactive', 'archived'))
);

-- Антидубль отчётов (ADR-0008). Ключ по КАНДИДАТУ и ВАКАНСИИ, а не по сообщению:
-- один человек публикуется в нескольких источниках, и это основной сценарий.
-- Строка пишется ДО отправки, в той же транзакции, что и решение.
CREATE TABLE IF NOT EXISTS sent_reports (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_id        INTEGER NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    vacancy_id          TEXT NOT NULL,
    message_id          INTEGER NOT NULL,
    telegram_message_id INTEGER,      -- NULL пока не отправлено
    sent_at             TEXT,
    created_at          TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (candidate_id, vacancy_id)
);

-- Replay protection для HMAC (ADR-0011).
CREATE TABLE IF NOT EXISTS webhook_nonces (
    nonce      TEXT PRIMARY KEY,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Heartbeat, срабатывание лимитов, ошибки. Основа healthcheck.
CREATE TABLE IF NOT EXISTS system_events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type   TEXT NOT NULL,
    payload_json TEXT,
    created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);
