"""CLI для ручного восстановления зависших `sent_reports` (`status = 'pending'`)
строк (Phase 7.3, дополнено Phase 7.4 — `storage/repositories.py::
SentReportRepository`).

    python scripts/report_recovery.py <путь_к_базе> list-pending
    python scripts/report_recovery.py <путь_к_базе> mark-sent <id> <telegram_message_id>
    python scripts/report_recovery.py <путь_к_базе> mark-abandoned <id> [error_code]

ВАЖНО: запускать при остановленном parser (тот же принцип, что `restore_db.py`) —
это отдельный процесс со своим соединением к той же базе; если писатель ещё
работает, изменение одной и той же строки в обход его `WriteCoordinator`
нарушает «один writer» ADR-0004.

Только РУЧНОЕ восстановление (requirement 6/8 задачи Phase 7.3): автоматического
повтора отправки здесь нет и не может быть — оператор обязан сам убедиться (в
Telegram/логах), действительно ли отчёт дошёл, ПЕРЕД тем как вызвать `mark-sent`
(подтверждает доставку задним числом) или `mark-abandoned` (отпускает попытку,
разрешая новый `claim` для той же пары немедленно). Ни одна строка не удаляется —
история `sent_reports` append-only (Phase 7.3).

`list-pending` печатает только идентификаторы и (если есть, Phase 7.4)
санитизированный `error_code` — класс исключения, которое остановило
последнюю попытку отправки (`record_send_error`), без текста отчёта, имени
кандидата и прочего PII (`SECURITY.md §5`, тот же принцип, что и логи
`services/report_delivery.py`). `error_code` — диагностика для оператора, ЧТО
пошло не так (таймаут транспорта, 5xx/4xx у n8n, невалидный ответ), а не
готовое решение — какую из двух операций вызвать, оператор решает сам, после
проверки в Telegram/логах.
"""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime

from candidate_parser.storage.repositories import StoredReport, UnitOfWork, connect

_USAGE = (
    "использование:\n"
    "  python scripts/report_recovery.py <путь_к_базе> list-pending\n"
    "  python scripts/report_recovery.py <путь_к_базе> mark-sent <id> <telegram_message_id>\n"
    "  python scripts/report_recovery.py <путь_к_базе> mark-abandoned <id> [error_code]"
)


def _print_pending(rows: list[StoredReport]) -> None:
    if not rows:
        print("нет зависших pending-строк")
        return
    for row in rows:
        print(
            f"id={row.id} candidate_id={row.candidate_id} vacancy_id={row.vacancy_id} "
            f"message_id={row.message_id} claimed_at={row.claimed_at} "
            f"error_code={row.error_code}"
        )


async def _list_pending(db_path: str) -> int:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            rows = await uow.reports.list_pending()
    finally:
        await conn.close()
    _print_pending(rows)
    return 0


async def _mark_sent(db_path: str, report_id: int, telegram_message_id: int) -> int:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.reports.mark_sent(report_id, telegram_message_id, datetime.now(UTC))
    finally:
        await conn.close()
    print(f"id={report_id}: помечено как sent (telegram_message_id={telegram_message_id})")
    return 0


async def _mark_abandoned(db_path: str, report_id: int, error_code: str | None) -> int:
    conn = await connect(db_path)
    try:
        async with UnitOfWork(conn) as uow:
            await uow.reports.mark_abandoned(report_id, error_code=error_code)
    finally:
        await conn.close()
    print(f"id={report_id}: помечено как abandoned (error_code={error_code})")
    return 0


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print(_USAGE)
        return 2

    db_path, command, rest = argv[1], argv[2], argv[3:]

    if command == "list-pending" and not rest:
        return asyncio.run(_list_pending(db_path))

    if command == "mark-sent" and len(rest) == 2:
        try:
            report_id, telegram_message_id = int(rest[0]), int(rest[1])
        except ValueError:
            print(_USAGE)
            return 2
        return asyncio.run(_mark_sent(db_path, report_id, telegram_message_id))

    if command == "mark-abandoned" and len(rest) in (1, 2):
        try:
            report_id = int(rest[0])
        except ValueError:
            print(_USAGE)
            return 2
        error_code = rest[1] if len(rest) == 2 else None
        return asyncio.run(_mark_abandoned(db_path, report_id, error_code))

    print(_USAGE)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
