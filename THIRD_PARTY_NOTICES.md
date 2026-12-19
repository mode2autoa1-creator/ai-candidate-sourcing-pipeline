# Third Party Notices

Проект не форкает и не включает чужой код. Этот файл фиксирует:

1. прямые зависимости и их лицензии;
2. репозитории, изученные как справочный материал.

Разбор «что откуда берём» — в [docs/REFERENCES.md](docs/REFERENCES.md).

Проверено: 2026-07-17.

---

## 1. Прямые зависимости (runtime)

| Пакет | Лицензия | Зачем |
|---|---|---|
| [Telethon](https://github.com/LonamiWebs/Telethon) | MIT | MTProto-клиент, чтение Telegram |
| [pydantic](https://github.com/pydantic/pydantic) | MIT | контракты, валидация конфигов и ответа модели |
| [httpx](https://github.com/encode/httpx) | BSD-3-Clause | асинхронный HTTP к n8n |
| [PyYAML](https://github.com/yaml/pyyaml) | MIT | чтение YAML-конфигурации |
| [aiosqlite](https://github.com/omnilib/aiosqlite) | MIT | async-доступ к SQLite |

## 2. Прямые зависимости (dev)

| Пакет | Лицензия |
|---|---|
| [pytest](https://github.com/pytest-dev/pytest) | MIT |
| [pytest-asyncio](https://github.com/pytest-dev/pytest-asyncio) | Apache-2.0 |
| [ruff](https://github.com/astral-sh/ruff) | MIT |
| [mypy](https://github.com/python/mypy) | MIT |

Все лицензии permissive. Copyleft-зависимостей нет.

---

## 3. Изученные репозитории (код не заимствован)

### Heavrnl/TelegramForwarder — GPL-3.0

<https://github.com/Heavrnl/TelegramForwarder>

Изучены подходы к мониторингу нескольких источников, allowlist, префильтру по
ключевым словам, хранению session и ротации логов.

**Код не копировался.** Лицензия GPL-3.0 несовместима с намерением оставить
проект под permissive-лицензией. Любое заимствование фрагмента потребовало бы
лицензировать весь проект под GPL-3.0.

### interviewstreet/hiring-agent — MIT

<https://github.com/interviewstreet/hiring-agent>

Изучены `models.py`, `evaluator.py`, `prompts/`, `transform.py`.

Заимствованы **идеи**, не код: Pydantic как контракт structured output, evidence
для каждого вывода, ограниченные наборы допустимых значений, разделение извлечения
и детерминированной оценки.

Лицензия MIT допускает и прямой перенос кода. Если в будущем фрагмент будет
перенесён, здесь обязана появиться копия MIT-заголовка hiring-agent с указанием файла.
На момент написания перенесённого кода нет.

### n8n-io/n8n-hosting — MIT

<https://github.com/n8n-io/n8n-hosting>

Использован как эталон Docker networking, persistent volumes и практик бэкапа.
Hosting-стек не копировался: n8n уже развёрнут на сервере.

### hydrogram/hydrogram — LGPL-3.0

<https://github.com/hydrogram/hydrogram>

Не используется. Зафиксирован как запасной вариант MTProto-клиента.
В зависимости не добавлен.

---

## 4. Внешние сервисы

| Сервис | Роль |
|---|---|
| [DeepSeek API](https://api-docs.deepseek.com/) | классификация и извлечение профиля |
| [Telegram API](https://core.telegram.org/) | источник сообщений и доставка отчётов |
| [n8n](https://n8n.io/) | адаптер к DeepSeek и отправка отчётов |

Использование Telegram обязано соответствовать Terms of Service. Проект читает
только публично доступные сообщения из чатов, в которые аккаунт добавлен вручную,
и не выполняет рассылок и массовых действий (`SECURITY.md`).
