"""CLI для просмотра/ручного requeue строк `report_dry_run`
(`migrations/012_...`, Defect B fix, `services/report_delivery.py`).

    python scripts/dry_run_recovery.py <путь_к_базе> list
    python scripts/dry_run_recovery.py <путь_к_базе> requeue <id>

ВАЖНО: запускать при остановленном parser (тот же принцип, что
`report_recovery.py`/`restore_db.py`) — отдельный процесс со своим соединением
к той же базе; если писатель ещё работает, изменение той же строки в обход
его `WriteCoordinator` нарушает «один writer» (ADR-0004).

`report_dry_run` — ТЕРМИНАЛЬНЫЙ статус: Report Worker никогда не подбирает
его повторно сам, ни после рестарта, ни после переключения `DRY_RUN=false`
(requirement задачи). Единственный путь к реальной отправке — `requeue`
(`report_dry_run` → `candidate_indexed`, атомарно, только по явному `id`):
оператор явно решает, что именно из просмотренных dry-run кандидатов стоит
отправить по-настоящему, ПОСЛЕ того как переключил `DRY_RUN=false` и
перезапустил процесс — этот скрипт сам ничего не отправляет и не меняет
`DRY_RUN`, только двигает статус строки обратно в очередь Report Worker.

`list` печатает только координаты сообщения (`chat_id`/`message_id`, не
PII — оператор может найти исходное сообщение в Telegram) и `reported_at` —
тот же принцип, что `report_recovery.py list-pending`, никогда текст/
username/email.
"""

from __future__ import annotations

import asyncio
import sys

from candidate_parser.storage.repositories import DryRunReportRow, UnitOfWork, connect

_USAGE = (
    "использование:\n"
    "  python scripts/dry_run_recovery.py <путь_к_базе> list\n"
    "  python scripts/dry_run_recovery.py <путь_к_базе> requeue <id>"
)


def _print_rows(rows: list[DryRunReportRow]) -> None:
    if not rows:
        print("нет строк report_dry_run")
        return
    for row in rows:
        print(
            f"id={row.id} chat_id={row.chat_id} message_id={row.message_id} "
            f"reported_at={row.reported_at}"
        )


async def _list(db_path: str) -> int:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            rows = await uow.messages.list_dry_run_reports()
        _print_rows(rows)
        return 0
    finally:
        await conn.close()


async def _requeue(db_path: str, row_id: int) -> int:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            requeued = await uow.messages.requeue_dry_run(row_id)
        if requeued:
            print(f"requeued: id={row_id} report_dry_run -> candidate_indexed")
            return 0
        print(f"не requeued: id={row_id} не найдена в статусе report_dry_run")
        return 1
    finally:
        await conn.close()


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print(_USAGE)
        return 2

    db_path = argv[1]
    command = argv[2]
    rest = argv[3:]

    if command == "list" and not rest:
        return asyncio.run(_list(db_path))

    if command == "requeue" and len(rest) == 1:
        try:
            row_id = int(rest[0])
        except ValueError:
            print(_USAGE)
            return 2
        return asyncio.run(_requeue(db_path, row_id))

    print(_USAGE)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
