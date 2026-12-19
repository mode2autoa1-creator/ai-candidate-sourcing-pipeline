-- 015_analysis_fair_selection_index.sql
-- Append-only: 001-014 не редактируются.
--
-- Поддерживает ADR-0014 (справедливый round-robin вместо глобального FIFO
-- в `ProcessedMessageRepository.list_analysis_retryable`): запрос ранжирует
-- строки `ROW_NUMBER() OVER (PARTITION BY source_id ORDER BY created_at)`
-- внутри `status = 'pending_analysis'`. Существующий `idx_processed_status
-- (status, created_at)` (`002_indexes.sql`) упорядочивает по `created_at`
-- ГЛОБАЛЬНО, не группируя по `source_id`, — SQLite всё равно обязан
-- досортировать отфильтрованный набор во временный B-tree перед вычислением
-- оконной функции. Частичный индекс — тот же приём, что
-- `idx_processed_retention` (001)/`idx_processed_candidate_index_pending`
-- (010): покрывает только нужный статус, не весь диапазон значений `status`.
--
-- Чисто аддитивная миграция — новый индекс, без изменения схемы таблицы,
-- без rebuild-блока `processed_messages_new`. Если следующая миграция
-- когда-нибудь ребилдит `processed_messages` (как 005/006/007/008/010/011/
-- 012/014 уже делали ради добавления колонок), этот индекс нужно
-- пересоздать вместе с остальными частичными индексами — тем же приёмом,
-- каким `idx_processed_retention` копируется в каждый такой rebuild.
--
-- Обоснование индекса именно сейчас, а не «добавим, когда понадобится»:
-- `pending_analysis` для целевого масштаба обычно однозначные/двузначные
-- количества строк, но 2026-08-04 уже доказал, что один источник без
-- `seed_cursor` может забросить туда тысячи строк одним проходом — и
-- предстоящий (ADR-0014) requeue части исторических `analysis_failed`
-- строк сам по себе разово увеличивает `pending_analysis`. Индекс,
-- защищающий именно от большого бэклога, не должен предполагать, что
-- бэклог останется маленьким.

CREATE INDEX IF NOT EXISTS idx_processed_pending_analysis_source
    ON processed_messages (source_id, created_at)
    WHERE status = 'pending_analysis';
