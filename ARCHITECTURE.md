# Architecture

Что из чего состоит, кто за что отвечает и что при этом ломается.

Бизнес-правила — в [PROJECT_LOGIC.md](PROJECT_LOGIC.md). Здесь только их техническая форма.

---

## 1. Компоненты

| Компонент | Технология | Роль |
|---|---|---|
| Parser | Python 3.12, Telethon | чтение, префильтр, решения, хранение |
| Analysis adapter | n8n workflow 1 | вызов DeepSeek, валидация JSON |
| Report sender | n8n workflow 2 | отправка готового текста в чат |
| Model | DeepSeek `v4-flash` | классификация, извлечение, evidence |
| Storage | SQLite (WAL) | сообщения, кандидаты, совпадения, talent pool |
| Report bot | Telegram Bot | доставка отчётов в закрытый чат |

Parser — единственный, кто принимает решения. n8n — два тонких адаптера.

---

## 2. Поток данных

```text
Telegram sources (3–5 allowlisted)
        │
        ├── live listener ──┐
        └── catch-up poll ──┤   оба пишут в одну таблицу, ключ (chat_id, message_id)
                            ▼
                    normalization
                            ▼
                    local prefilter          ← бесплатно, отсекает мусор до модели
                            ▼
              SQLite: processed_messages (pending_analysis)
                            ▼
              rate limit check               ← защита бюджета
                            ▼
        HMAC-signed POST → n8n workflow 1
                            ▼
              DeepSeek: class + profile + evidence + enum verdicts
                            ▼
              n8n: структурная валидация JSON, 1 retry
                            ▼
        response → Python: Pydantic-валидация    ← каноническая
                            ▼
                    deduplication              ← кто это? новый или известный?
                            ▼
              scoring (relevance, coverage)      ← Python, детерминированно
                            ▼
              quality score → talent pool gate
                            ▼
              report decision                    ← нужен доступ к sent_reports
                            ▼
        ┌─────────── COMMIT в SQLite ───────────┐   ◄── точка невозврата
        │  candidates / candidate_messages       │
        │  vacancy_matches / talent_pool         │
        │  sent_reports (если решили слать)      │
        └────────────────────┬──────────────────┘
                             ▼
        HMAC-signed POST → n8n workflow 2
                             ▼
                Telegram bot → закрытый чат
                             ▼
              SQLite: telegram_message_id, status=report_sent
```

### 2.1. Почему коммит стоит именно там

Отправка отчёта необратима, а решение о ней зависит от базы. Всё, что зависит
от состояния, обязано быть зафиксировано до необратимого действия.

Перенос отправки выше коммита возвращает дефекты G-02: дубли отчётов при
публикации в двух чатах и при падении процесса. Проверено симуляцией.

---

## 3. Границы ответственности

| Ответственность | Владелец | Почему не иначе |
|---|---|---|
| MTProto session | Python | бот не может читать чужие чаты |
| Source allowlist | Python config | единственный вход |
| Live + catch-up | Python | live теряет при простое, poll медленный |
| Идемпотентность | Python + SQLite | только у Python есть база |
| Префильтр | Python | до модели, бесплатно |
| DeepSeek key, bot token | n8n credentials | parser их не знает |
| Классификация, извлечение | DeepSeek | нужен смысл |
| Валидация ответа | n8n (структурная) + Python (каноническая) | доверяем только своей |
| Скоринг, quality, решение, текст | **Python** | зависит от базы, которой у n8n нет |
| Доставка отчёта | n8n | там живёт bot token |
| Дедупликация, persistence, gate | Python + SQLite | |

Единственная реализация скоринга — Python. `scoring.js` не существует (→ ADR-0005).

---

## 4. Модель данных

Подробно: `PROJECT_LOGIC §15`.

