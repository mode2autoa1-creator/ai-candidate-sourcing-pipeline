# Deployment Runbook — первый прод-запуск на существующем сервере

Читать вместе с: [phases/phase-8.md](phases/phase-8.md) (Docker/эксплуатация),
`n8n/workflows/DESIGN.md` (workflow/HMAC-гейт/Redis nonce, «Команды для
владельца»), [../SECURITY.md](../SECURITY.md), [../ARCHITECTURE.md](../ARCHITECTURE.md)
`§5.3` (state machine).

**Статус: справочная процедура первого прод-запуска** (на английском: reference procedure for
the first production deployment). Система развёрнута и работает ежедневно; документ сохранён как
описание процедуры и как источник истины для закреплённого digest базового образа (его проверяют
тесты). Правило, которое остаётся в силе при любых будущих изменениях: n8n на сервере работает
непрерывно, поэтому его **не перезапускать, не пересоздавать, не останавливать** без явного
подтверждения владельца на каждый такой шаг.

---

## Легенда

- **`[RO]`** — read-only, не меняет состояние сервера/сети/volume. Безопасно
  выполнять для диагностики.
- **`[MUTATING]`** — меняет состояние (создаёт контейнер/сеть/файл, пишет в
  volume). Требует отдельного подтверждения владельца на каждый конкретный шаг.
- **`[MUTATING+NETWORK]`** — как `[MUTATING]`, но дополнительно делает исходящий
  сетевой вызов (registry pull, Telegram, n8n). Отдельная категория, потому что
  именно это сегодня прямо запрещено («никаких сетевых или изменяющих серверных
  операций») — эти шаги в этом документе ТОЛЬКО описаны, не предполагаются к
  исполнению в рамках сегодняшней сессии.

Каждая стадия — отдельное решение владельца. Не переходить к следующей, пока
предыдущая не подтверждена рабочей.

---

## Stage 0 — Preflight `[RO]`

Сначала — без единого сетевого вызова:

```bash
docker network ls                                              # [RO]
docker ps --filter "name=n8n"                                  # [RO]
docker inspect n8n --format '{{json .NetworkSettings.Networks}}'  # [RO]
uname -m                                                        # [RO] архитектура хоста
docker version --format '{{.Server.Arch}}'                      # [RO] архитектура Docker-демона
```

Цель: подтвердить реальное имя/тип сети n8n (уже задокументировано как
стандартная bridge, не пользовательская — не предполагать заново, сверить),
убедиться, что имя `n8n_nonce_net` (см. Stage 2) ничем не занято, и
зафиксировать архитектуру хоста ДО pull образов (нужно для Stage 0b).

### Stage 0b — Image digests

**Redis — РЕШЕНО (Stage 0.6 репо-аудита, 2026-07-21), без `docker pull`/
запуска контейнера.** `image:` в `n8n/redis-nonce-store.compose.yml` теперь
`redis:7.4-alpine@sha256:6ab0b6e7381779332f97b8ca76193e45b0756f38d4c0dcda72
dbb3c32061ab99` — получено через прямой запрос к Docker Registry HTTP API v2
(анонимный pull-токен + `GET` манифеста с заголовком `Accept:
application/vnd.oci.image.index.v1+json`, ответ — заголовок
`Docker-Content-Digest`), НЕ через `docker pull` (сетевая операция к
registry API, а не операция с локальным Docker-демоном — контейнер не
создавался и не запускался). Это digest manifest list (multi-arch index) для
тега `7.4-alpine` — то же значение, что дал бы `docker inspect --format=
'{{index .RepoDigests 0}}' redis:7.4-alpine` после реального pull. `linux/
amd64` подтверждён внутри индекса отдельно (см. комментарий в самом
compose-файле) — совпадает с архитектурой production-сервера (x86_64/amd64,
подтверждено ниже). Точная команда и дата резолва задокументированы в
самом compose-файле рядом со строкой `image:`.

**Parser base image (`python:3.12-slim`, `Dockerfile`, обе строки `FROM`) —
РЕШЕНО (Stage 0.8 репо-аудита, 2026-07-21), тем же методом, что Redis: без
`docker pull`, через прямой запрос к Docker Registry HTTP API v2 (анонимный
pull-токен + `GET` манифеста):

