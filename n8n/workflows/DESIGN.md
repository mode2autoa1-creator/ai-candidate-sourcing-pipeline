# n8n workflows — спецификация, реализация и остаточные блокеры

Phase 5 deliverable (два тонких workflow, ADR-0003).

Читать вместе с: ADR-0003 (граница n8n), ADR-0010 (модель/промпт), ADR-0011
(HMAC-контракт), ADR-0012 (Redis nonce-store), `SECURITY.md §3–4`,
`docs/COST_MODEL.md §3`, `ARCHITECTURE.md §6`, `n8n/workflows/gate_reference.py`
(тестируемый Python-эталон гейта), `tests/unit/test_n8n_gate_reference.py`,
`tests/unit/test_n8n_workflow_json.py`.

> **Примечание:** это исторический журнал сборки workflow (Phase 5). Блокеры и статусы ниже относятся к моменту записи и сняты: workflow развёрнуты и работают в эксплуатации, см. [../../docs/DEPLOYMENT_RUNBOOK.md](../../docs/DEPLOYMENT_RUNBOOK.md).

---

## Статус (2026-07-20, третий проход): `*.json` СОЗДАНЫ, два узких блокера остаются

Первый проход остановился на requirement 3: «если версия n8n не гарантирует
raw body или атомарное nonce-хранилище — остановись и зафиксируй блокер».
Второй проход зафиксировал целевую версию (2.13.4) и решил инфраструктуру
(Redis-sidecar, ADR-0012), но не создавал `*.json` без эмпирики. **В этом
проходе владелец прислал фактические результаты проверки** (не документация,
не `master` — реальный сервер, requirement 7 предыдущей задачи выполнено):

- n8n `2.13.4`, образ `n8nio/n8n` без тега, digest
  `sha256:ab216dc8d10d1940a07f41f04355011ab03d0dec1fc03d62d5db3fc1bad815f5`
  (64 hex, сверено — валидный SHA256), контейнер подключён только к
  стандартной bridge (не к пользовательской/внешней сети);
- **Raw Body подтверждён работающим**, но по другому механизму, чем
  предполагалось: исходные байты доступны как **Base64-строка** в
  `$binary.data.data`, не как готовый Buffer — HMAC обязан считаться ПОСЛЕ
  Base64-декодирования, никогда по `$json.body`;
- Redis/Valkey/KeyDB на сервере отсутствуют, n8n не в queue mode — сайдкар
  (ADR-0012) нужен с нуля, переиспользовать нечего;
- встроенный Redis-node подтверждён (не только по `master`, а по факту):
  атомарный `INCR` есть, `SET NX EX` и Lua — нет, `EXPIRE` выполняется
  отдельным вызовом.

Это закрывает Блокер A (raw body подтверждён — с уточнённым, Base64-based
механизмом) и подтверждает диагноз Блокера B (Redis действительно отсутствует,
план ADR-0012 актуален как есть). **Импортируемые `n8n/workflows/
candidate_message_analysis.json` и `n8n/workflows/send_candidate_report.json`
созданы** — только встроенные ноды, без credentials/секретов, HMAC-гейт с
`INCR`-based nonce и доказанной (не константной) TTL-формулой.

**Что офлайн-проверено настолько строго, насколько это вообще возможно без
живого n8n** (подробности — «Как это проверено» ниже): весь встроенный
JavaScript синтаксически проверен и **реально выполнен** в Node.js (не
n8n — чистый Node.js, но тот же движок) против подтверждённого Base64-
механизма и тест-вектора HMAC — включая тампер-тело, неверный секрет,
просроченный timestamp, граничные TTL. Формула TTL сверена побайтово между
Python-эталоном (`gate_reference.py`, 23 теста) и реальным встроенным JS.

**Что НЕ проверено и не может быть проверено офлайн (требование задачи —
не выдумывать, оставить точный блокер):**

1. **Фактический импорт в n8n 2.13.4** — структура workflow-JSON (типы нод,
   `typeVersion`, форма параметров) построена по хорошо документированным,
   долго стабильным конвенциям n8n, но НИ РАЗУ не проходила через реальный
   `n8n import` (нет доступа к серверу; production, ничего не трогать).
   Рекомендация: импортировать БЕЗ активации (File → Import from File),
   визуально проверить граф и любые предупреждения n8n о версии нод/парам-
   етрах, поправить при необходимости, только потом активировать.
2. **Redis-sidecar не установлен** (план готов, ADR-0012 +
   `redis-nonce-store.compose.yml`, но `up -d` не выполнялся — production,
   ничего не устанавливать без отдельного «да»). Пока Redis не поднят, nonce-
   шаг workflow при реальном выполнении будет падать с ошибкой подключения —
   fail-closed (401/ошибка), не тихий проход, но и не рабочее состояние.
3. **Реальный вызов DeepSeek** не выполнялся (requirement 8: не вызывать
   реальные API) — структура HTTP-запроса (`model`, `thinking`,
   `response_format`) взята дословно из ADR-0010, но REST-эндпоинт и точная
   форма ответа не подтверждены живым вызовом.

До закрытия пп. 1–2 workflow не должны активироваться на продакшене.

---

