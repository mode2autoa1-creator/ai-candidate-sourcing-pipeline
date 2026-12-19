-- 003_retention_index.sql — индекс под retention-запрос (G-06, BUILD_SPEC §13.6.1).
-- Батч-очистка выбирает сообщения с ещё не очищенным original_text старше cutoff:
-- WHERE original_text IS NOT NULL AND published_at < ? ORDER BY published_at LIMIT ?
-- Частичный индекс: строки с уже очищенным content (большинство со временем) в
-- него не попадают — индекс не растёт вместе с историей, только с очередью на очистку.
CREATE INDEX IF NOT EXISTS idx_processed_retention
    ON processed_messages (published_at)
    WHERE original_text IS NOT NULL;