```bash
TOKEN=$(curl -s \
  "https://auth.docker.io/token?service=registry.docker.io&scope=repository:library/python:pull" \
  | python3 -c "import json,sys;print(json.load(sys.stdin)['token'])")
curl -s -H "Authorization: Bearer $TOKEN" \
  -H "Accept: application/vnd.oci.image.index.v1+json" \
  -H "Accept: application/vnd.docker.distribution.manifest.list.v2+json" \
  -D - "https://registry-1.docker.io/v2/library/python/manifests/3.12-slim"
```

→ заголовок ответа `Docker-Content-Digest:
sha256:57cd7c3a7a273101a6485ba99423ee568157882804b1124b4dd04266317710de` —
это digest manifest list (multi-arch index) для тега `3.12-slim`, то же
значение, что дал бы `docker inspect --format='{{index .RepoDigests 0}}'
python:3.12-slim` после реального pull. `linux/amd64` подтверждён внутри
индекса отдельно (submanifest
`sha256:cab2dbf575e971934a81e4622f5aba17aa7929719bd7e31033a3a83b97fd0464`) —
совпадает с архитектурой production-сервера (x86_64/amd64, Stage 0b выше).
Подставлено в ОБЕ строки `FROM` `Dockerfile` (один и тот же базовый образ в
builder и runtime стадиях).

Архитектурный нюанс (применим к обоим образам, но уже снят для обоих —
digest получен через registry API с явным запросом manifest list, а не
неявно через `docker pull` без `--platform`): `docker pull <image>` без
`--platform` тянет манифест для АРХИТЕКТУРЫ ХОСТА, на котором выполняется
команда. Если резолв выполняется НЕ на целевом production-хосте (например,
с ноутбука разработчика другой архитектуры) — стоит явно подтвердить, что
используемый digest — manifest list, а не единственного платформенного
манифеста (`docker manifest inspect <image>@<digest>` показывает несколько
записей `platform` — если да, digest безопасен кросс-архитектурно). Оба
digest'а выше получены именно так и содержат несколько платформ, включая
`linux/amd64`.

**Не путать с `candidate-parser:0.1.0`** — собственным, локально собираемым
образом parser'а (`docker-compose.yml`, `image: candidate-parser:0.1.0`).
У него нет и не может быть RepoDigest ДО реальной production-сборки: это
build-once-locally образ, не образ, стягиваемый из публичного registry.
Его image ID/RepoDigest фиксируется ПОСЛЕ контролируемого `docker compose
build` на сервере (Stage 8 ниже) и ДО первого запуска — фиксировать раньше
нечего, RepoDigest не существует, пока образ не собран.

**Владелец подтвердил (Stage 0.9, 2026-07-21) тестовую сборку на Mac** —
`docker build --platform linux/amd64 --pull -t candidate-parser:test .`
прошла успешно, `Architecture=amd64 OS=linux User=parser`, image ID
`sha256:afe15c9f3ce357221c5406fef0d8b92200008e3f2779498d9bbf1a6e6bc934e1`
(равно `RepoDigests` в выводе `docker inspect` — это digest ЛОКАЛЬНОГО
containerd-backed image store Docker Desktop на Mac, **не** registry: образ
никуда не публиковался). Это доказывает, что закреплённый digest реально
резолвится и Dockerfile собирается для `linux/amd64` — но **этот конкретный
ID не станет production image ID**: Mac собирает через Docker Desktop
(`linux/arm64` engine, эмулирующий `linux/amd64` через `--platform`),
production-сервер соберёт нативно на своей архитектуре — собственный
image ID фиксируется отдельно на Stage 8, не переносится с Mac.

---

## Stage 1 — Перенос session (уже создана и авторизована на Mac)

Session уже существует и авторизована (создана `create_session` в отдельной
сессии). Задача этой стадии — **перенести существующий файл** на сервер, НЕ
пересоздавать его и НЕ обращаться к Telegram.

### 1.1 Preflight `[RO]`

```bash
lsof <локальный_путь_к_parser.session>     # [RO], на Mac: ожидание — ПУСТО
docker ps --filter "name=candidate-parser"  # [RO], на сервере: ожидание — ПУСТО (первый деплой)
```

`lsof` пуст → ни `create_session`, ни какой-либо другой процесс не держит
файл открытым (SQLiteSession Telethon использует обычное файловое соединение,
не специфичный lock, который можно проверить иначе). Пустой вывод `docker ps`
на сервере → нет работающего `candidate-parser`, конкурирующего за тот же
volume (ADR-0004 «один writer» распространяется и на файл сессии).

