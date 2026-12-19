"""Статические проверки `n8n/redis-nonce-store.compose.yml` (ADR-0012, Stage 0.6
деплой-аудита 2026-07-21).

Полностью offline: парсинг YAML, БЕЗ `docker pull`/`docker compose up` — этот
compose-файл ни разу не запускался (файл собственной шапки: «ПЛАН, НЕ
ПРИМЕНЁН»). До этого прохода у файла не было НИ ОДНОГО теста — ни здесь, ни в
CI (`.github/workflows/ci.yml`'s `docker`-job проверяет только корневой
`docker-compose.yml`/`Dockerfile` parser'а, этот sidecar — отдельный,
независимый compose-проект, никогда не собирался/не запускался вообще).
"""

from __future__ import annotations

from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
PARSER_COMPOSE_TEXT = (REPO / "docker-compose.yml").read_text(encoding="utf-8")
REDIS_COMPOSE_TEXT = (REPO / "n8n" / "redis-nonce-store.compose.yml").read_text(encoding="utf-8")
PARSER_COMPOSE = yaml.safe_load(PARSER_COMPOSE_TEXT)
REDIS_COMPOSE = yaml.safe_load(REDIS_COMPOSE_TEXT)
REDIS_SERVICE = REDIS_COMPOSE["services"]["redis-nonce-store"]


def test_redis_compose_parses_as_valid_yaml() -> None:
    assert "services" in REDIS_COMPOSE
    assert "redis-nonce-store" in REDIS_COMPOSE["services"]


def test_redis_image_is_pinned_by_digest() -> None:
    """Регресс-тест (Stage 0.6, 2026-07-21): раньше `image: redis:7.4-alpine`
    без digest — mutable-тег, который мог измениться под ногами между pull'ами
    (BUILD_SPEC §16.2, тот же приём, что Dockerfile parser'а)."""
    image = REDIS_SERVICE["image"]
    assert "@sha256:" in image
    tag, _, digest = image.partition("@")
    assert tag == "redis:7.4-alpine"  # человекочитаемый тег сохранён рядом с digest
    assert digest.startswith("sha256:")
    assert len(digest) == len("sha256:") + 64


def test_redis_publishes_no_ports() -> None:
    """Единственный путь к Redis — internal-сеть `n8n_nonce_net` (файл, шапка).
    Публикация порта на хост или наружу ломает изоляцию."""
    assert "ports" not in REDIS_SERVICE
    assert "expose" not in REDIS_SERVICE


def test_redis_runs_as_fixed_non_root_uid() -> None:
    assert REDIS_SERVICE["user"] == "999:999"


def test_redis_filesystem_is_read_only() -> None:
    assert REDIS_SERVICE["read_only"] is True


def test_redis_drops_all_capabilities() -> None:
    assert REDIS_SERVICE["cap_drop"] == ["ALL"]


def test_redis_has_no_new_privileges() -> None:
    assert "no-new-privileges:true" in REDIS_SERVICE["security_opt"]


def test_redis_resource_limits_are_set() -> None:
    """Профиль нагрузки: тысячи эфемерных ключей ≤610с TTL (файл, шапка)."""
    resources = REDIS_SERVICE["deploy"]["resources"]
    assert resources["limits"]["memory"]
    assert resources["limits"]["cpus"]


def test_redis_password_is_a_required_variable_not_a_literal() -> None:
    """`REDIS_NONCE_PASSWORD` должен приходить из окружения (`:?` — fail-fast
    без значения), никогда не быть литералом внутри compose-файла."""
    env = REDIS_SERVICE["environment"]
    value = env["REDIS_NONCE_PASSWORD"]
    assert value.startswith("${REDIS_NONCE_PASSWORD:?")


def test_redis_service_does_not_join_parser_network() -> None:
    """Изоляция (Stage 0.7 аудита, 2026-07-21): Redis подключается только к
    своей internal-сети `n8n_nonce_net`, не к выделенной parser↔n8n сети —
    только n8n состоит в обеих."""
    assert REDIS_SERVICE["networks"] == ["n8n_nonce_net"]


def test_redis_network_is_new_internal_not_external() -> None:
    """В отличие от parser'а (подключается к УЖЕ существующей внешней сети
    n8n), Redis-sidecar создаёт СВОЮ новую internal-сеть — n8n подключается
    отдельной живой командой `docker network connect` (файл, шапка/«Активация»)."""
    network = REDIS_COMPOSE["networks"]["n8n_nonce_net"]
    assert network.get("external") is not True
    assert network["internal"] is True


def test_redis_network_has_explicit_pinned_name() -> None:
    """Регресс-тест (аудит 2026-07-21, requirement 6 предыдущего прохода):
    без явного `name:` Compose называет сеть `<project>_n8n_nonce_net`,
    завися от рабочей директории вызова — ломая буквальные ссылки на
    `n8n_nonce_net` в `docker network connect`/`disconnect` и в DESIGN.md."""
    assert REDIS_COMPOSE["networks"]["n8n_nonce_net"]["name"] == "n8n_nonce_net"


def test_redis_has_no_persistent_volume() -> None:
    """ADR-0012 (round 2): persistence отключена (`--save ""`, без AOF) —
    сознательно без volume для `/data` (файл, шапка)."""
    volumes = REDIS_SERVICE.get("volumes", [])
    assert not any("/data" in str(v) for v in volumes)


# --- Изоляция двух независимых compose-проектов ------------------------------


def test_parser_and_redis_compose_projects_do_not_share_services_or_networks() -> None:
    """Parser и Redis-sidecar — два независимых compose-проекта (никогда не
    запускаются вместе `-f docker-compose.yml -f n8n/redis-nonce-store.compose
    .yml`, DESIGN.md). Пересекающиеся имена сервисов/сетей — признак
    случайного слияния конфигураций."""
    parser_services = set(PARSER_COMPOSE["services"])
    redis_services = set(REDIS_COMPOSE["services"])
    assert parser_services.isdisjoint(redis_services)

    parser_networks = set(PARSER_COMPOSE.get("networks", {}))
    redis_networks = set(REDIS_COMPOSE.get("networks", {}))
    assert parser_networks.isdisjoint(redis_networks)


def test_neither_compose_file_uses_include_to_merge_the_other() -> None:
    """Compose v2 `include:` мог бы незаметно слить оба проекта в один — ни
    один файл не должен ссылаться на другой таким образом."""
    assert "include" not in PARSER_COMPOSE
    assert "include" not in REDIS_COMPOSE


def test_docs_never_invoke_both_compose_files_together() -> None:
    """Ни один документ не должен запускать оба файла одной командой
    (`-f docker-compose.yml -f n8n/redis-nonce-store.compose.yml`) — они
    управляются и активируются отдельно (DESIGN.md, DEPLOYMENT_RUNBOOK.md)."""
    docs = [
        REPO / "README.md",
        REPO / "docs" / "DEPLOYMENT_RUNBOOK.md",
        REPO / "n8n" / "workflows" / "DESIGN.md",
    ]
    for doc in docs:
        for line in doc.read_text(encoding="utf-8").splitlines():
            if "docker-compose.yml" in line and "redis-nonce-store.compose.yml" in line:
                raise AssertionError(f"{doc}: {line!r} упоминает оба compose-файла в одной строке")