```text
sources                 ── конфиг источников
source_cursors          ── last_seen_message_id (что видели)
processed_messages      ── (chat_id, message_id) UNIQUE, status (что обработали)
candidates              ── Candidate Index, все вероятные кандидаты
candidate_identifiers   ── user_id / username / email / linkedin для дедупа
candidate_messages      ── история публикаций кандидата
vacancy_matches         ── relevance + coverage раздельно, UNIQUE(cand,vac,msg)
talent_pool             ── только прошедшие quality gate
sent_reports            ── append-only история попыток; partial UNIQUE на
                           status='pending' — антидубль + report_cooldown_days
webhook_nonces          ── replay protection
system_events           ── heartbeat, лимиты, ошибки
schema_migrations       ── migration runner
```

Два ключевых разделения:

- **Candidate Index vs Talent Pool** — технический индекс против чистой базы рекрутера;
- **cursor vs status** — «что видели» против «что обработали» (→ §5.2).

---

## 5. Failure modes

### 5.1. Сводка

| Отказ | Поведение | Что не теряется |
|---|---|---|
| Telegram отключился | reconnect, Docker restart | catch-up добирает пропущенное |
| FloodWait | ждём указанное время, не долбим | — |
| n8n недоступен | статус `pending_analysis`, повтор позже | сообщение |
| DeepSeek недоступен | ограниченный retry, затем `analysis_failed` | сообщение |
| Невалидный JSON | 1 повтор строже, затем `analysis_failed` | отчёт не шлём |
| Ошибка отправки отчёта | повтор отправки, **без** повторного анализа | анализ |
| Падение до коммита | сообщение остаётся pending, разберётся заново | всё |
| Падение после коммита | `sent_reports` не даст дубль | всё |
| Лимит бюджета | `pending_analysis` до сброса счётчика | сообщение |

Общий принцип: **сообщение не теряется, отчёт не дублируется**.

### 5.2. Идемпотентность

Ключ: `(chat_id, message_id)`.

Live listener и catch-up polling намеренно пересекаются. Дубль ловится
уникальным индексом, а не координацией между ними.

Курсор и статус — независимы:

| Механизм | Вопрос | Хранение |
|---|---|---|
| Cursor | что мы **видели** | `source_cursors.last_seen_message_id` |
| Status | что мы **обработали** | `processed_messages.status` |

Курсор двигается монотонно вперёд сразу после записи строки и никогда не
откатывается. Повторную обработку ведёт воркер по статусу.

Попытка совместить их в одном указателе (G-05) вешает поток на первом
`analysis_failed`.

Retention чистит содержимое строки, но **не ключ** (G-06): удалённый ключ
означает повторный платный анализ.

### 5.3. State machine — `processed_messages.status` (Phase 8, синхронизировано с кодом)

Этот раздел не существовал до Phase 8 — реальная реализация (Phase 3-7)
разошлась с эскизом §2/§4 выше (тот описывает дизайн ДО реализации;
`vacancy_matches`/`talent_pool`/`candidate_messages`/`system_events` из §4 —
таблицы, которых в реальной схеме нет: скоринг Phase 6 не персистится
отдельной таблицей, Candidate Index живёт в `candidates`/
`candidate_identifiers`, история публикаций и heartbeat-таблица не
реализовывались ни одной фазой — известный, отдельный от этого раздела гэп
документации, не устраняется здесь, чтобы не расширять scope Phase 8).

Реальная схема — **четыре независимых конвейера состояний** над одной строкой
`processed_messages` (каждый — свои `attempts`/`error_code`/аудит-колонки, не
смешанные, `migrations/008_.../010_.../011_...`). Точная авторитетная
документация каждого перехода — докстринг соответствующей миграции и
соответствующего `services/*_worker.py`; таблица ниже — сводка для быстрой
ориентации, типы состояний:

- **claim** — активный захват воркером, самое короткое окно, восстанавливается
  при рестарте (`recover_interrupted*`);
- **ожидание** — строка ждёт следующего периодического прохода того же
  воркера;