### 1.2 Staging-каталог ВНЕ Git, права 0700/0600 `[MUTATING]`, локально на Mac

Не `$PWD` репозитория (было ошибкой в предыдущей версии этого документа —
монтирование рабочей директории репозитория в контейнер риск излишне широкого
доступа). Отдельный, специально созданный каталог:

```bash
mkdir -p ~/parser-deploy-staging          # [MUTATING], вне репозитория
chmod 700 ~/parser-deploy-staging         # [MUTATING]
cp <локальный_путь_к_parser.session> ~/parser-deploy-staging/parser.session  # [MUTATING]
chmod 600 ~/parser-deploy-staging/parser.session  # [MUTATING]
```

Передать содержимое `~/parser-deploy-staging/` на сервер защищённым каналом
(`scp`/`rsync -e ssh`) в **аналогичный** отдельный каталог на сервере (не в
рабочую директорию репозитория на сервере) — конкретная команда зависит от
доступа оператора к серверу, не фиксируется здесь безусловно.

### 1.3 Существующие данные в volume — guard против молчаливой перезаписи `[RO]` + `[MUTATING]`

```bash
docker volume create candidate_parser_session   # [MUTATING], безопасно на пустом volume

docker run --rm -v candidate_parser_session:/session alpine \
  test -e /session/parser.session && echo "СУЩЕСТВУЕТ — остановиться, не перезаписывать молча" \
  || echo "не существует — можно копировать"   # [RO]
```

Если файл уже существует — **остановиться**, не переносить поверх: разобраться
(это уже развёрнутый прод с реальной session? staging от предыдущей неудачной
попытки?) до следующего шага, а не полагаться на `cp -f`.

### 1.4 Копирование + права + владелец, одной атомарной операцией `[MUTATING]`

```bash
docker run --rm -u 0 \
  -v candidate_parser_session:/session \
  -v ~/parser-deploy-staging:/incoming:ro \
  alpine sh -c '
    test ! -e /session/parser.session || { echo REFUSING existing file; exit 1; }
    cp /incoming/parser.session /session/parser.session
    chown -R 10001:10001 /session
    chmod 700 /session
    chmod 600 /session/parser.session
  '
```

`-u 0` (root) только для `chown`/`chmod` над volume при первом заполнении —
не для работы приложения (`docker-compose.yml` запускает parser как
`10001:10001`, без изменений). Каталог `/session` остаётся `0700`, владелец
`10001:10001` — **не только файл**: Telethon `SQLiteSession` создаёт
служебные `-journal`/`-wal`/`-shm` файлы В ЭТОМ ЖЕ каталоге в рантайме, uid
10001 обязан иметь право писать в сам каталог, не только читать файл.

### 1.5 Проверка после переноса — ТОЛЬКО метаданные, без чтения содержимого `[RO]`

```bash
docker run --rm -v candidate_parser_session:/session alpine \
  stat -c '%n uid=%u gid=%g perms=%a type=%F' /session /session/parser.session
```

Ожидание: `/session` — `uid=10001 gid=10001 perms=700 type=directory`;
`/session/parser.session` — `uid=10001 gid=10001 perms=600 type=regular file`.
Численные `%u`/`%g` (не `%U`/`%G` по имени) — у `alpine` нет записи `parser`
в `/etc/passwd` для uid 10001, разрешение имени было бы не пустым, но неверным.

После успешной проверки — удалить staging-копию (`rm -rf
~/parser-deploy-staging`, `[MUTATING]`, локально) и на исходном Mac-пути,
если перенос подтверждён рабочим.

---

## Stage 1b — Сеть parser ↔ n8n (архитектура подтверждена Stage 0.7, 2026-07-21)

Цель: создать отдельную user-defined bridge-сеть `candidate_parser_n8n_net`
(рекомендованное значение `N8N_NETWORK_NAME`, см. `.env.example`) и
подключить к ней УЖЕ РАБОТАЮЩИЙ контейнер `n8n` — без пересоздания и без
рестарта n8n, без удаления его из исходной default `bridge` сети. Полностью
независимо от Stage 2-4 ниже (Redis/`n8n_nonce_net`) — parser НЕ входит в
сеть Redis, Redis НЕ входит в эту сеть; только n8n состоит в обеих
(requirement 7 аудита Stage 0.7).

### 1b.1 Preflight `[RO]`