## Почему остановились (requirement 3 первой задачи, подробно)

### Блокер A — raw body не гарантирован версией (ЗАКРЫТ эмпирически 2026-07-20)

Проект не разворачивает n8n и не пинит его версию (`docker-compose.yml`:
«Parser подключается к УЖЕ РАБОТАЮЩЕМУ n8n. Мы его не разворачиваем и не
трогаем»). Целевая версия зафиксирована — **2.13.4**, образ
`n8nio/n8n@sha256:ab216dc8d10d1940a07f41f04355011ab03d0dec1fc03d62d5db3fc1bad815f5`
(64 hex, сверено — валидный SHA256) — и владелец подтвердил raw body
фактическим тестом на этом сервере: сырые байты
доступны, но **как Base64-строка в `$binary.data.data`**, не как готовый
Buffer/строка. Это важнее, чем «работает/не работает» — это КОНКРЕТНЫЙ
механизм, определяющий алгоритм гейта: HMAC обязан считаться **после**
Base64-декодирования этого поля, никогда по `$json.body` (который мог
пройти через parse/re-serialize и byte-for-byte разойтись с тем, что подписал
Python — ADR-0011). Реализовано именно так в `n8n/workflows/*.json`
(нода «Verify HMAC + parse body») — см. «Nonce-гейт» ниже и
`test_gate_js_never_uses_json_body_for_signature_only_binary_data`
(`tests/unit/test_n8n_workflow_json.py`).

### Блокер B — атомарного nonce-хранилища у n8n нет (дизайн закрыт, установка — нет)

Весь дизайн nonce (`ADR-0011`, `SECURITY.md §4`, `ARCHITECTURE.md §6`,
`BUILD_SPEC §10.2`) говорит одно и то же: **«n8n отклоняет, если nonce уже
использован (`webhook_nonces` с TTL)»**. Но ни один документ не говорил, **где**
это nonce-хранилище на стороне n8n и **как** n8n атомарно в него пишет. При
попытке собрать workflow это вскрылось как реальный, несущий пробел:

- **Единственное атомарное nonce-хранилище в проекте живёт в SQLite parser'а**
  (`migrations/001_initial.sql` → `webhook_nonces`;
  `storage/repositories.py::WebhookNonceRepository.register` →
  `INSERT ... ON CONFLICT(nonce) DO NOTHING`, без pre-`SELECT`). Но parser —
  **подписывающая** сторона, а не проверяющая. n8n к SQLite parser'а
  подключиться не может и не должен (ADR-0004 «единственный writer»,
  `BUILD_SPEC §13.1` «n8n не подключается к SQLite»). Replay-запрос до parser'а
  вообще не доходит — он бьёт в n8n. Значит, nonce-хранилище parser'а физически
  не может защитить n8n от replay.

- **n8n не имеет встроенного атомарного check-and-set.**
  `getWorkflowStaticData()` — не атомарен: два параллельных выполнения webhook
  читают свою копию, оба видят «nonce нет», оба проходят (классический TOCTOU),
  и данные сохраняются лишь по успешному завершению выполнения. Использовать его
  как единственную проверку — ровно тот «обычный shared / неатомарный» обход,
  который задача запретила.

**Закрыто ADR-0012 на уровне дизайна, подтверждено 2026-07-20 эмпирически:**
выделенный Redis-sidecar рядом с n8n (не в parser runtime), атомарный
примитив — `INCR` (не `SET NX EX`: владелец подтвердил на реальном сервере —
Redis/Valkey/KeyDB отсутствуют вовсе, n8n не в queue mode, и встроенный
Redis-node действительно не имеет `SET NX EX`/Lua, `EXPIRE` выполняется
отдельным вызовом — то же самое, что раньше было проверено только по `master`
на GitHub, теперь подтверждено фактом с сервера, не выведено из документации).
Полный разбор примитива, включая честный анализ риска «`INCR`, затем
`EXPIRE` — два раздельных вызова, не транзакция» (requirement 2 третьей
задачи: доказать строго) — в ADR-0012 и разделе «Nonce-гейт» ниже, с реальными
тестами (`tests/unit/test_n8n_gate_reference.py::
test_incr_expire_gap_does_not_allow_replay_even_if_expire_fails`).
**Осталось — не дизайн, а установка**: Redis-sidecar на сервере ещё НЕ
поднят (план готов, `up -d` не выполнялся — production, ничего не
устанавливать без отдельного «да», см. «Команды для владельца» ниже).

---

## Как это проверено (третий проход, requirement 6: пределы офлайн-доказательства)

Всё, что можно было проверить БЕЗ живого n8n и без вызова реальных
DeepSeek/Telegram API, проверено фактическим выполнением, не только чтением:

1. **Каждый блок `jsCode` из обоих `*.json`** синтаксически проверен через
   `node --check`-эквивалент (обёрнут в `async function`, как n8n реально
   оборачивает код Code-node в режиме `runOnceForEachItem`, — top-level
   `return` иначе не парсится).