- **промежуточное устойчивое состояние** — строка полностью разрешена ТЕКУЩИМ
  конвейером, но обязана дождаться СЛЕДУЮЩЕГО, независимого конвейера — не
  временный claim, может стоять сколько угодно (кадэнс воркера);
- **терминально (автоматика)** — ни один воркер больше никогда не тронет эту
  строку;
- **терминально для автоматики, разрешается вручную** — автоматика
  останавливается здесь окончательно, но состояние НЕ финально с точки зрения
  бизнес-процесса: оператор обязан принять решение (кто — см. столбец
  «Ручное разрешение»).

| Статус | Конвейер | Тип | Что дальше |
|---|---|---|---|
| `received` | Ingestion | ожидание | claim → `processing` |
| `processing` | Ingestion | claim | → `pending_analysis`/`prefilter_rejected` (Prefilter), `received` (retry), `ingestion_failed` (терминально) |
| `ingestion_failed` | Ingestion | терминально (автоматика) | — |
| `prefilter_rejected` | Prefilter | терминально (автоматика) | — |
| `pending_analysis` | Analysis | ожидание | claim → `analyzing`; выборка батча — справедливый round-robin по `source_id`, не глобальный FIFO (`list_analysis_retryable`, ADR-0014) |
| `analyzing` | Analysis | claim | → `analysis_completed`, `pending_analysis` (retry), `analysis_failed` (терминально) |
| `analysis_failed` | Analysis | терминально (автоматика) | — |
| `analysis_completed` + `candidate_indexed_at IS NULL` | Analysis → Candidate Index | ожидание | claim → `indexing_candidate` |
| `analysis_completed` + `candidate_indexed_at IS NOT NULL` | Candidate Index | терминально (автоматика — ниже порога `§9.3`, `candidate_id` навсегда `NULL`) | — |
| `indexing_candidate` | Candidate Index | claim | → `candidate_indexed`, `identity_conflict` (терминально), `analysis_completed` (retry) |
| `identity_conflict` | Candidate Index | **терминально для автоматики, разрешается вручную** | `ProcessedMessageRepository.list_identity_conflicts` — оператор сверяет исходное сообщение в Telegram по `chat_id`/`message_id`, разрешает вручную (нет CLI, только выборка — Phase 8 не добавляет автоматизацию) |
| `candidate_indexed` | Candidate Index → Report | **промежуточное устойчивое состояние** | claim → `reporting`, кадэнс `REPORT_INTERVAL_SECONDS` |
| `reporting` | Report | claim (самый долгий — включает сетевой вызов n8n) | → `report_not_eligible`/`report_suppressed`/`report_sent`/`report_dry_run` (терминально), `report_pending` (терминально, неоднозначно), `candidate_indexed` (retry, только сбой ДО вызова `deliver`) |
| `report_not_eligible` | Report | терминально (автоматика — гейт `§8` шаг 11 не пройден) | — |
| `report_suppressed` | Report | терминально (автоматика — cooldown/duplicate `sent_reports`) | — |
| `report_pending` | Report | **терминально для автоматики, разрешается вручную** | `SentReportRepository.list_pending`/`scripts/report_recovery.py` (`mark-sent`/`mark-abandoned`) — `sent_reports` источник истины, не эта колонка |
| `report_sent` | Report | терминально (автоматика, успех) | — |
| `report_dry_run` | Report | **терминально для автоматики, разрешается вручную** (`migrations/012_...`, Defect B fix 2026-07-21) | Гейт прошёл бы (`decision.report is not None`), но `ReportDeliveryService(dry_run=True)` остановил ДО `sent_reports.claim`/`sender.send` — ни строка claim, ни сетевой вызов не созданы. `ProcessedMessageRepository.list_dry_run_reports`/`scripts/dry_run_recovery.py` (`requeue`) — единственный путь обратно в `candidate_indexed`, ни рестарт, ни переключение `DRY_RUN=false` саму строку не трогают |
| `report_failed` | — | зарезервирован в CHECK с `001_initial.sql`, ни один конвейер его не пишет (нет точного эквивалента ни для одного реального исхода — см. `migrations/011_...`) | — |