```bash
docker context show                                              # [RO] подтвердить активный Docker-контекст — должен быть production
docker inspect n8n --format 'StartedAt={{.State.StartedAt}} RestartCount={{.RestartCount}}'  # [RO] baseline ДО изменения сети
docker network ls --filter name=^candidate_parser_n8n_net$       # [RO] ожидание: ПУСТО (сеть ещё не создана)
```

Сохранить вывод второй команды — сверяется на шаге 1b.5.

### 1b.2 Создание сети — только если Stage 1b.1 подтвердил отсутствие `[MUTATING]`

```bash
docker network create --driver bridge candidate_parser_n8n_net
```

Если сеть с этим именем уже существует — НЕ создавать повторно и НЕ удалять
существующую без отдельного разбора: сначала понять через 1b.3, что это за
сеть, прежде чем продолжать.

### 1b.3 Проверка свойств сети `[RO]`

```bash
docker network inspect candidate_parser_n8n_net --format \
  'Name={{.Name}} Driver={{.Driver}} Internal={{.Internal}} Containers={{len .Containers}}'
```

Ожидание сразу после 1b.2: `Driver=bridge`, `Internal=false` (в отличие от
`n8n_nonce_net` — эта сеть не для изоляции Redis, а для обычной
connectivity parser↔n8n, `internal: true` здесь неуместен), `Containers=0`.

### 1b.4 Подключение n8n — единственный шаг, трогающий сам контейнер n8n `[MUTATING]`

Сначала проверить членство `[RO]` (не предполагать):

```bash
docker inspect n8n --format '{{json .NetworkSettings.Networks}}' | grep -o candidate_parser_n8n_net
```

Пусто → n8n ещё не подключён, выполнить подключение:

```bash
docker network connect candidate_parser_n8n_net n8n               # [MUTATING], живая операция — БЕЗ restart/recreate n8n
```

Непусто (n8n уже в сети) → пропустить эту команду. Повторный `docker network
connect` для уже подключённого контейнера завершится ошибкой — ожидаемо,
не нужно скрывать эту ошибку `|| true`, просто не выполнять команду повторно.

### 1b.5 Подтверждение: n8n в ОБЕИХ сетях, не перезапущен `[RO]`

```bash
docker inspect n8n --format '{{json .NetworkSettings.Networks}}'
docker inspect n8n --format 'StartedAt={{.State.StartedAt}} RestartCount={{.RestartCount}}'
```

Ожидание: первая команда показывает ОБА ключа — `bridge` (исходная, без
изменений) и `candidate_parser_n8n_net` (новая); вторая — `StartedAt`/
`RestartCount` идентичны значениям, зафиксированным на шаге 1b.1. Любое
расхождение означает, что n8n был перезапущен или пересоздан — остановиться
и разобраться, не продолжать деплой.

### 1b.6 Проверка DNS-резолва — выполняется ПОСЛЕ Stage 8, для полноты процедуры

Не выполняется на этом шаге (parser ещё не поднят). Одноразовый эфемерный
контейнер на той же сети, ничего не меняет ни в n8n, ни в parser:

```bash
docker run --rm --network candidate_parser_n8n_net busybox nslookup n8n   # [MUTATING+NETWORK], после Stage 8
```

Ожидание: резолвится IP n8n на этой сети — подтверждает, что
`N8N_BASE_URL=http://n8n:5678` (`.env.example`, порт подтверждён Stage 0.5:
`docker inspect n8n` → published port 5678/tcp) резолвится корректно.

### Rollback `[MUTATING]`

Полностью обратимо, без остановки/пересоздания n8n:

```bash
docker network disconnect candidate_parser_n8n_net n8n            # [MUTATING], живая операция
docker network rm candidate_parser_n8n_net                        # [MUTATING], только после отключения ВСЕХ участников
```

n8n продолжает работать на исходной default `bridge` сети без единого
перерыва — и до создания новой сети, и после отката.

**Когда rollback НЕ выполнять:**

- пока parser активно работает и зависит от этой сети — отключение оборвёт
  его вызовы к n8n (не разрушительно для n8n, но остановит доставку отчётов
  рекрутеру без предупреждения);
- если `docker network rm` отказывает с «has active endpoints» — значит,
  кто-то ещё подключён; сначала осознанно найти и отключить/остановить его,
  не форсировать удаление;
- никогда не использовать пересоздание n8n как способ «отката» сети —
  `connect`/`disconnect` полностью достаточны и не требуют пересоздания
  контейнера ни в одну из сторон.

