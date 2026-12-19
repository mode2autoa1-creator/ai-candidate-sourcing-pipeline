"""Хранилище: SQLite-подключение, миграции, репозитории (Phase 2).

Единственное место, где живёт SQL (ADR-0004). Один writer — Python parser;
n8n к базе не подключается. Реализованы: подключение (sync для миграций,
async через aiosqlite для рантайма), migration runner и репозитории
`sources`/`source_cursors`/`processed_messages`. Candidate/sent_reports и
backup/restore — следующие шаги Phase 2.
"""
