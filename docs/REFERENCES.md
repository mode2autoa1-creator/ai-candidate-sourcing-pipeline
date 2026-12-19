# Reference Repositories — что изучаем и что берём

Проверено: 2026-07-17.

Правило проекта: **чистый собственный репозиторий**. Доноры — источник паттернов,
а не кода и не зависимостей (`BUILD_SPEC §4`).

Перед переносом любой идеи отсюда — сверить лицензию в таблице ниже.

---

## 1. Сводка лицензий

| Репозиторий | Лицензия | Можно копировать код? | Роль |
|---|---|---|---|
| [Heavrnl/TelegramForwarder](https://github.com/Heavrnl/TelegramForwarder) | **GPL-3.0** | **НЕТ** | только идеи |
| [interviewstreet/hiring-agent](https://github.com/interviewstreet/hiring-agent) | MIT | да, с атрибуцией | паттерны схем |
| [n8n-io/n8n-hosting](https://github.com/n8n-io/n8n-hosting) | MIT | да, с атрибуцией | эталон Docker |
| [LonamiWebs/Telethon](https://github.com/LonamiWebs/Telethon) | MIT | зависимость | MTProto-клиент |
| [hydrogram/hydrogram](https://github.com/hydrogram/hydrogram) | LGPL-3.0 | не используем | contingency |
| [pydantic/pydantic](https://github.com/pydantic/pydantic) | MIT | зависимость | контракты |
| [encode/httpx](https://github.com/encode/httpx) | BSD-3-Clause | зависимость | HTTP к n8n |

---

## 2. TelegramForwarder — GPL-3.0, только чтение

Статус: активен (последний push 2026-02-10), ~1.2k звёзд.

**Лицензия GPL-3.0 подтверждена.** Это copyleft: любой скопированный фрагмент
обяжет открыть весь наш проект под GPL-3.0.

> Запрещено копировать код. Разрешено читать и понимать подход.

Что изучаем (`BUILD_SPEC §6.2`):

- организация мониторинга нескольких источников;
- allowlist источников;
- паттерны keyword/regex-префильтра;
- извлечение метаданных отправителя;
- хранение session в volume;
- Docker log rotation.

Что **не берём**: RSS, Apprise, пересылку медиа, UI, forwarding engine — это чужой
scope, у нас его нет.

Практический вывод: наш префильтр решает другую задачу (кандидат vs вакансия),
поэтому его логика пишется с нуля от нашего корпуса (`tests/fixtures/`),
а не переносится.

---

## 3. hiring-agent — MIT, ближайший смысловой донор

Статус: активен (push 2026-06-22), ~6k звёзд. Лицензия MIT — перенос допустим
при указании в `THIRD_PARTY_NOTICES.md`.

Изучаем только (`BUILD_SPEC §6.3`): `models.py`, `evaluator.py`, `prompts/`, `transform.py`.

Идеи, которые реально ложатся на наш проект:

| Идея донора | Как применяем |
|---|---|
| Pydantic-модели как контракт | `AnalysisResponse`, `CandidateProfile` |
| Строгий structured output | JSON mode + повторная валидация |
| Evidence на каждый вывод | `PROJECT_LOGIC §11.3` |
| Ограниченный набор допустимых значений | `role_verdict` как enum, а не float |
| **Разделение extraction и evaluation** | наш ключевой принцип: модель извлекает, код считает |

Последняя строка — самое ценное. Она независимо подтверждает решение,
принятое в `ADR-0005`.

Что **не берём**: PDF parsing, GitHub enrichment, Ollama/Gemini провайдеры,
resume-specific scoring, CSV export, UI.

---

## 4. n8n-hosting — MIT, эталон, а не стек

Статус: активен (push 2026-07-17).

n8n **уже работает** на сервере. Мы не разворачиваем его заново.

Берём только как справочник по Docker networking, persistent volumes, env-конфигурации
и практикам бэкапа. Примеры с PostgreSQL и воркерами — для понимания чужого n8n,
но **не для добавления в наш parser**.

---

## 5. Telethon — MIT, ядро проекта

**Находка, требующая внимания:** GitHub-репозиторий `LonamiWebs/Telethon`
помечен как **archived**.

Это не признак заброшенности:

- разработка переехала на [Codeberg](https://codeberg.org/Lonami/Telethon);
- релизы на PyPI продолжаются: **1.44.0 от 2026-06-15**;
- GitHub остался историческим зеркалом.

Вывод: Telethon пригоден. Но следствия обязательны:

- issues и обновления отслеживаем на **Codeberg**, не на GitHub;
- версия пиньтся жёстко, development branch в production не используется;
- Telethon спрятан за `TelegramSourceClient` (`BUILD_SPEC §5.5`), чтобы замена
  адаптера не задела доменную логику. Архивный статус зеркала — ровно тот риск,
  ради которого эта абстракция и существует.

Документация: <https://docs.telethon.dev/en/stable/>
API credentials: <https://core.telegram.org/api/obtaining_api_id>

---

## 6. Hydrogram — LGPL-3.0, contingency

Не добавляется в зависимости. Рассматривается только при документированном решении
заменить Telethon-адаптер (`BUILD_SPEC §6.9`).

Telethon и Hydrogram **не устанавливаются одновременно**.

---

## 7. Итог поиска: чего в донорах нет

Отдельно зафиксировано, потому что экономит время:

Готового решения нашей задачи не существует. Ни один донор не делает главного —
не отличает «человек ищет работу» от «компания ищет человека» с evidence и
детерминированным сопоставлением с вакансиями.

Форк любого из них дал бы чужой scope и чужие зависимости, а нужную логику
всё равно пришлось бы писать. Поэтому решение `ADR-0001` (чистый репозиторий)
подтверждается результатами исследования, а не принято по умолчанию.