---

## Stage 2 — Redis-sidecar `[MUTATING]`

```bash
cp n8n/redis-nonce-store.env.example n8n/redis-nonce-store.env
sed -i "s/replace_me_generate_with_openssl_rand_hex_32/$(openssl rand -hex 32)/" \
  n8n/redis-nonce-store.env
docker compose -f n8n/redis-nonce-store.compose.yml config          # [RO] валидация ПЕРЕД up
docker compose -f n8n/redis-nonce-store.compose.yml \
  --env-file n8n/redis-nonce-store.env up -d
docker compose -f n8n/redis-nonce-store.compose.yml ps               # [RO] ожидание: healthy
```

Сеть теперь называется буквально `n8n_nonce_net` (явный `name:`, зафиксировано
этим аудитом — раньше зависело от рабочей директории вызова `docker compose`).
n8n на этом шаге ничего не видит: Redis подключён только к своей новой,
изолированной (`internal: true`) сети.

Подтвердить фактическое имя `[RO]` (не полагаться только на текст файла):

```bash
docker compose -f n8n/redis-nonce-store.compose.yml config | grep -A2 '^networks:'
docker network ls | grep n8n_nonce_net
```

---

## Stage 3 — Redis smoke-test — TEST MUTATION, не RO (п.5 аудита)

Предыдущая версия этого документа ошибочно помечала это как `[RO]` — вызов
`INCR` реально пишет ключ в Redis, пусть и тестовый. Исправлено: уникальный
ключ (не фиксированный `nonce:test-001`, который рискует коллизией между
повторными прогонами или оставляет мусор) + явная очистка `DEL` в конце.

```bash
export REDIS_NONCE_PASSWORD=$(grep REDIS_NONCE_PASSWORD n8n/redis-nonce-store.env | cut -d= -f2)
TEST_KEY="nonce:smoke-test-$(date +%s)-$$"                                    # [RO] — только генерирует имя

docker exec -e REDISCLI_AUTH="$REDIS_NONCE_PASSWORD" n8n_nonce_redis \
  redis-cli INCR "$TEST_KEY"                     # [MUTATING] ожидание: 1
docker exec -e REDISCLI_AUTH="$REDIS_NONCE_PASSWORD" n8n_nonce_redis \
  redis-cli INCR "$TEST_KEY"                     # [MUTATING] ожидание: 2 (replay)
docker exec -e REDISCLI_AUTH="$REDIS_NONCE_PASSWORD" n8n_nonce_redis \
  redis-cli EXPIRE "$TEST_KEY" 60                # [MUTATING] ожидание: 1
docker exec -e REDISCLI_AUTH="$REDIS_NONCE_PASSWORD" n8n_nonce_redis \
  redis-cli TTL "$TEST_KEY"                      # [RO] ожидание: положительное число

docker exec -e REDISCLI_AUTH="$REDIS_NONCE_PASSWORD" n8n_nonce_redis \
  redis-cli DEL "$TEST_KEY"                      # [MUTATING] очистка — ожидание: 1
```

Пароль нигде не печатается (`REDISCLI_AUTH` — переменная окружения вызова, не
аргумент `redis-cli -a`, не попадает в `docker top`/`ps`). Не присылать
значение `$REDIS_NONCE_PASSWORD`.

---

## Stage 4 — Подключить n8n к сети Redis `[MUTATING]` (единственный шаг, трогающий сам контейнер n8n)

Живая операция: без остановки/рестарта n8n, без прерывания выполняющихся
workflow (сетевой интерфейс добавляется в running network namespace).

```bash
docker network connect n8n_nonce_net n8n           # [MUTATING]
docker exec n8n getent hosts redis-nonce-store     # [RO] DNS-резолвинг, только читает
```

**Rollback** (тоже без остановки n8n): `docker network disconnect
n8n_nonce_net n8n`.

---

## Stage 5 — Импорт workflow БЕЗ активации `[MUTATING]` (внутри UI n8n, не через CLI)

File → Import from File для обоих `n8n/workflows/*.json`. Визуально сверить
граф, предупреждения n8n о версии/параметрах нод. **Не активировать** на этом
шаге.

---

## Stage 6 — Credentials

### 6.1 HMAC-secret — два раздельных сценария (п.7 аудита)

**Сценарий А — секрет уже задан в окружении контейнера n8n.** Проверить ТОЛЬКО
факт наличия, без вывода значения:

