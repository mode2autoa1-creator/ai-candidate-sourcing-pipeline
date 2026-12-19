"""CLI для просмотра/ручного requeue строк `analysis_failed`
(`migrations/014_...`, ADR-0013, `services/analysis_worker.py`).

    python scripts/analysis_failed_recovery.py <путь_к_базе> list [limit]
    python scripts/analysis_failed_recovery.py <путь_к_базе> requeue <id>
    python scripts/analysis_failed_recovery.py <путь_к_базе> requeue-batch \\
        <error_code> <limit> [created_after] [detail_substring]

ВАЖНО: запускать при остановленном parser (тот же принцип, что
`dry_run_recovery.py`/`report_recovery.py`/`restore_db.py`) — отдельный
процесс со своим соединением к той же базе; если писатель ещё работает,
изменение той же строки в обход его `WriteCoordinator` нарушает «один
writer» (ADR-0004). ВАЖНО-2: `requeue-batch` возвращает строки в
`pending_analysis`, откуда их подбирает `list_analysis_retryable` — убедиться,
что миграция `015_...` (ADR-0014, справедливый round-robin по источникам)
уже применена на этой базе ПЕРЕД массовым requeue, иначе большой пакет
старых строк снова может задержать анализ остальных источников (тот же класс
инцидента, что 2026-08-04).

`analysis_failed` — ТЕРМИНАЛЬНЫЙ статус: ни периодический воркер, ни рестарт
процесса никогда не подбирают его повторно сам (`claim_for_analysis`
выбирает только `pending_analysis`). До этого скрипта пути назад не было
вообще — Stage 8 потерял семь реальных сообщений `javascript_jobs` в этом
статусе безвозвратно. Единственный путь — `requeue`/`requeue-batch`
(`analysis_failed` → `pending_analysis`, атомарно, по `id`, ОДНА строка за
раз внутри своего `UnitOfWork` — `requeue-batch` просто вызывает тот же
`requeue_analysis_failed` в цикле, не отдельный bulk-SQL): оператор явно
решает, какие из просмотренных сообщений стоит попробовать
проанализировать заново, ПОСЛЕ того как разобрался в причине
(`error_code`/`error_detail`, ADR-0013). Этот скрипт сам ничего не
анализирует и не вызывает n8n/DeepSeek, только двигает статус строки обратно
в очередь Analysis Pipeline.

`list` печатает координаты сообщения (`chat_id`/`message_id`, не PII) и
причину сбоя (`error_code`/`error_detail` — оба уже безопасны для показа,
ADR-0013), плюс `analysis_attempts`/`analyzed_at` — никогда текст/username/
email самого сообщения. Опциональный `limit` (по умолчанию 100, как раньше)
— нужен, когда строк `analysis_failed` больше дефолта.

`requeue-batch <error_code> <limit> [created_after] [detail_substring]` —
пакетный вариант `requeue`, консервативный по конструкции: requeue-ит ТОЛЬКО
строки с указанным `error_code` (не «всё подряд» — разные причины сбоя не
все обязательно исправлены), опционально только начиная с `created_after`
(`YYYY-MM-DD`, включительно) и опционально только те, где
`detail_substring` встречается в `error_detail` (сужает, например,
`N8nResponseError` до конкретно диагностированной причины `axes.role`, не
любой другой ошибки того же класса, которая может быть всё ещё не
исправлена). Фильтрация по `detail_substring` — на стороне Python
(датасет `analysis_failed` мал, не нужен `LIKE` в SQL). Печатает каждую
переведённую строку (тот же формат, что `requeue`) и итог
`requeued N/M matching rows`. Не глотает исключения посреди цикла — уже
переведённые строки просто не совпадут `status='analysis_failed'` при
повторном запуске, безопасно продолжить с того же места.
"""

from __future__ import annotations

import asyncio
import sys

from candidate_parser.storage.repositories import AnalysisFailedRow, UnitOfWork, connect

_USAGE = (
    "использование:\n"
    "  python scripts/analysis_failed_recovery.py <путь_к_базе> list [limit]\n"
    "  python scripts/analysis_failed_recovery.py <путь_к_базе> requeue <id>\n"
    "  python scripts/analysis_failed_recovery.py <путь_к_базе> requeue-batch "
    "<error_code> <limit> [created_after] [detail_substring]"
)


def _print_rows(rows: list[AnalysisFailedRow]) -> None:
    if not rows:
        print("нет строк analysis_failed")
        return
    for row in rows:
        print(
            f"id={row.id} chat_id={row.chat_id} message_id={row.message_id} "
            f"error_code={row.error_code} error_detail={row.error_detail!r} "
            f"analysis_attempts={row.analysis_attempts} analyzed_at={row.analyzed_at}"
        )


async def _list(db_path: str, limit: int) -> int:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            rows = await uow.messages.list_analysis_failed(limit=limit)
        _print_rows(rows)
        return 0
    finally:
        await conn.close()


async def _requeue(db_path: str, row_id: int) -> int:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            requeued = await uow.messages.requeue_analysis_failed(row_id)
        if requeued:
            print(f"requeued: id={row_id} analysis_failed -> pending_analysis")
            return 0
        print(f"не requeued: id={row_id} не найдена в статусе analysis_failed")
        return 1
    finally:
        await conn.close()


async def _requeue_batch(
    db_path: str,
    error_code: str,
    limit: int,
    created_after: str | None,
    detail_substring: str | None,
) -> int:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            candidates = await uow.messages.list_analysis_failed(
                limit=limit, error_code=error_code, created_after=created_after
            )
        if detail_substring is not None:
            candidates = [
                row for row in candidates if detail_substring in (row.error_detail or "")
            ]

        requeued_count = 0
        for row in candidates:
            async with UnitOfWork(conn) as uow:
                requeued = await uow.messages.requeue_analysis_failed(row.id)
            if requeued:
                print(f"requeued: id={row.id} analysis_failed -> pending_analysis")
                requeued_count += 1

        print(f"requeued {requeued_count}/{len(candidates)} matching rows")
        return 0
    finally:
        await conn.close()


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print(_USAGE)
        return 2

    db_path = argv[1]
    command = argv[2]
    rest = argv[3:]

    if command == "list" and len(rest) <= 1:
        limit = 100
        if rest:
            try:
                limit = int(rest[0])
            except ValueError:
                print(_USAGE)
                return 2
        return asyncio.run(_list(db_path, limit))

    if command == "requeue" and len(rest) == 1:
        try:
            row_id = int(rest[0])
        except ValueError:
            print(_USAGE)
            return 2
        return asyncio.run(_requeue(db_path, row_id))

    if command == "requeue-batch" and 2 <= len(rest) <= 4:
        error_code = rest[0]
        try:
            limit = int(rest[1])
        except ValueError:
            print(_USAGE)
            return 2
        created_after = rest[2] if len(rest) >= 3 else None
        detail_substring = rest[3] if len(rest) >= 4 else None
        return asyncio.run(
            _requeue_batch(db_path, error_code, limit, created_after, detail_substring)
        )

    print(_USAGE)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