`MessageRetentionRepository.purge_content` (Phase 8, не активирована — см. §5.1)
исключает из чистки содержимого ВСЕ статусы, отмеченные выше как claim,
ожидание или «разрешается вручную» — только «терминально (автоматика)»
покрывается чисткой.

---

## 6. Контракт с n8n

Два независимых webhook, оба под HMAC-SHA256.

### Workflow 1 — `candidate-message-analysis`

```text
Webhook → raw body → verify HMAC/timestamp/nonce → validate request
  → DeepSeek (v4-flash, thinking disabled, json_object)
  → validate JSON → [1 retry] → respond
```

Не умеет отправлять сообщения. Не считает score. Не знает порогов.

### Workflow 2 — `send-candidate-report`

```text
Webhook → verify HMAC → Telegram sendMessage → respond(telegram_message_id)
```

Текст приходит готовым. Решение уже принято и закоммичено.

Это самый чувствительный эндпоинт проекта: без подписи он превращается в
открытый ретранслятор в чат рекрутера (→ SECURITY.md).

Схемы запроса/ответа: `BUILD_SPEC §10.3–10.4`. Канон — Pydantic, JSON schema
генерируется из моделей в `schemas/`.

---

## 7. Промпт и кэш

Порядок сборки запроса продиктован ценой (→ [docs/COST_MODEL.md](docs/COST_MODEL.md)):

```text
system prompt → schema → examples → вакансии   │ статичный префикс, кэшируется
─────────────────────────────────────────────  │ ~1800 токенов
автор → текст сообщения                        │ переменное
```

Cache hit дешевле miss в 50 раз. Любое переменное значение выше границы
обнуляет кэш для всех запросов. Это архитектурное ограничение, а не совет.

---

## 8. Развёртывание

```text
существующий сервер
├── n8n (уже работает)          ── credentials: DeepSeek key, bot token
├── parser (новый контейнер)    ── non-root, read-only fs, портов нет
│   ├── volume: session (0700)  ── доступ к Telegram-аккаунту
│   └── volume: data            ── SQLite + бэкапы
└── internal docker network     ── parser ↔ n8n, наружу не смотрит
```

Parser не публикует порты. Healthcheck — по файлу heartbeat, а не по HTTP:
поднимать веб-сервер ради healthcheck запрещено (`BUILD_SPEC §3.2`).

---

## 9. Сознательно исключено

| Что | Почему |
|---|---|
| PostgreSQL | один writer, объём мал; SQLite меняется без смены логики |
| ORM / Alembic | ~10 таблиц, сырой SQL в репозиториях яснее |
| Redis / Celery | очередь — это колонка `status` в SQLite¹ |
| FastAPI | входящих HTTP-запросов нет; healthcheck файлом |
| Vector DB / embeddings | 3–5 вакансий, правила дешевле и объяснимее |
| `scoring.js` в n8n | скоринг зависит от базы; убирает Node-раннер |
| Команды бота | не core MVP, вторая итерация |
| PDF/DOCX | первый этап — только текст сообщений |

Каждая строка — сохранённая простота. Возврат любой из них требует ADR.

¹ Это отклонение — про **parser**: `redis` не в `pyproject.toml`, не
Python-зависимость, не в его сети/compose. На стороне **n8n** отдельный
Redis-sidecar есть — атомарное nonce-хранилище для webhook replay-защиты
(`n8n/redis-nonce-store.compose.yml`, [ADR-0012](docs/adr/0012-redis-nonce-store-for-n8n-webhooks.md)),
не подключён к parser и не пересматривает эту строку.
