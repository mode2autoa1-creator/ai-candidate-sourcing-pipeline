# Base image пиньтся по digest, не по тегу: тег изменяем, digest — нет.
# BUILD_SPEC §16.2 запрещает latest.
# Обновлять digest вместе с версией Python; следит Dependabot.
#
# Digest зафиксирован (Stage 0.8 деплой-аудита, 2026-07-21) БЕЗ docker pull —
# через прямой запрос метаданных Docker Registry API v2 (анонимный
# pull-токен + запрос манифеста), тот же метод, что уже подтверждён для
# Redis (Stage 0.6). Точная команда, заголовок ответа с digest'ом и дата —
# в docs/DEPLOYMENT_RUNBOOK.md, Stage 0b (вынесено туда, не сюда: буквальный
# адрес registry-запроса в этом файле конфликтует с requirement «healthcheck
# без HTTP», см. test_dockerfile_healthcheck_is_local_not_http — та проверка
# ищет http-ссылки по всему файлу, не только рядом с HEALTHCHECK).
# Это digest манифест-листа (multi-arch index) для тега `3.12-slim` — то же
# значение, что записал бы `docker inspect --format='{{index .RepoDigests 0}}'
# python:3.12-slim` после реального pull. linux/amd64 внутри этого индекса
# подтверждён отдельно (submanifest
# sha256:cab2dbf575e971934a81e4622f5aba17aa7929719bd7e31033a3a83b97fd0464,
# platform linux/amd64) — совпадает с архитектурой production-сервера
# (Stage 0b деплой-аудита, 2026-07-21: x86_64/amd64).
FROM python:3.12-slim@sha256:57cd7c3a7a273101a6485ba99423ee568157882804b1124b4dd04266317710de AS builder

WORKDIR /build

# PIP_CONSTRAINT (не только -c на командной строке) распространяется и на
# ephemeral build-isolation venv, в котором pip ставит сам build-backend
# (`[build-system] requires`, pyproject.toml) — иначе pin в constraints.txt
# защищал бы только runtime-зависимости, но не setuptools, от которого тоже
# зависит воспроизводимость сборки (Stage 0.9 деплой-аудита, 2026-07-21).
ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_CONSTRAINT=/build/constraints.txt

COPY pyproject.toml constraints.txt ./
COPY src/ ./src/

# constraints.txt фиксирует ТОЧНУЮ версию внутри диапазонов pyproject.toml
# (полный runtime-граф + build-backend) — без него pip резолвил бы «любую
# версию, удовлетворяющую диапазону» заново при каждой пересборке, что
# тихо меняло бы фактическое содержимое образа со временем (см.
# constraints.txt — как сгенерирован и как обновлять).
RUN python -m venv /venv \
    && /venv/bin/pip install --no-cache-dir -c constraints.txt .

# ---------------------------------------------------------------------------
# Runtime
# ---------------------------------------------------------------------------
# Тот же digest, что и builder-стадия выше (один и тот же базовый образ) —
# см. комментарий там же про метод и дату резолва.
FROM python:3.12-slim@sha256:57cd7c3a7a273101a6485ba99423ee568157882804b1124b4dd04266317710de

# Non-root. UID фиксирован, чтобы права на volumes были предсказуемы.
RUN groupadd -g 10001 parser \
    && useradd -u 10001 -g parser -M -s /usr/sbin/nologin parser

COPY --from=builder /venv /venv

WORKDIR /app
COPY --chown=parser:parser src/ ./src/
COPY --chown=parser:parser migrations/ ./migrations/
COPY --chown=parser:parser prompts/ ./prompts/

# Точки монтирования. Всё остальное — read-only (см. docker-compose.yml).
#   /session — Telethon session, права 0700, самый чувствительный актив
#   /data    — SQLite + бэкапы, содержит PII
RUN mkdir -p /session /data && chown parser:parser /session /data && chmod 700 /session

ENV PATH="/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app/src

# Числовая форма (не `USER parser`) — дословно совпадает с `user: "10001:10001"`
# в docker-compose.yml (Stage 0.9 деплой-аудита, 2026-07-21): Docker сверяет
# UID/GID контейнера с volume-правами по числу, а не по имени — так Dockerfile
# и Compose буквально согласованы, а не совпадают "случайно" при условии, что
# кто-то не забыл синхронизировать оба места. Именованная запись `parser` в
# /etc/passwd/group сохранена (groupadd/useradd выше, chown ниже) — для
# `id`/`ps`/логов, не для самой директивы USER.
USER 10001:10001

# Healthcheck по файлу heartbeat, а не по HTTP.
# Поднимать веб-сервер ради healthcheck запрещено (BUILD_SPEC §3.2):
# у parser нет входящих запросов, и порт ему не нужен.
HEALTHCHECK --interval=60s --timeout=10s --start-period=30s --retries=3 \
    CMD ["python", "-m", "candidate_parser.health"]

ENTRYPOINT ["python", "-m", "candidate_parser.main"]
