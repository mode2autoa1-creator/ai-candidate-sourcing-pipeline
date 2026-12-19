"""Статические проверки `Dockerfile`/`docker-compose.yml` (Phase 8, SECURITY §6).

Полностью offline: парсинг YAML/текста файлов, БЕЗ `docker build`/`docker
run`/`docker compose` — требование задачи «Docker реально не запускать, если
окружение недоступно». Реальный build/run/non-root/image-history уже
проверяет `.github/workflows/ci.yml` (`docker` job) на реальном Docker в CI —
эти тесты НЕ дублируют его, а фиксируют структурные свойства файлов, которые
можно и нужно проверять локально, без Docker вообще, и которые CI пока не
проверяет статически (например, `read_only`/`cap_drop`/`security_opt`,
которые `docker run -u` не покрывает).
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
COMPOSE = yaml.safe_load((REPO / "docker-compose.yml").read_text(encoding="utf-8"))
DOCKERFILE_TEXT = (REPO / "Dockerfile").read_text(encoding="utf-8")
PARSER_SERVICE = COMPOSE["services"]["parser"]


# --- docker-compose.yml: hardening (SECURITY.md §6) ---------------------------


def test_compose_parses_as_valid_yaml() -> None:
    assert "services" in COMPOSE
    assert "parser" in COMPOSE["services"]


def test_parser_runs_as_fixed_non_root_uid() -> None:
    """UID фиксирован (не просто "не root") — предсказуемые права на volumes
    (Dockerfile: `useradd -u 10001`)."""
    assert PARSER_SERVICE["user"] == "10001:10001"


def test_parser_filesystem_is_read_only() -> None:
    assert PARSER_SERVICE["read_only"] is True


def test_parser_drops_all_capabilities() -> None:
    assert PARSER_SERVICE["cap_drop"] == ["ALL"]


def test_parser_has_no_new_privileges() -> None:
    assert "no-new-privileges:true" in PARSER_SERVICE["security_opt"]


def test_parser_publishes_no_ports() -> None:
    """У parser нет входящих запросов (SECURITY.md §6) — ни в `ports:`
    (host-публикация), ни в `expose:` (даже внутри compose-сети)."""
    assert "ports" not in PARSER_SERVICE
    assert "expose" not in PARSER_SERVICE


def test_parser_image_is_not_latest() -> None:
    """BUILD_SPEC §16.2 запрещает `latest` — тег изменяем, детерминированный
    деплой требует фиксированной версии."""
    image = PARSER_SERVICE["image"]
    assert not image.endswith(":latest")
    assert ":" in image  # тег присутствует явно, не подразумевается


def test_parser_reads_secrets_only_from_env_file_not_inline() -> None:
    """Секреты идут через `env_file: .env` (не в репозитории, SECURITY.md
    §11) — никогда не встроены в сам `docker-compose.yml` как литералы."""
    assert PARSER_SERVICE.get("env_file") == ".env"
    inline_env = PARSER_SERVICE.get("environment")
    if inline_env:
        joined = str(inline_env).lower()
        for forbidden in ("api_hash", "api_id", "hmac_secret", "token", "password"):
            assert forbidden not in joined


def test_session_and_data_volumes_are_declared_and_mounted() -> None:
    """Telethon session (полный доступ к аккаунту) и SQLite (PII) — на
    отдельных именованных volumes, не anonymous/bind в произвольное место."""
    volumes = PARSER_SERVICE["volumes"]
    mount_targets = {v.split(":")[1] for v in volumes if isinstance(v, str) and ":" in v}
    assert "/session" in mount_targets
    assert "/data" in mount_targets
    assert "parser_session" in COMPOSE["volumes"]
    assert "parser_data" in COMPOSE["volumes"]


def test_config_directory_is_mounted_read_only() -> None:
    volumes = PARSER_SERVICE["volumes"]
    config_mount = next((v for v in volumes if isinstance(v, str) and "/app/config" in v), None)
    assert config_mount is not None
    assert config_mount.endswith(":ro")


def test_tmpfs_provides_writable_tmp_for_heartbeat() -> None:
    """`read_only: true` требует writable `/tmp` — единственное место, куда
    `services/heartbeat.py` может писать (Phase 8, `HEARTBEAT_PATH`
    по умолчанию `/tmp/candidate_parser.heartbeat`)."""
    tmpfs = PARSER_SERVICE["tmpfs"]
    entries = tmpfs if isinstance(tmpfs, list) else [tmpfs]
    assert any(str(e).startswith("/tmp:") for e in entries)
    assert any("noexec" in str(e) for e in entries)


def test_external_n8n_network_is_not_created_by_this_compose() -> None:
    """Parser подключается к УЖЕ работающей сети n8n, не создаёт свою
    (docker-compose.yml, шапка файла) — `external: true` обязателен."""
    network = COMPOSE["networks"]["n8n_network"]
    assert network["external"] is True


def test_n8n_network_name_is_a_required_variable_not_a_literal_placeholder() -> None:
    """Регресс-тест (Stage 0.6, 2026-07-21): раньше здесь был литеральный
    `CHANGE_ME_n8n_network`, который НЕ ломает `docker compose config`/`up`
    (в отличие от плейсхолдеров digest'ов, которые ломают `build`) — сеть с
    таким именем могла случайно существовать. Теперь — обязательная
    Compose-переменная с `:?` (fail-fast без значения), см. `.env.example`."""
    name = COMPOSE["networks"]["n8n_network"]["name"]
    assert "CHANGE_ME" not in name
    assert name.startswith("${N8N_NETWORK_NAME:?")


def test_parser_service_does_not_join_redis_nonce_network() -> None:
    """Изоляция двух независимых compose-проектов (Stage 0.7 аудита,
    2026-07-21): у parser'а нет причин заходить в приватную сеть Redis —
    только n8n состоит в обеих сетях."""
    assert "n8n_nonce_net" not in PARSER_SERVICE["networks"]


def test_documented_n8n_hostname_matches_dedicated_network_design() -> None:
    """Архитектура подтверждена Stage 0.7 (2026-07-21): на выделенной
    user-defined bridge-сети parser обращается к n8n по DNS-имени контейнера
    `n8n`; порт подтверждён Stage 0.5 деплой-аудита (`docker inspect n8n` →
    published port 5678/tcp) — не изобретён."""
    env_example = (REPO / ".env.example").read_text(encoding="utf-8")
    assert "N8N_BASE_URL=http://n8n:5678" in env_example


def test_resource_limits_are_set() -> None:
    """Лёгкий профиль нагрузки (3-5 чатов) — лимиты защищают n8n от того,
    что parser его уронит."""
    resources = PARSER_SERVICE["deploy"]["resources"]
    assert "limits" in resources
    assert resources["limits"]["memory"]


def test_log_rotation_is_configured() -> None:
    """Логи не растут бесконечно (PROJECT_LOGIC §20)."""
    logging_config = PARSER_SERVICE["logging"]
    assert logging_config["options"]["max-size"]
    assert logging_config["options"]["max-file"]


# --- Dockerfile: hardening ------------------------------------------------------


def test_dockerfile_runs_as_non_root_user() -> None:
    """Числовая форма (Stage 0.9, 2026-07-21) — было `USER parser`, стало
    `USER 10001:10001`, дословно как `docker-compose.yml`'s `user:
    "10001:10001"` (см. test_dockerfile_and_compose_agree_on_uid_gid)."""
    lines = [line.strip() for line in DOCKERFILE_TEXT.splitlines()]
    user_directives = [line for line in lines if line.startswith("USER ")]
    assert user_directives == ["USER 10001:10001"]


def test_dockerfile_and_compose_agree_on_uid_gid() -> None:
    """Регресс-тест (Stage 0.9, 2026-07-21): Dockerfile создаёт uid/gid 10001
    (`useradd -u 10001 -g parser`), docker-compose.yml задаёт `user:
    "10001:10001"` — расхождение здесь означало бы, что контейнер запускается
    от другого UID, чем тот, которому принадлежат файлы/volumes."""
    assert "useradd -u 10001 -g parser" in DOCKERFILE_TEXT
    assert "groupadd -g 10001 parser" in DOCKERFILE_TEXT
    assert PARSER_SERVICE["user"] == "10001:10001"
    assert "USER 10001:10001" in DOCKERFILE_TEXT


def test_dockerfile_named_passwd_entry_is_preserved_for_ownership() -> None:
    """Числовая `USER` не отменяет именованную запись `parser` в /etc/passwd —
    `chown parser:parser` (COPY/RUN ниже) по-прежнему резолвит имя в тот же
    UID 10001, что и числовой `USER`."""
    assert "chown parser:parser /session /data" in DOCKERFILE_TEXT
    assert "COPY --chown=parser:parser" in DOCKERFILE_TEXT


def test_dockerfile_writable_directories_are_owned_by_the_runtime_user() -> None:
    """/session и /data — единственные writable-пути при `read_only: true`
    (кроме tmpfs /tmp) — должны принадлежать тому же uid, что и `USER`."""
    assert "mkdir -p /session /data && chown parser:parser /session /data" in DOCKERFILE_TEXT


def test_dockerfile_declares_no_exposed_ports() -> None:
    assert "EXPOSE" not in DOCKERFILE_TEXT


def test_dockerfile_healthcheck_is_local_not_http() -> None:
    """Requirement Phase 8: healthcheck без HTTP-порта/сети — по файлу
    heartbeat (`candidate_parser.health`), не `curl`/`wget`/HTTP-эндпоинт."""
    assert "HEALTHCHECK" in DOCKERFILE_TEXT
    assert "candidate_parser.health" in DOCKERFILE_TEXT
    for forbidden in ("curl", "wget", "http://", "https://"):
        assert forbidden not in DOCKERFILE_TEXT.lower()


def test_dockerfile_base_image_pinned_by_digest() -> None:
    """BUILD_SPEC §16.2: тег изменяем, digest — нет. Оба стейджа обязаны
    быть закреплены (плейсхолдер `sha256:aaa...` до реального Phase 8 на
    сервере — уже намеренно ломает `docker build`, requirement «плейсхолдеры
    не должны проходить без fail-fast»: неразрешимый digest = build fails)."""
    assert DOCKERFILE_TEXT.count("@sha256:") >= 2  # builder + runtime стейджи


def test_dockerfile_base_image_digest_is_not_the_old_placeholder() -> None:
    """Регресс-тест (Stage 0.8, 2026-07-21): раньше здесь был
    `sha256:aaaa...` (64 символа `a`) — синтаксически валидный, но
    нерезолвящийся digest, намеренно ломающий build fail-fast. Теперь —
    реальный digest, полученный через Docker Registry API (docs/
    DEPLOYMENT_RUNBOOK.md, Stage 0b)."""
    assert "a" * 64 not in DOCKERFILE_TEXT


def test_dockerfile_does_not_use_mutable_latest_tag() -> None:
    assert ":latest" not in DOCKERFILE_TEXT


def test_dockerfile_both_stages_pin_the_identical_base_digest() -> None:
    """Builder и runtime — один и тот же базовый образ (комментарий в
    Dockerfile) — расхождение digest'ов между стадиями было бы багом, не
    оптимизацией."""
    digests = re.findall(r"python:3\.12-slim@(sha256:[0-9a-f]{64})", DOCKERFILE_TEXT)
    assert len(digests) == 2
    assert digests[0] == digests[1]


def test_dockerfile_digest_matches_documented_digest_in_runbook() -> None:
    """Расхождение Dockerfile vs документации — признак того, что digest
    обновили в одном месте и забыли синхронизировать другое.

    Источник истины для этого digest — `DEPLOYMENT_RUNBOOK.md` (Stage 0b,
    процедура резолва), не `PROJECT_STATE.md` — последний с 2026-08-13
    хранит только текущий срез, не историю инфраструктурных решений
    (см. `PROJECT_STATE.md`, шапка файла)."""
    digests = re.findall(r"python:3\.12-slim@(sha256:[0-9a-f]{64})", DOCKERFILE_TEXT)
    assert digests
    runbook = (REPO / "docs" / "DEPLOYMENT_RUNBOOK.md").read_text(encoding="utf-8")
    assert digests[0] in runbook


def test_dockerfile_never_copies_env_session_or_data_into_the_image() -> None:
    """.dockerignore уже исключает эти пути из build context (defense в
    глубину №1) — здесь дополнительно фиксируем, что сам `Dockerfile` не
    пытается их `COPY` явным путём (defense в глубину №2: `.dockerignore`
    можно случайно изменить/удалить, отдельная проверка Dockerfile — нет)."""
    forbidden_targets = (
        ".env",
        ".session",
        "data/",
        "backups/",
        ".sqlite3",
        "config/sources.yaml",
        "config/vacancies.yaml",
        "config/filters.yaml",
    )
    for line in DOCKERFILE_TEXT.splitlines():
        stripped = line.strip()
        if not stripped.upper().startswith("COPY"):
            continue
        for forbidden in forbidden_targets:
            assert forbidden not in stripped, f"Dockerfile COPY трогает {forbidden!r}: {stripped!r}"


def test_dockerfile_session_directory_has_restrictive_permissions() -> None:
    assert "chmod 700 /session" in DOCKERFILE_TEXT


def test_dockerfile_declares_no_secret_build_args_or_env() -> None:
    """Секреты никогда не должны быть `ARG`/`ENV` (попали бы в `docker
    history` — requirement «отсутствие секретов»)."""
    lowered = DOCKERFILE_TEXT.lower()
    for forbidden in ("api_hash", "api_key", "bot_token", "hmac_secret", "deepseek"):
        assert forbidden not in lowered


def test_dockerfile_entrypoint_is_the_thin_main_wrapper() -> None:
    assert 'ENTRYPOINT ["python", "-m", "candidate_parser.main"]' in DOCKERFILE_TEXT


# --- Dependency lock/constraints (Stage 0.9, 2026-07-21) ---------------------


CONSTRAINTS_TEXT = (REPO / "constraints.txt").read_text(encoding="utf-8")
PYPROJECT_TEXT = (REPO / "pyproject.toml").read_text(encoding="utf-8")


def _normalize_package_name(name: str) -> str:
    """PEP 503: сравнение имён пакетов регистронезависимо, `-`/`_`/`.`
    эквивалентны."""
    return re.sub(r"[-_.]+", "-", name).lower()


def test_dockerfile_installs_from_the_constraints_file() -> None:
    """Регресс-тест (Stage 0.9, 2026-07-21): без `-c constraints.txt` pip
    резолвил бы «любую версию, удовлетворяющую диапазону» заново при каждой
    пересборке — тихий дрейф окружения."""
    assert "COPY pyproject.toml constraints.txt ./" in DOCKERFILE_TEXT
    assert "pip install --no-cache-dir -c constraints.txt ." in DOCKERFILE_TEXT


def test_dockerfile_pins_build_backend_via_pip_constraint() -> None:
    """`PIP_CONSTRAINT` действует и на ephemeral build-isolation venv, где pip
    ставит сам build-backend (`[build-system] requires`, pyproject.toml) —
    без этого constraints.txt защищал бы только runtime-зависимости."""
    assert "PIP_CONSTRAINT=/build/constraints.txt" in DOCKERFILE_TEXT


def test_constraints_file_pins_are_exact_versions_not_ranges() -> None:
    """Каждая непустая, не-комментарийная строка — точный `==` pin, не
    диапазон (`>=`/`<`) — иначе файл не решает проблему дрейфа, ради которой
    существует."""
    for line in CONSTRAINTS_TEXT.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        assert re.fullmatch(r"[A-Za-z0-9._-]+==[A-Za-z0-9.!+]+", stripped), (
            f"constraints.txt: строка не является точным pin'ом: {stripped!r}"
        )


def test_constraints_file_does_not_fabricate_hashes() -> None:
    """Хэши (`pip --require-hashes`) сознательно не используются (см.
    заголовок constraints.txt) — если когда-нибудь появятся, они обязаны быть
    получены из реальных метаданных PyPI, не придуманы; отсутствие — самая
    безопасная проверка того, что никто не вписал `--hash=` вручную."""
    assert "--hash=" not in CONSTRAINTS_TEXT


def test_constraints_file_pins_every_direct_pyproject_dependency() -> None:
    """Консистентность pyproject.toml ↔ constraints.txt (requirement Stage
    0.9, п.3): каждая прямая runtime-зависимость из `dependencies` обязана
    иметь точный pin здесь — расхождение означает, что кто-то добавил
    зависимость в pyproject.toml и забыл перегенерировать constraints.txt."""
    import tomllib

    pyproject = tomllib.loads(PYPROJECT_TEXT)
    direct_deps = pyproject["project"]["dependencies"]
    direct_names = {
        _normalize_package_name(re.split(r"[<>=!~;\s]", dep, maxsplit=1)[0]) for dep in direct_deps
    }

    pinned_names = set()
    for line in CONSTRAINTS_TEXT.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        name = stripped.split("==")[0]
        pinned_names.add(_normalize_package_name(name))

    missing = direct_names - pinned_names
    assert not missing, f"constraints.txt не содержит pin для прямых зависимостей: {missing}"


def test_constraints_file_is_generated_not_hand_pinned_arbitrarily() -> None:
    """constraints.txt обязан документировать метод и дату регенерации —
    иначе будущий maintainer не сможет доверять или обновить pin'ы (см.
    requirement «document how the lock artifact is generated»)."""
    assert "Как сгенерировано" in CONSTRAINTS_TEXT
    assert "2026-07-21" in CONSTRAINTS_TEXT
