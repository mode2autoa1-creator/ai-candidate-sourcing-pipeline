"""CLI для снятия бэкапа SQLite (Phase 2, `storage/backup.py`).

    python scripts/backup_db.py <путь_к_базе> <путь_бэкапа>

Логика (SQLite Backup API, integrity_check, атомарная публикация, права 0600) —
в `candidate_parser.storage.backup.create_backup`. Скрипт только парсит argv и
печатает результат; путь к базе передаёт оператор явно, ничего не выдумывается.
"""

from __future__ import annotations

import sys

from candidate_parser.storage.backup import BackupError, create_backup


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(f"использование: python {argv[0]} <путь_к_базе> <путь_бэкапа>")
        return 2

    try:
        dest = create_backup(argv[1], argv[2])
    except BackupError as exc:
        print(f"бэкап не выполнен: {exc}")
        return 1

    print(f"бэкап создан: {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
