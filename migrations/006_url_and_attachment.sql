-- 006_url_and_attachment.sql
-- Append-only: 001-005 не редактируются.
--
-- Два последних неперсистентных поля SourceMessage: url и has_attachment.
-- Без них retry/перезапуск восстанавливал сообщение с url=None и
-- has_attachment=False по умолчанию, даже если исходное сообщение было
-- вложением или имело ссылку — тихое искажение данных для downstream.
--
-- Оба поля — простые колонки без CHECK/UNIQUE, поэтому (в отличие от 004/005)
-- обычный ALTER TABLE ... ADD COLUMN достаточен, пересборка таблицы не нужна:
--
--   * url — та же нормализованная ссылка (telethon.utils.resolve_id,
--     telegram/telethon_client.py::_build_url), что уже есть в SourceMessage.url;
--     сырых объектов Telethon здесь нет и не будет (требование 5);
--   * has_attachment — непубличный, но и не персональный признак (просто bool),
--     retention его не чистит (требование 6).

ALTER TABLE processed_messages ADD COLUMN url TEXT;
ALTER TABLE processed_messages ADD COLUMN has_attachment INTEGER NOT NULL DEFAULT 0;
