"""CLI для восстановления SQLite из бэкапа (Phase 2, `storage/backup.py`).

    python scripts/restore_db.py <путь_бэкапа> <путь_к_базе>

ВАЖНО: запускать только при остановленном parser (`docker compose stop parser`
или эквивалент). Функция технически проверяет эксклюзивный доступ к целевому
файлу (`BEGIN EXCLUSIVE`) и откажет, если writer ещё держит транзакцию, но не
заменяет собой остановку сервиса — это обязан сделать оператор до запуска.

Перед заменой действующей базы проверяются: целостность бэкапа
(`PRAGMA integrity_check`) и совместимость его применённых миграций с текущим
`migrations/` (SHA-256). Любая ошибка на этих проверках не трогает целевой файл.
Логика — в `candidate_parser.storage.backup.restore_backup`.
"""

from __future__ import annotations

import sys

from candidate_parser.storage.backup import BackupError, restore_backup


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(f"использование: python {argv[0]} <путь_бэкапа> <путь_к_базе>")
        return 2

    try:
        restore_backup(argv[1], argv[2])
    except BackupError as exc:
        print(f"restore не выполнен, текущая база не изменена: {exc}")
        return 1

    print(f"восстановлено: {argv[2]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
