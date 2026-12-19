"""Команда генерации JSON Schema из Pydantic-моделей.

    python scripts/generate_schemas.py           # записать схемы в schemas/
    python scripts/generate_schemas.py --check    # проверить drift (ничего не писать)

Логика — в `candidate_parser.schemas` (источник истины). Скрипт лишь запускает её и
печатает итог. Запуск из корня репозитория; в CI пакет установлен (`pip install -e`).
"""

from __future__ import annotations

import sys

from candidate_parser.schemas import SCHEMAS_DIR, build_schemas, find_drift, write_schemas


def main(argv: list[str]) -> int:
    if "--check" in argv[1:]:
        drifted = find_drift()
        if drifted:
            print("Schema drift:", ", ".join(sorted(drifted)))
            print("Перегенерировать: python scripts/generate_schemas.py")
            return 1
        print(f"OK: {len(build_schemas())} схем актуальны")
        return 0

    written = write_schemas()
    print(f"Записано {len(written)} схем в {SCHEMAS_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
