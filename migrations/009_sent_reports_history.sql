-- 009_sent_reports_history.sql — append-only история отправок с cooldown (Phase 7.3).
-- 001-008 не редактируются (append-only).
--
-- Расхождение, зафиксированное, не решённое тихо в Phase 7.2 (`docs/phases/
-- phase-7.md`, «Открытый вопрос Phase 7.2»; докстринг
-- `services/report_delivery.py`): и `PROJECT_LOGIC §8` (таблица `sent_reports`),
-- и ADR-0008 описывают правило «если запись есть и `sent_at` свежее
-- `report_cooldown_days` — не отправляем», подразумевающее, что ПОСЛЕ
-- истечения cooldown повторная отправка становится возможной. Но старый
-- `UNIQUE (candidate_id, vacancy_id)` запрещал вторую строку для пары
-- НАВСЕГДА — без временного окна. Эта миграция реализует буквально
-- описанную политику (Phase 7.3 задача, requirement 1-3):
--
--   * `sent_reports` становится append-only историей: одна строка на КАЖДУЮ
--     попытку доставки для пары, а не одна строка на пару навсегда;
--   * одновременно разрешена ровно одна `pending`-попытка на пару — это
--     СТРУКТУРНЫЙ инвариант (не зависит от времени), поэтому выражен частичным
--     UNIQUE-индексом `idx_sent_reports_one_pending` (requirement 2), а не
--     проверкой в коде — тот же принцип, что и остальной дедуп в этом файле
--     («гонки ловит база, а не код», `storage/repositories.py`);
--   * повторный `claim` для пары с УЖЕ УСПЕШНОЙ (`status = 'sent'`) попыткой
--     свежее `report_cooldown_days` отклоняется — это ВРЕМЕННОЕ условие,
--     которое статический индекс выразить не может (нет способа закодировать
--     «`sent_at` > `now() - cooldown_days`» в структуре индекса), поэтому
--     проверяется предикатом `WHERE NOT EXISTS (...)` внутри того же
--     атомарного `INSERT ... SELECT` (не отдельным `SELECT`-before-`INSERT`:
--     это один SQL-оператор, а не гонка на два круговых пути) —
--     `storage/repositories.py::SentReportRepository.claim`.
--
-- SQLite не поддерживает ALTER TABLE для смены UNIQUE-констрейнта на
-- частичный индекс и добавление CHECK на новую колонку `status`, поэтому
-- пересборка таблицы — официальная процедура SQLite, тот же приём, что
-- 004/005/008.
--
-- Миграция данных (requirement 4, без потери): у старой схемы ровно одна
-- строка на пару (candidate_id, vacancy_id) — `telegram_message_id IS NULL`
-- означало «заклеймлено, не отправлено» (то же самое, что новый статус
-- `pending`); `telegram_message_id IS NOT NULL` означало «отправлено» (новый
-- статус `sent`). `fingerprint`/`error_code` не существовали в старой схеме —
-- переносятся как NULL (честно «неизвестно», а не придуманное значение).
-- `claimed_at` в старой схеме отдельно не хранился: `created_at` старой
-- строки — то же самое мгновение (`claim()` и в старой, и в новой схеме
-- вставляет строку РОВНО в момент захвата), поэтому переносится без потерь
-- точности как `claimed_at`.
--
-- Ни одна старая пара не может нарушить новый частичный индекс: старый
-- UNIQUE(candidate_id, vacancy_id) уже гарантировал не более одной строки на
-- пару ВСЕГО, значит не более одной `pending`-строки на пару после миграции —
-- заведомо меньше требуемого предела.

CREATE TABLE sent_reports_new (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_id        INTEGER NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    vacancy_id          TEXT NOT NULL,
    message_id          INTEGER NOT NULL,
    fingerprint         TEXT,             -- `CandidateReport.fingerprint`, Phase 7.1
    status              TEXT NOT NULL DEFAULT 'pending',
    telegram_message_id INTEGER,          -- NULL, пока не 'sent'
    sent_at             TEXT,             -- NULL, пока не 'sent'
    error_code          TEXT,             -- класс ошибки без текста/PII, только 'abandoned'
    claimed_at          TEXT NOT NULL,
    created_at          TEXT NOT NULL DEFAULT (datetime('now')),
    CHECK (status IN ('pending', 'sent', 'abandoned'))
);

INSERT INTO sent_reports_new
    (id, candidate_id, vacancy_id, message_id, fingerprint, status,
     telegram_message_id, sent_at, error_code, claimed_at, created_at)
SELECT
    id, candidate_id, vacancy_id, message_id, NULL,
    CASE WHEN telegram_message_id IS NOT NULL THEN 'sent' ELSE 'pending' END,
    telegram_message_id, sent_at, NULL, created_at, created_at
FROM sent_reports;

-- Переносим накопленный AUTOINCREMENT-максимум на новое имя ДО DROP (тот же
-- приём, что 004/005/008: наивная пересборка иначе позволила бы переиспользовать
-- id ранее существовавшей строки).
UPDATE sqlite_sequence
   SET seq = MAX(seq, COALESCE(
       (SELECT seq FROM sqlite_sequence WHERE name = 'sent_reports'), 0
   ))
 WHERE name = 'sent_reports_new';

DROP TABLE sent_reports;
ALTER TABLE sent_reports_new RENAME TO sent_reports;

-- Индексы жили на старой таблице и исчезли вместе с DROP.
-- `idx_sent_reports_sent_at` (002) — дословно то же самое, что было.
CREATE INDEX IF NOT EXISTS idx_sent_reports_sent_at
    ON sent_reports (sent_at DESC);

-- Requirement 2: структурный инвариант «одна pending-попытка на пару
-- одновременно» — база, не код.
CREATE UNIQUE INDEX IF NOT EXISTS idx_sent_reports_one_pending
    ON sent_reports (candidate_id, vacancy_id)
    WHERE status = 'pending';

-- Под горячий запрос claim(): проверка cooldown ищет последнюю 'sent'-строку
-- для конкретной пары.
CREATE INDEX IF NOT EXISTS idx_sent_reports_pair_status
    ON sent_reports (candidate_id, vacancy_id, status);