```bash
docker exec n8n sh -c '[ -n "$PARSER_N8N_HMAC_SECRET" ] && echo SET || echo UNSET'   # [RO]
```

Если `SET` — ничего делать не нужно, значение НЕ выводится и не сверяется
здесь (сверка — отдельно, через `mocks/hmac_test_vector.json`, см. `DESIGN.md`
«Инструкция импорта» п.6, тоже без вывода секрета).

**Сценарий Б — секрет отсутствует (`UNSET`).** Docker НЕ позволяет добавить
переменную окружения в уже запущенный контейнер без его пересоздания
(`docker update` не меняет env; только `docker run`/`compose up` с новой
конфигурацией). Это НЕ «поменять окружение работающего контейнера» — это
**controlled recreate**, отдельная операция более высокого риска, требующая
своего собственного явного подтверждения владельца, отдельного от всех шагов
выше:

1. `docker inspect n8n > n8n-inspect-backup.json` `[RO]` — полный снимок
   текущей конфигурации (образ, volumes, сети, env, restart-policy) ДО
   каких-либо изменений — единственный источник для отката;
2. Составить override для recreate (тот же образ/digest, те же volumes, те же
   сети — включая уже добавленную `n8n_nonce_net` из Stage 4 — плюс ОДНА новая
   переменная `PARSER_N8N_HMAC_SECRET`), НЕ трогая ничего остального;
3. `[MUTATING]`, требует отдельного «да»: `docker stop n8n` → пересоздать с
   новым env → `docker start`/`docker compose up -d` — это КОРОТКИЙ, но
   реальный простой n8n (все выполняющиеся в этот момент workflow
   прерываются) — владелец должен явно принять это окно, не предполагается
   молча;
4. **Rollback**: пересоздать контейнер обратно из `n8n-inspect-backup.json`
   (тот же образ/volumes/сети/env, без новой переменной) — та же процедура в
   обратную сторону.

Этот документ НЕ утверждает, что сценарий Б можно выполнить без простоя n8n —
это было бы неточно. План подготовлен, не исполнен.

**После того как `PARSER_N8N_HMAC_SECRET` гарантированно задан** (сценарий А
или Б выше) — этого достаточно для *контейнера*, но не для самого гейта.
Живой тест на n8n `2.13.4 Self Hosted` (Stage 7, 2026-07-22) подтвердил, что
Code-ноды выполняются через n8n Task Runner, где глобал `process` не
определён (`ReferenceError: process is not defined`) — переменную окружения
внутри Code-ноды нужно читать через `$env.PARSER_N8N_HMAC_SECRET`, НЕ через
`process.env...`. Оба workflow в репозитории уже используют `$env` (см.
узел «Verify HMAC + parse body» в `n8n/workflows/*.json` и
`tests/unit/test_n8n_workflow_json.py::test_gate_js_reads_hmac_secret_from_environment_not_hardcoded`).
Если когда-либо руками редактируется этот узел в UI n8n — не возвращать
`process.env`, это не сработает на данной версии.

### 6.2 DeepSeek / Telegram / Redis credentials

Как в `DESIGN.md` «Инструкция импорта» пп. 1–2, 5 — без изменений, ключи и
токен остаются только в n8n credentials, никогда в parser/Git.

---

## Stage 7 — Ручной сквозной HMAC/nonce-тест обоих webhook `[MUTATING]`, только тестовые вызовы

Оба workflow остаются **Unpublished/Inactive** на этом этапе — тестовые
запросы идут на **Test URL**, не на production `/webhook/...`. Перед КАЖДЫМ
запросом: открыть workflow → узел Webhook → **Listen for test event** (n8n
принимает ровно один запрос, дальше окно закрывается — жать заново перед
каждым тестом). Production `/webhook/...` начинает отвечать только после
активации workflow (после Stage 7).

### 7.1 Fixture для send_candidate_report

`tests/fixtures/stage7_send_report_request.json` — минимальное валидное тело
запроса (валидно против `schemas/send_report_request.schema.json`, без
токенов, реальных имён, реального chat_id, PII). Не хранить абсолютный путь
вида `/root/...` как единственно рабочий — вычислять от корня репозитория
или явно копировать во временную директорию на сервере перед `curl`:

```bash
python3 -m json.tool tests/fixtures/stage7_send_report_request.json   # [RO] — валидность JSON видна глазами
```

### 7.2 Подпись запроса

