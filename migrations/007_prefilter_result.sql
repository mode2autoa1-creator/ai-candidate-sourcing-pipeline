-- 007_prefilter_result.sql
-- Append-only: 001-006 не редактируются.
--
-- Аудит решения детерминированного префильтра (Phase 4, ADR-0009), которое
-- теперь реально принимает решение вместо downstream-заглушки Phase 3:
--
--   * prefilter_decision — enum PrefilterDecision ('reject'/'analyze'/
--     'strong_analyze'), не текст и не evidence. Определяет и статус строки
--     (terminal 'prefilter_rejected' уже был в CHECK 001_initial.sql, но до
--     сих пор не использовался никаким кодом — 'analyze'/'strong_analyze'
--     оба ведут в уже существующий 'pending_analysis');
--   * prefilter_signals — JSON-массив тегов найденных сигналов вида
--     "<категория>:<язык>:<фраза>" (filtering/prefilter.py). Фраза всегда —
--     точное совпадение из конечного whitelist config/filters.yaml (или
--     фиксированная константа "weak:experience_years"/"weak:contact"), НЕ
--     произвольный текст сообщения — PII/дословного текста здесь нет и быть
--     не может (requirement 3, SECURITY.md §5).
--
-- Обе колонки NULLABLE: у строк, ещё не дошедших до processing (status
-- 'received'), и у всех строк, вставленных до этой миграции, решения нет.
--
-- Простой ALTER TABLE ADD COLUMN достаточен (как в 006, в отличие от 004/005):
-- это НОВЫЕ колонки с собственным self-contained CHECK, а не расширение уже
-- существующего CHECK на status — SQLite такое поддерживает без пересборки
-- таблицы (проверено эмпирически: CHECK на новую ADD COLUMN применяется и
-- реально исполняется).

ALTER TABLE processed_messages ADD COLUMN prefilter_decision TEXT
    CHECK (prefilter_decision IS NULL OR prefilter_decision IN ('reject', 'analyze', 'strong_analyze'));

ALTER TABLE processed_messages ADD COLUMN prefilter_signals TEXT;
