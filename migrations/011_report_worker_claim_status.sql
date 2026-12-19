-- 011_report_worker_claim_status.sql
-- Append-only: 001-010 не редактируются.
--
-- Report Worker: отдельный конвейер, читающий ТОЛЬКО `candidate_indexed`
-- (новый терминальный статус успеха Candidate Index — заменяет прежнее
-- поведение `migrations/010_...`, где успех оставался на `analysis_completed`).
-- Владелец явно попросил развести их: «после успешной индексации сообщение
-- должно переходить из analysis_completed в явный статус candidate_indexed,
-- чтобы оно не выбиралось повторно и не смешивалось с уже обработанными».
--
-- ## Разбор существующих `report_*`-статусов (владелец явно попросил
-- ## остановиться и показать противоречие, если оно есть, ДО миграции)
--
-- `report_pending`/`report_sent`/`report_failed` уже были в CHECK с
-- `001_initial.sql` — форвард-объявлены под будущий Report-конвейер
-- (`services/report_delivery.py::DownstreamStatus`, докстринг: «добавлены
-- здесь заранее, потому что тип один на все будущие downstream, а не потому
-- что их кто-то уже возвращает»), но НИКЕМ не записывались до этой миграции.
-- Настоящая задача требует ЧЕТЫРЕ разных исхода (not-eligible / suppressed /
-- pending-manual-recovery / sent), а зарезервировано было три слота:
--
--   * `report_pending` — ТОЧНОЕ совпадение с «claim создан, отправка не
--     подтверждена»: то же самое имя и та же семантика, что уже несёт
--     `sent_reports.status = 'pending'` (Phase 7.3). Переиспользован как есть;
--   * `report_sent` — ТОЧНОЕ совпадение с «подтверждённая отправка», тот же
--     принцип. Переиспользован как есть;
--   * `report_failed` — НЕ имеет точного эквивалента ни для одного из
--     оставшихся двух исходов («не подходит по gate» и «cooldown/duplicate»).
--     Called «failed» неявно подразумевает техническую неудачу с уместным
--     авто-retry (симметрично `analysis_failed`/`ingestion_failed`) — но ни
--     «не подходит по gate», ни «suppressed по cooldown/дублю» такой
--     неудачей не являются (это детерминированные бизнес-решения, не сбои);
--     а называть ТАК ЖЕ неподтверждённую отправку («claim создан, но мы не
--     знаем, дошло ли») было бы прямо опасно — `services/report_delivery.py`
--     уже документирует принцип «никогда не подразумевай "safe to retry" для
--     возможно уже отправленного отчёта» (ADR-0008). Использование
--     `report_failed» для любого из этих случаев исказило бы уже
--     установленное значение имени. Поэтому `report_failed` остаётся
--     ЗАРЕЗЕРВИРОВАННЫМ, НО НЕИСПОЛЬЗУЕМЫМ этим конвейером — не
--     противоречие, требующее остановки (владелец уже разрешил добавлять
--     недостающие статусы: «необходимых итоговых report-статусов, если
--     точных эквивалентов ещё нет»), просто у него нет точного эквивалента.
--     Добавлены два новых, названных буквально словами задачи:
--   * `report_not_eligible` (новый) — «не подходит по gate»
--     (`matching/report_decision.py::SendDecision.reason` —
--     `NOT_A_CANDIDATE`/`LOW_CANDIDATE_CONFIDENCE`/`NO_ELIGIBLE_VACANCY`,
--     `services/report_delivery.py::SKIPPED_NOT_ELIGIBLE`);
--   * `report_suppressed` (новый) — «cooldown/duplicate»
--     (`services/report_delivery.py::SKIPPED_DUPLICATE` — обе причины отказа
--     `SentReportRepository.claim`, дедуп на этом уровне УЖЕ не различает их,
--     см. докстринг `DeliveryOutcome`, не изобретено здесь).
--
-- `reporting` — переходный claim-статус (`candidate_indexed` → `reporting` →
-- один из четырёх исходов выше), симметричен `analyzing`/`indexing_candidate`.
--
-- ## `sent_reports` остаётся источником истины (requirement задачи)
--
-- `processed_messages.status` — денормализованное, message-driven отражение
-- исхода ОДНОЙ попытки `ReportDeliveryService.deliver`, для воркера этого
-- конвейера (что рассмотрено, что нет). Оно НЕ хранит `sent_reports.id`
-- (никакого нового FK-столбца) — операторское восстановление зависших
-- `pending`-попыток по-прежнему идёт через `SentReportRepository.list_pending`/
-- `scripts/report_recovery.py` (Phase 7.3, уже существует), не через эту
-- таблицу. `report_pending` здесь НИКОГДА не запускает автоматический повтор:
-- `list_report_retryable` (см. `storage/repositories.py`) выбирает только
-- `status = 'candidate_indexed'` — раз строка ушла в любой из четырёх
-- терминальных статусов ниже, воркер её больше не видит.
--
-- ## Восстановление после краха (`recover_interrupted_reporting`)
--
-- Строка, застрявшая в `reporting` (крах процесса ВНУТРИ вызова `deliver`,
-- который сам держит `reporting` на всё время своей работы, включая сетевой
-- вызов n8n через `sender.send`) восстанавливается ВСЕГДА в `report_pending`,
-- НИКОГДА обратно в `candidate_indexed` для авто-retry. Обоснование —
-- буквально принцип из `services/report_delivery.py` («Из двух зол...
-- пропущенный или неподтверждённый отчёт — восстановимая проблема..., а
-- дублирующий отчёт рекрутёру — нет»): мы не можем дёшево отличить «крах
-- произошёл ДО того, как sent_reports.claim закоммитился» (в этом случае
-- авто-retry был бы безопасен) от «крах произошёл ВНУТРИ/ПОСЛЕ отправки»
-- (в этом случае авто-retry рискует вторым сообщением тому же рекрутёру) —
-- поэтому всегда выбирается безопасный вариант, требующий ручной проверки.
--
-- Новые колонки:
--   report_attempts     — счётчик НЕПРЕДВИДЕННЫХ сбоев ДО вызова `deliver`
--                          (например, сбой SQLite на самом claim) — единственный
--                          случай, где авто-retry безопасен (ничего не
--                          заклеймлено в sent_reports), симметрично
--                          candidate_index_attempts. НЕ увеличивается для
--                          report_pending/report_sent/report_not_eligible/
--                          report_suppressed — это терминальные исходы одной
--                          попытки, не retry-цикл.
--   report_error_code   — класс исключения (SECURITY.md §5, без текста):
--                          либо сбой ДО deliver (спарен с report_attempts,
--                          строка возвращается в candidate_indexed), либо
--                          класс исключения `sender.send` ПОСЛЕ claim (спарен
--                          с терминальным report_pending), либо
--                          PROCESS_INTERRUPTED_ERROR_CODE при восстановлении.
--   report_skip_reason  — `SendDecision.reason` (безопасная константа, не
--                          PII: NOT_A_CANDIDATE/LOW_CANDIDATE_CONFIDENCE/
--                          NO_ELIGIBLE_VACANCY), только при report_not_eligible.
--   reported_at          — когда этот шаг разрешился (любой из четырёх
--                          терминальных исходов) — аудит/наблюдаемость,
--                          симметрично analyzed_at/candidate_indexed_at. НЕ
--                          используется для фильтрации выборки (в отличие от
--                          candidate_indexed_at) — здесь в этом нет нужды:
--                          каждый исход уводит строку с `candidate_indexed`
--                          на другой статус, голодания очереди быть не может.
--
-- SQLite не поддерживает ALTER TABLE ... ADD CONSTRAINT — пересборка
-- таблицы, тот же приём, что 004/005/008/009/010.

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
        'report_pending', 'report_sent', 'report_failed'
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

-- Под горячий запрос Report Worker: `status = 'candidate_indexed' ORDER BY
-- created_at LIMIT ?` — без марк-колонки типа `candidate_indexed_at`, т.к.
-- каждый исход этого конвейера уводит строку с `candidate_indexed` на другой
-- статус (см. докстринг выше — здесь нет риска голодания очереди).
CREATE INDEX IF NOT EXISTS idx_processed_report_pending
    ON processed_messages (created_at)
    WHERE status = 'candidate_indexed';