Секрет (`PARSER_N8N_HMAC_SECRET`, тот же, что в Stage 6.1) читается ТОЛЬКО из
собственной переменной окружения владельца, никогда не печатается и не
передаётся куда-либо. Формула — `n8n/workflows/gate_reference.py`:

```python
# sign.py — ts/nonce/signature идут в заголовки, они НЕ секретны и могут
# безопасно печататься; секрет — никогда.
import hmac, hashlib, sys, os, time, secrets
secret = os.environ["PARSER_N8N_HMAC_SECRET"]
ts = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] else str(int(time.time()))
nonce = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] else secrets.token_hex(16)
body = open(sys.argv[3], "rb").read() if len(sys.argv) > 3 else b"{}"
canonical = f"{ts}.{nonce}.".encode("ascii") + body
sig = hmac.new(secret.encode("utf-8"), canonical, hashlib.sha256).hexdigest()
print(f"ts={ts}\nnonce={nonce}\nsignature={sig}")
```

### 7.3 Тестовая матрица (на каждый из двух webhook)

| # | Случай | Тело | Ожидаемо |
|---|---|---|---|
| 1 | bad signature | `{}` | НЕ 200; узел «Verify HMAC + parse body» падает с `gate_rejected:signature_mismatch`; ниже по графу ничего не выполняется |
| 2 | expired timestamp | `{}` | НЕ 200; `gate_rejected:timestamp_out_of_window` |
| 3 | valid request | реальное тело (для `send_candidate_report` — fixture из 7.1) | HTTP 200; для `candidate_message_analysis` — ровно один вызов DeepSeek; для `send_candidate_report` — реальная отправка в Telegram, `telegram_message_id` в ответе |
| 4 | nonce replay того же (ts, nonce, signature, тело) из шага 3 | то же | HTTP 401, тело `{"error":"replay_detected"}`; downstream-нода (DeepSeek/Telegram) повторно НЕ вызывается |

`curl` — сохранять заголовки и тело раздельно (через временные файлы), не
смешивать с выводом соседних команд в одном терминальном буфере — смешанный
вывод не считается воспроизведённым дефектом workflow, пока не повторён
изолированно:

```bash
curl -sS -D /tmp/headers.txt -o /tmp/body.json -w '%{http_code}\n' -X POST \
  "https://<n8n-host>/webhook-test/<path>" \
  -H "Content-Type: application/json" \
  -H "x-parser-timestamp: $TS" -H "x-parser-nonce: $NONCE" \
  -H "x-parser-signature: $SIG" -H "x-parser-schema-version: 1.2" \
  --data-binary @body.json
python3 -m json.tool /tmp/body.json   # [RO] — тело как валидный JSON
```

Подтверждённые результаты (2026-07-22, оба workflow, обе ветки — успех и
replay — пройдены на реальном сервере): Stage 7.
Отдельный запуск со старым timestamp корректно вернул
`timestamp_out_of_window` — это штатная работа защиты, не дефект.

**Только после того как вся матрица пройдена на обоих workflow — активация.**

---

## Stage 8 — Первый прод-запуск parser `[MUTATING+NETWORK]` — первое реальное обращение к Telegram

Разрешён только при ВСЕХ условиях одновременно (п.9 аудита):

1. **`DRY_RUN=true`** в `.env` сервера (дефолт и так `true`, если переменная
   не задана явно — `bootstrap.py::_optional_bool`, но задать явно для
   ясности). Отчёты не отправляются реально — гейт останавливается ДО
   `sent_reports.claim`/`sender.send`, `report_dry_run` виден в базе
   (`scripts/dry_run_recovery.py list`);
2. **Один разрешённый тестовый источник** в `config/sources.yaml` (не все
   3-5 боевых чатов сразу);