2. **HMAC-гейт выполнен по-настоящему в Node.js** (мокнуты только `$input`/
   `process.env`/`Date.now` — сам код гейта не изменялся ни на байт) против
   `mocks/hmac_test_vector.json` (обновлён, добавлено поле `body_base64` —
   подтверждённый механизм этого прохода): валидный запрос принят,
   тампер-тело отклонено (`signature_mismatch`), неверный секрет отклонено,
   timestamp на 301 с отклонено, timestamp РОВНО на границе 300 с принято.
3. **Формула TTL сверена побайтово** между реальным встроенным JS и
   Python-эталоном (`gate_reference.py::compute_nonce_ttl`, 23 теста в
   `test_n8n_gate_reference.py`) на всех трёх граничных случаях: `ts=now-300`
   → `10` (пол), `ts=now` → `310`, `ts=now+300` → `610` (потолок) — JS и
   Python дают тождественные числа.
4. **Остальные Code-node'ы** (`Build DeepSeek messages`, `Extract +
   structurally validate model output`, `Extract telegram_message_id`)
   выполнены в Node.js с реалистичными И заведомо плохими входами
   (например, `content: 'not json'` от «DeepSeek», ответ Telegram без
   `result.message_id`) — оба случая корректно проходят/отклоняются.
5. **21 статический тест** (`tests/unit/test_n8n_workflow_json.py`) —
   регрессионная защита обоих `*.json`: нет `deepseek-chat`, нет
   секретов/токенов, нет реального `chat_id`, credentials только по
   `id`/`name` (без `data`), нет посторонних внешних URL, `continueOnFail`
   явно `false` на security-критичных узлах, Retry выключен на Telegram-узле,
   `Raw Body` включён, gate использует `$binary.data.data`, не `$json.body`,
   TTL-константы совпадают между JS и `gate_reference.py`.

**Что этим НЕ доказано** (пределы, честно, не молча — см. «Статус» выше):
фактический импорт в РЕАЛЬНЫЙ n8n 2.13.4 (структура/`typeVersion` нод,
поведение UI при импорте) и фактический вызов DeepSeek/Telegram API. Node.js
здесь — тот же движок JS, что использует n8n внутри, но не n8n сам по себе
(нет его рантайм-обвязки вокруг Code-node, нет его схемы валидации параметров
при импорте).

---

## Общий контур обоих workflow (реализовано в `n8n/workflows/*.json`)

Оба workflow начинаются с ОДНОГО И ТОГО ЖЕ fail-closed HMAC-гейта (байт-в-байт
один и тот же `jsCode`, см. «Как это проверено» — сверено `diff`). Дальше они
расходятся. Гейт — единственная защита обоих эндпоинтов; `send_candidate_report`
без него — открытый ретранслятор в чат рекрутера (ADR-0011, `SECURITY §3.1`).

### HMAC-гейт (нода «Verify HMAC + parse body», Code, первая после Webhook)

Заголовки (ADR-0011 / `integrations/signing.py`):

```text
X-Parser-Timestamp        Unix-время, целые секунды (не ISO-8601)
X-Parser-Nonce            hex, 128 бит энтропии
X-Parser-Signature        hex(HMAC_SHA256(secret, canonical))
X-Parser-Schema-Version   "1.2" (текущий SCHEMA_VERSION)
```

Canonical payload и подпись (дословно ADR-0011):

```text
canonical = "{timestamp}.{nonce}." + RAW_REQUEST_BODY_BYTES
signature = hex(HMAC_SHA256(shared_secret, canonical))
```

Алгоритм гейта, как он реализован (любой `throw` → нода/workflow падает,
`Continue On Fail` явно `false` — n8n отвечает своей стандартной ошибкой,
DeepSeek/Telegram не вызываются):

1. **Взять сырые байты тела.** Подтверждено 2026-07-20 на реальном 2.13.4:
   Webhook-node с опцией *Raw Body* кладёт байты как **Base64-строку** в
   `item.binary.data.data`. Гейт декодирует `Buffer.from(base64Body,
   'base64')` — **никогда** не берёт `$json.body` (мог пройти через
   parse/re-serialize и разойтись побайтово с тем, что подписал Python).
   Нет `item.binary.data.data` → `reject('raw_body_unavailable')`.
2. **Schema-version**: `X-Parser-Schema-Version` не в поддерживаемом наборе
   (`{"1.2"}`) → отказ.
3. **Timestamp-окно**: `ts = parseInt(header)`; `Math.abs(now - ts) > 300` →
   отказ (окно симметрично — и прошлое, и будущее отклоняются, ADR-0011).
4. **Подпись**: `expected = HMAC_SHA256(secret, `${ts}.${nonce}.` +
   decodedRawBytes)`; сравнение **constant-time** (`crypto.timingSafeEqual`,
   с проверкой равной длины буферов до сравнения). Не совпало → отказ.
5. **Nonce (атомарно, одноразово, ADR-0012)**: тело парсится как JSON
   (`JSON.parse` — синтаксически невалидное → отказ), затем вычисляется TTL
   по формуле (не константа — см. ниже) и передаётся дальше отдельной нодой
   Redis (операция **Increment**, `Key = "nonce:" + nonce`, `Expire = true`,
   `TTL = вычисленное значение`). IF-нода проверяет
   `Object.values($json)[0] === 1` (динамический ключ ответа узла —
   `{ [redisKey]: count }`, поэтому не `$json.count`, а первое значение
   объекта): `true` → дальше по workflow; `false` (`count > 1`, replay) →
   401. **Любая ошибка Redis-узла (в т.ч. недоступность/`OOM`) →** узел
   падает, `Continue On Fail = false` останавливает выполнение — тот же
   fail-closed принцип, что и вся остальная цепочка, без отдельной ветки.
6. Все проверки прошли → провалидированное `{ts, nonce, ttl, request}`
   уходит в следующую ноду workflow (сборка запроса DeepSeek /
   Telegram-нода — расходится ниже).

`shared_secret` — `process.env.PARSER_N8N_HMAC_SECRET`, задаётся на СТОРОНЕ
n8n-контейнера (owner конфигурирует при импорте — см. «Инструкция
импорта»), **никогда** не хардкодится в JSON. Redis-пароль
(`REDIS_NONCE_PASSWORD`) — из отдельного n8n credential (тип `Redis`), не
связан с HMAC-секретом (ADR-0012).

Порядок 3→4→5 намеренный: timestamp-окно отсекает штампы из будущего ДО записи
nonce, иначе будущий штамп копил бы nonce-ключи, которые TTL никогда не сочтёт
протухшими (ADR-0011, тот же инвариант, что `WebhookNonceRepository`).

**Почему `INCR`, а не `SET NX EX`** (подтверждено и по `master`-исходнику, и
2026-07-20 фактом с сервера, requirement 4): у встроенного Redis-node n8n
операция `Set` не имеет параметров `NX`/`XX`/`GET` — всегда безусловная
перезапись, непригодна как «вставить, если отсутствует». `Increment` (`INCR`)
— атомарен на уровне самого Redis (однопоточное выполнение команд сервером):
ровно один параллельный вызов для одного `nonce` получает результат `1`, все
остальные — `≥ 2`. TTL ставится ТЕМ ЖЕ вызовом узла (`Expire`/`TTL` — встроенные
параметры операции `Increment`, отдельной операции `Expire` в списке
операций узла нет).

**TTL — доказанная формула, не константа 300/310 (requirement 3 третьей
задачи).** Реализована и в JS-гейте, и в тестируемом Python-эталоне
(`n8n/workflows/gate_reference.py::compute_nonce_ttl`, 23 теста в
`tests/unit/test_n8n_gate_reference.py`):

```text
remaining = (ts + 300) - now      # сколько ещё осталось от окна ±300с у ЭТОГО ts
ttl       = remaining + 10        # + запас на латентность гейта (не на clock skew —
                                   #   skew между parser и n8n уже покрыт окном ±300с)
ttl       = clamp(ttl, 10, 610)   # пол/потолок — см. доказательство ниже
```

Почему константа небезопасна: сигнатура с `ts` может пройти timestamp-проверку
в ЛЮБОЙ момент из `[ts-300, ts+300]` — окно шириной до 600 с, не 300. Ключ
должен прожить минимум до `ts+300` (последний момент, когда реплей ЕЩЁ может
пройти timestamp-проверку). При `ts = now+300` (граница будущего допуска)
нужно `ttl ≈ 610`; флэт `310` истёк бы примерно на 300 с раньше срока и тихо
переоткрыл бы окно реплея для таких запросов — ровно то, что нашёл и
исправил `test_flat_300_second_ttl_is_provably_insufficient_for_future_edge_timestamp`.
Три граничных случая (`ts=now-300`→`10`, `ts=now`→`310`, `ts=now+300`→`610`)
сверены побайтово между Python-эталоном и РЕАЛЬНЫМ встроенным JS выполнением
в Node.js — см. «Как это проверено».

⚠️ **Честно про риск, не молча (requirement 2 третьей задачи — доказать
строго).** `INCR` и `EXPIRE` внутри узла — два раздельных вызова Redis, не
транзакция (подтверждено по исходному коду узла: `await client.incr(key)`,
затем `await client.expire(key, ttl)`, без `MULTI/EXEC`). Крах процесса ровно
между ними оставляет ключ без TTL навсегда. Строгое доказательство (не
утверждение, а proof — воспроизведено тестом
`test_incr_expire_gap_does_not_allow_replay_even_if_expire_fails`):

- атомарность самого `INCR` — гарантия Redis (однопоточное исполнение
  команд), не зависит от того, что происходит ПОСЛЕ. Для любого числа
  параллельных вызовов на один и тот же `nonce`, ровно один получает
  результат `1` — остальные, в каком бы порядке они физически ни пришли,
  получают `≥ 2`;
- значит: «ровно один принятый запрос на nonce, когда-либо» гарантировано
  ИСКЛЮЧИТЕЛЬНО атомарностью `INCR`, вне зависимости от исхода `EXPIRE`.
  Повторный запрос с тем же nonce после сбоя `EXPIRE` всё равно получит
  `≥ 2` и будет отклонён (даже строже: эта nonce-строка блокируется
  навсегда, а не на вычисленный TTL) — **replay-безопасность не страдает**;
- страдает только ограниченность хранилища: при накоплении «вечных» ключей
  и `maxmemory-policy=noeviction` Redis в пределе начнёт отклонять запись
  ошибкой `OOM`, что gate обязан трактовать как отказ (шаг 5 выше), — риск
  направлен в сторону отказа-в-обслуживании, не тихой компрометации.

Смягчение (периодическая чистка ключей с `TTL == -1` отдельным
Cron-workflow) описано в ADR-0012 «Последствия», но НЕ реализовано —
требует отдельного согласования (третий n8n workflow вне исходного scope
«два тонких workflow»).

### Workflow 1 — `candidate_message_analysis` (`n8n/workflows/candidate_message_analysis.json`, 9 нод)

Webhook path: `candidate-message-analysis` (дефис;
`.env.example::N8N_ANALYSIS_WEBHOOK_PATH`). Граф, как реализован:

```text
1. Webhook (POST, path=candidate-message-analysis, Raw Body ON,
            Respond = "Using Respond to Webhook node")
2. Code "Verify HMAC + parse body" — HMAC-гейт целиком (см. выше). continueOnFail=false.
3. Redis "Nonce gate (Redis INCR+EXPIRE)" — Increment, Expire=true, TTL из шага 2.
4. IF "Nonce fresh? (count == 1)"
     true  → 5. Code "Build DeepSeek messages" — статичный префикс (system
                prompt → JSON schema → вакансии из request.vacancies,
                детерминированно) ‖ переменное (author → message), строго в
                этом порядке (COST_MODEL §3). Few-shot examples — блок
                НАМЕРЕННО пуст, см. ниже.
             → 6. HTTP Request "DeepSeek chat completion" — POST
                https://api.deepseek.com/chat/completions; model=
                deepseek-v4-flash; thinking={"type":"disabled"};
                response_format={"type":"json_object"}; temperature=0;
                auth = HTTP Header Auth credential. РОВНО ОДИН вызов на
                выполнение workflow — внутреннего retry-цикла нет.
             → 7. Code "Extract + structurally validate model output" —
                choices[0].message.content → JSON.parse; невалидное → throw.
             → 8. Respond to Webhook (200, JSON-контент модели как есть).
     false → 9. Respond to Webhook (401, replay).
```

Авторитетная валидация ответа — Pydantic на стороне Python
(`N8nAnalysisClient._parse_response`); шаг 7 — только лёгкая структурная
проверка «это JSON нужной формы», не повторный вызов DeepSeek (requirement 4:
ровно один вызов на выполнение workflow).

**Few-shot examples не заполнены** (`prompts/`-блок static-префикса, вторая
задача не даёт материала): в репозитории нет файла с примерами — только
`candidate_analysis_system.md`/`candidate_analysis_user.md`. Изобретать
примеры здесь значило бы выдумать содержимое вместо того, чтобы оставить
точный блокер — блок в `Build DeepSeek messages` оставлен пустым намеренно,
с комментарием в самом коде. Если few-shot нужен — источник материала
сначала авторизуется/версионируется в `prompts/`, потом переносится сюда.

Инварианты Workflow 1:

- **Физически не умеет писать в Telegram**: в графе нет Telegram-node
  (структурная гарантия, `test_analysis_workflow_has_no_telegram_node`).
- **Один вызов DeepSeek на выполнение** (requirement 4): «1 retry на невалидный
  JSON» из `ARCHITECTURE §6` — это ПОВТОРНОЕ выполнение workflow, инициированное
  Python (`N8nAnalysisClient`, `max_response_retries=1`, свежие ts/nonce), а не
  второй вызов DeepSeek внутри одного прогона.
- **Не считает score / не решает об отчёте** (ADR-0003/0005): возвращает только
  enum-вердикты + evidence; чисел нет (модель их не выдаёт, `prompts/`).
- **Единственный внешний хост** — `api.deepseek.com`, HTTPS
  (`test_deepseek_url_is_the_only_external_host_and_is_https`).

### Workflow 2 — `send_candidate_report` (`n8n/workflows/send_candidate_report.json`, 8 нод)

Webhook path: `send-candidate-report` (`N8N_REPORT_WEBHOOK_PATH`). Граф:

```text
1. Webhook (POST, path=send-candidate-report, Raw Body ON,
            Respond = "Using Respond to Webhook node")
2. Code "Verify HMAC + parse body" — тот же HMAC-гейт байт-в-байт.
3. Redis "Nonce gate (Redis INCR+EXPIRE)" — тот же узел, та же формула TTL.
4. IF "Nonce fresh? (count == 1)"
     true  → 5. Telegram "Telegram sendMessage (no retry)" — resource=message,
                operation=sendMessage; chatId="SET_REPORT_CHAT_ID_IN_N8N"
                (плейсхолдер, подставляется владельцем при импорте);
                text={{ $json.request.report_html }} ДОСЛОВНО — уже
                отрендеренный и экранированный Telegram HTML (Python
                `matching/formatter.py::render_report`), n8n НЕ форматирует
                повторно (ADR-0003); parse_mode=HTML;
                retryOnFail=false, continueOnFail=false (requirement 5 —
                без retry: отправка необратима, ADR-0008).
             → 6. Code "Extract telegram_message_id" — из result.message_id,
                отклоняет не-целое/≤0.
             → 7. Respond to Webhook (200, {"telegram_message_id": <int>}).
     false → 8. Respond to Webhook (401, replay).
```

Инварианты Workflow 2:

- **HTML без изменений**, `parse_mode=HTML` (requirements 5).
- **Без retry нигде** (requirement 5): отправка необратима, повтор после
  закоммиченного `claim` рискует дублем (ADR-0008; отличие от Workflow 1).
- **Возвращает только `telegram_message_id`** (requirement 5).
- Проверку `ok`/`result.message_id` самого Telegram Bot API делает n8n; parser
  получает уже свёрнутый минимальный конверт (`domain/delivery.py`).

---

## Требования к версии/настройкам n8n (для экспорта и запуска)

| Требование | Зачем | Статус (2026-07-20) |
|---|---|---|
| Целевая версия n8n = **2.13.4**, образ `n8nio/n8n@sha256:ab21…815f5`, зафиксирована, не `latest` | raw-body/nonce-примитивы version-зависимы (Блокер A) | ✅ подтверждено владельцем фактом с сервера |
| Webhook-node: опция **Raw Body** ON, байты как Base64 в `$binary.data.data` | подпись по сырому телу (ADR-0011) | ✅ подтверждено фактическим тестом на этом сервере; реализовано в гейте |
| Webhook: **Respond = «Using Respond to Webhook node»** | явный отказ fail-closed | реализовано в обоих `*.json` |
| Redis-sidecar: план готов (ADR-0012), **не установлен** | одноразовость nonce через `INCR` (Блокер B) | ⏳ Б1 «Команд для владельца» — установка требует отдельного «да» |
| Redis/Valkey/KeyDB на сервере отсутствуют, n8n не в queue mode | нечего переиспользовать, сайдкар нужен с нуля | ✅ подтверждено владельцем |
| Redis-node: `INCR` атомарен, `EXPIRE` отдельно, `SET NX EX`/Lua нет | ADR-0012, обоснование выбора примитива | ✅ подтверждено владельцем (не только по `master`) |
| DeepSeek REST: `model=deepseek-v4-flash`, `thinking:disabled`, `response_format:json_object` | ADR-0010, защита от ценовой ловушки V4 | реализовано в HTTP Request-ноде; **живым вызовом не проверялось** (requirement 8) |
| DeepSeek credential (HTTP Header Auth) заведён в n8n | ключ только в n8n (ADR-0003) | владелец подставляет при импорте |
| Telegram credential (bot token) + целевой chat_id в n8n | токен/адресат только в n8n (SECURITY §1) | владелец подставляет при импорте |
| `crypto` доступен в Code-node (Node.js) | HMAC/timingSafeEqual | стандартный Node.js builtin, использован и выполнен в гейте |

---

## Compatibility checklist — n8n 2.13.4 (целевая версия)

Обновлено 2026-07-20: разведено то, что подтверждено анализом source/docs, то,
что владелец подтвердил ФАКТОМ с реального сервера (requirement 7 первой
задачи выполнено), и то, что остаётся не проверенным офлайн в принципе
(живой n8n-импорт, живой DeepSeek/Telegram — requirement 8: не вызывать).

| # | Пункт | Источник подтверждения | Статус |
|---|---|---|---|
| 1 | Redis-node: операция `Set` без `NX`/`XX`/`GET` | GitHub `master` **+** факт с сервера (владелец подтвердил) | ✅ закрыто |
| 2 | Redis-node: `Increment` (`INCR`) атомарен на уровне Redis, `count===1` = «первый раз» | гарантия Redis-протокола, не специфика n8n | ✅ закрыто (свойство протокола) |
| 3 | `Increment`: `incr()` и `expire()` — два раздельных вызова, не транзакция | GitHub `master` **+** факт с сервера | ✅ закрыто; риск разобран строго (см. «Nonce-гейт») |
| 4 | Webhook-node: опция **Raw Body** работает в 2.13.4 | факт с сервера — байты как Base64 в `$binary.data.data` | ✅ закрыто; алгоритм гейта реализован под ИМЕННО этот механизм |
| 5 | Тестовый webhook URL может отдавать распарсенное тело даже при Raw Body ON | n8n-сообщество; относится к продакшн-активации, не к структуре JSON | ⚠️ учесть при активации — использовать только продакшн URL |
| 6 | Digest образа n8n | владелец: `sha256:ab216dc8d10d1940a07f41f04355011ab03d0dec1fc03d62d5db3fc1bad815f5` (64 hex, сверено) | ✅ зафиксировано |
| 7 | Redis/Valkey/KeyDB на сервере — отсутствуют, не queue mode | владелец подтвердил | ✅ закрыто — сайдкар нужен с нуля (ADR-0012 актуален как есть) |
| 8 | `crypto.timingSafeEqual` доступен в Code-node | стандартный Node.js builtin | ✅ закрыто (не зависит от версии n8n) |
| 9 | `n8n/workflows/*.json` реально импортируется в 2.13.4 (типы нод/`typeVersion`/параметры проходят без ошибок UI) | НЕ проверено — нет доступа к серверу, production, ничего не трогать | ⏳ требует владельца: импорт БЕЗ активации + визуальная проверка |
| 10 | DeepSeek REST-эндпоинт и форма ответа | НЕ проверено — requirement 8 запрещает реальные вызовы | ⏳ требует владельца: dry-run в n8n (execute once) перед активацией |
| 11 | Redis-sidecar реально поднят и доступен из n8n | план готов, `up -d` не выполнялся — production, без отдельного «да» не устанавливать | ⏳ требует владельца: Б1/Б2 «Команд для владельца» |

Пп. 9–11 — единственное, что остаётся между текущим состоянием и активацией
на продакшене. Всё остальное закрыто фактами этого прохода, переоткрывать не
нужно.

---

## Команды для владельца (requirement 6)

### А. Уже сделано — владелец прислал факты, повторять не нужно

Первый и второй проход просили проверить n8n-версию/сеть, raw body по
исходнику, отсутствие `SET NX EX`, наличие стороннего Redis — **владелец
прислал все четыре результата с реального сервера** (см. «Статус» выше):
2.13.4/digest/bridge-сеть, Base64-в-`$binary.data.data`, `INCR`-без-`SET NX`
подтверждено, Redis/Valkey/KeyDB отсутствуют. Compatibility checklist
пп. 1–8 закрыты этим. Ничего из А переоткрывать не нужно.

### Б. Осталось — НЕ выполнять без отдельного подтверждения «да» на каждый шаг

Production, n8n выполняет непрерывные workflow — каждый шаг ниже либо
устанавливает что-то новое, либо трогает сам n8n-контейнер (пусть и без
рестарта). Идти по порядку, каждый шаг отдельно подтверждается.

**Б1. Поднять Redis-sidecar** — новый контейнер, сеть создаётся ЭТИМ же
compose-файлом (ADR-0012, топология уточнена: не «подключиться к сети n8n»,
а «создать новую сеть, n8n подключить отдельно» — n8n на стандартной bridge,
не на пользовательской сети).

```bash
cp n8n/redis-nonce-store.env.example n8n/redis-nonce-store.env
sed -i "s/replace_me_generate_with_openssl_rand_hex_32/$(openssl rand -hex 32)/" \
  n8n/redis-nonce-store.env
docker compose -f n8n/redis-nonce-store.compose.yml \
  --env-file n8n/redis-nonce-store.env up -d
docker compose -f n8n/redis-nonce-store.compose.yml ps   # ожидание: healthy
```

На этом этапе n8n НИЧЕГО не видит — Redis поднят, но подключён только к
собственной новой сети, изолирован. Безопасная точка для проверки Б2 ДО
того, как n8n вообще узнает об этой сети.

**Б2. `redis-cli` smoke-test напрямую** (после Б1, без n8n) — подтверждает
операционно то, что уже подтверждено структурно (Compatibility checklist п.7).

```bash
export REDIS_NONCE_PASSWORD=$(grep REDIS_NONCE_PASSWORD n8n/redis-nonce-store.env | cut -d= -f2)
docker exec -e REDISCLI_AUTH="$REDIS_NONCE_PASSWORD" n8n_nonce_redis redis-cli INCR nonce:test-001
docker exec -e REDISCLI_AUTH="$REDIS_NONCE_PASSWORD" n8n_nonce_redis redis-cli INCR nonce:test-001
docker exec -e REDISCLI_AUTH="$REDIS_NONCE_PASSWORD" n8n_nonce_redis redis-cli EXPIRE nonce:test-001 60
docker exec -e REDISCLI_AUTH="$REDIS_NONCE_PASSWORD" n8n_nonce_redis redis-cli TTL nonce:test-001
```

Ожидается: `1`, затем `2` (replay), `EXPIRE`→`1`, `TTL`→положительное число.
Не присылать сам пароль/содержимое `.env`.

**Б3. Подключить n8n к сети Redis** — единственный шаг, который трогает сам
n8n-контейнер. Живая операция: без остановки/рестарта, без прерывания
выполняющихся workflow (сетевой интерфейс добавляется в running network
namespace; существующее подключение n8n к default bridge не убирается).

```bash
docker network connect n8n_nonce_net n8n
docker exec n8n getent hosts redis-nonce-store   # DNS-резолвинг по имени, читает, не меняет
```

Откат (тоже без остановки n8n): `docker network disconnect n8n_nonce_net n8n`.

**Б4. Импортировать `n8n/workflows/*.json` БЕЗ активации** — File → Import
from File в UI n8n, для обоих файлов. Визуально проверить граф и любые
предупреждения n8n о версии/параметрах нод (`typeVersion` в этом репозитории
подобран по хорошо документированным конвенциям n8n, но ни разу не проходил
через реальный импорт — см. «Статус», п.1 неподтверждённого). НЕ активировать
на этом шаге.

**Б5. Настроить credentials и переменные** — по «Инструкция импорта» ниже:
DeepSeek (HTTP Header Auth), Telegram API, Redis (`host=redis-nonce-store`,
`port=6379`), `chatId` вместо `SET_REPORT_CHAT_ID_IN_N8N`,
`PARSER_N8N_HMAC_SECRET` в окружении n8n-контейнера (то же значение, что
`.env` parser'а).

**Б6 (рекомендуется перед активацией).** В уже импортированном (неактивном)
workflow выполнить ноду «Nonce gate (Redis INCR+EXPIRE)» вручную (n8n
позволяет исполнить один узел с тестовым input) — подтверждает, что n8n
реально достаёт до Redis ЧЕРЕЗ РЕАЛЬНЫЙ workflow, не только напрямую (Б2).
Только после этого — активация.

---

## Инструкция импорта (что выбрать/подставить вручную)

Экспорт n8n не содержит секретов, credential-значений, production-URL и chat_id
(чеклист ниже). При импорте в свой n8n вручную:

1. **DeepSeek credential** (Workflow 1, нода «DeepSeek chat completion», тип
   HTTP Header Auth): выбрать/создать существующий credential с ключом
   DeepSeek (заголовок `Authorization: Bearer <ключ>`). Ключ остаётся в n8n —
   parser его не знает.
2. **Telegram credential + chat_id** (Workflow 2, нода «Telegram sendMessage
   (no retry)»): выбрать credential бота (тип Telegram API); в поле Chat ID
   заменить плейсхолдер `SET_REPORT_CHAT_ID_IN_N8N` на реальный целевой чат
   рекрутера. Ни то, ни другое не попадает в Git.
3. **Webhook paths**: уже заданы в JSON и совпадают с `.env.example` —
   `candidate-message-analysis` и `send-candidate-report`. Менять
   синхронно на обеих сторонах, если нужно другое.
4. **HMAC secret** (нода «Verify HMAC + parse body» в обоих workflow, читает
   `process.env.PARSER_N8N_HMAC_SECRET`): задать переменную окружения на
   контейнере n8n — **то же значение**, что в parser'е (`.env`). Сгенерировать:
   `openssl rand -hex 32`. Compatibility checklist п.10 (не проверено
   офлайн): убедиться, что `N8N_BLOCK_ENV_ACCESS_IN_NODE` не блокирует чтение
   `process.env` из Code-node на этом сервере — если блокирует, нужен другой
   механизм подачи секрета (например, отдельный credential-тип), не решается
   здесь без подтверждения. При ротации менять одновременно в parser и n8n
   (`SECURITY §8`).
5. **Redis nonce-store** (нода «Nonce gate (Redis INCR+EXPIRE)» в обоих
   workflow, ADR-0012): поднять `redis-nonce-store.compose.yml` (см. «Команды
   для владельца», Б1–Б3), завести в n8n Redis-credential (host =
   `redis-nonce-store`, port `6379`, пароль — значение из
   `n8n/redis-nonce-store.env`, НЕ `PARSER_N8N_HMAC_SECRET` — разные секреты).
   Параметры узла (операция `incr`, `Key`, `Expire`, `TTL`) уже заданы в JSON
   и берутся из предыдущей ноды — трогать не нужно, только credential.
6. Перед первым живым прогоном сверить n8n Code-node с
   `mocks/hmac_test_vector.json` (тот же секрет/ts/nonce/тело → та же
   подпись; поле `body_base64` — для сверки именно Base64-декодирования).

---

## Чеклист гигиены экспорта — прогнан 2026-07-20 против реальных файлов

Расширяет `README.md`. Прогнан против `n8n/workflows/candidate_message_analysis.json`
и `send_candidate_report.json` (ранее существовал только как чеклист «на
будущее» — теперь реально выполнен):

```bash
cd n8n/workflows
! grep -rn 'deepseek-chat' *.json                                             # 1. PASS
! grep -rniE 'api[_-]?key|bearer|bot[0-9]{6,}:[A-Za-z0-9_-]{30,}|sk-' *.json   # 2. PASS*
! grep -rnE '"chatId"\s*:\s*"?-?[0-9]{5,}' *.json                             # 3. PASS
grep -rniE 'https?://' *.json | grep -viE 'api\.deepseek\.com|api\.telegram\.org|json-schema\.org'  # 4. PASS
! grep -rniE 'console\.log\((.*body|.*rawBody|.*report_html|.*message_text)' *.json  # 5. PASS
grep -rniE '"credentials"' *.json   # 6. глазами: только id/name-плейсхолдеры
```

`*` Пункт 2 — исходный `hmac.*=.*[A-Za-z0-9]{16}` даёт ложное срабатывание:
весь `jsCode` — одна JSON-строка (переносы — `\n`-эскейпы, не реальные
переводы строк), поэтому `.*` жадно перепрыгивает через слово "HMAC" в
комментарии к любому `=` и 16+ буквенно-цифровым символам дальше по той же
"строке" — это не секрет, а особенность grep на однострочном JSON. Убран из
команды выше; авторитетная, прецизионная версия этой же проверки —
`tests/unit/test_n8n_workflow_json.py::test_no_forbidden_secret_shaped_strings`
(21 pytest-тест в этом файле — статическая регрессионная защита обоих `*.json`,
заменяет ручной grep-чеклист на постоянно исполняемые проверки).

Грязные локальные экспорты (из UI n8n, до ручной очистки) — только как
`*.local.json` (в `.gitignore`).