3. **Минимальный catch-up** — **автоматизировано** (см. ниже); раньше это был
   ручной шаг оператора, и 2026-08-04 он был пропущен при добавлении
   нескольких источников разом — `jsspeak`/`projects_jobs_feed` вытянули всю
   историю чата одним проходом (5297/2406 сообщений в один час), это и
   создало backlog, разобранный отдельно. С тех пор `services/ingestion.py::
   run_catchup` сам обнаруживает СОВЕРШЕННО новый источник (`source_cursors`
   пуст → `SourceCursorRepository.get() == 0`) и вместо
   `fetch_since(..., min_id=0)` (вся история чата) вызывает
   `TelegramSourceClient.latest_message_id` — один лёгкий запрос без
   получения истории — и сразу продвигает курсор до этого значения
   (`IngestionPipeline.seed_cursor`). `fetch_since` для НОВОГО источника
   теперь не вызывается вовсе; дальнейшие catch-up-проходы ловят только то,
   что появится после этого момента. Ручной шаг ниже (`seed_cursor`) как
   инструмент остаётся — например, если нужно сознательно взять чуть больше
   истории конкретного источника, — но для обычного добавления источника он
   больше не обязателен:

   ```python
   # выполнить локально, на staging/тестовой копии БД parser'а, ДО переноса
   # на прод-путь — не новый скрипт, не новая абстракция, один известный метод
   import asyncio
   from candidate_parser.storage.repositories import UnitOfWork, connect

   async def seed_cursor(db_path: str, source_id: str, known_last_message_id: int) -> None:
       conn = await connect(db_path)
       try:
           async with UnitOfWork(conn) as uow:
               await uow.cursors.advance(source_id, known_last_message_id)
       finally:
           await conn.close()

   asyncio.run(seed_cursor("/data/parser.sqlite3", "test_source_id", 123456))
   ```

   `advance` не двигает курсор назад (`WHERE excluded > текущего`) — безопасно
   вызывать даже если сомневаешься в точном значении, лишь бы не позже
   реального последнего сообщения (иначе часть истории будет пропущена, не
   проанализирована — тоже нежелательно, значение стоит брать чуть МЕНЬШЕ
   заведомо известного последнего id, не больше);
4. **Отсутствие внешней отправки** — прямое следствие п.1, здесь же и
   проверяется постфактум. `scripts/dry_run_recovery.py` (как и уже
   существующие `backup_db.py`/`restore_db.py`/`report_recovery.py`) не
   копируется в образ (`Dockerfile` копирует только `src/`/`migrations/`/
   `prompts/`) и требует установленного пакета `candidate_parser` — запускать
   с ХОСТА (тот же checkout репозитория, `.venv` активен), указав реальный
   путь к файлу базы (тот же принцип, что уже документирован для
   `backup_db.py` в `README.md`, п. «Эксплуатация» — путь к `parser.sqlite3`
   внутри named volume `candidate_parser_data`, а не bind-mount, поэтому
   реальный путь на хосте зависит от Docker storage driver, не фиксируется
   здесь как готовая команда):

   ```bash
   python scripts/dry_run_recovery.py <путь_к_базе> list   # [RO]
   ```

   Должен показывать dry-run кандидатов при наличии активности в тестовом
   источнике, не пустой список;
5. **Активное наблюдение** за healthcheck и логами БЕЗ PII, всё время
   запуска:

   ```bash
   docker compose up -d                        # [MUTATING+NETWORK]: первый реальный Telegram connect
   docker compose ps                           # [RO] health-статус
   docker compose logs -f parser | grep -v ...  # [RO], смотреть на WARNING/ERROR,
                                                 # логи уже не содержат PII по контракту
                                                 # (tests/security/test_secret_boundaries.py),
                                                 # но живое наблюдение — дополнительная проверка,
                                                 # не полагаться только на тесты
   ```

Дальнейшая раскатка (включение реальной отправки, добавление источников) —
`docs/phases/phase-10.md`, вне рамок этого документа: `DRY_RUN=false`
устанавливается ТОЛЬКО после стадий 1-9 `phase-10.md` (dry-run без отчётов →
ревью логов/базы → включить отчёты → по одному источнику → 24 часа
наблюдения → рестарт → бэкап → недоступность n8n/DeepSeek → 3-5 источников).

---

## Сводный Rollback

| Стадия | Откат |
|---|---|
| 2 (Redis up) | `docker compose -f n8n/redis-nonce-store.compose.yml down` |
| 4 (network connect) | `docker network disconnect n8n_nonce_net n8n` (без остановки n8n) |
| 4+2 полностью | disconnect → down → `docker network rm n8n_nonce_net` — n8n работает непрерывно на всех этапах |
| 6.1 сценарий Б (recreate) | пересоздать n8n из `n8n-inspect-backup.json` — см. Stage 6.1 |
| 8 (parser up) | `docker compose down` (volumes `parser_session`/`parser_data` остаются) |

Ни один откат этой таблицы не требует остановки/пересоздания n8n, КРОМЕ
Stage 6.1 сценария Б, который явно помечен как отдельный, самый рискованный
шаг всего документа.
