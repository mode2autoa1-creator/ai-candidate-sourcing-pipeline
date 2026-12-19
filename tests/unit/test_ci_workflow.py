"""Статические проверки `.github/workflows/ci.yml` (Stage 0.9 деплой-аудита,
2026-07-21).

Полностью offline: парсинг YAML/текста файла, БЕЗ реального запуска Actions.
До этого прохода `ci.yml` не имел ни одного теста, читающего его содержимое
программно — реальные CI-баги (например, отсутствие exemption для
`N8N_NETWORK_NAME` в regex-проверке `.env.example`, и ложные срабатывания
проверки deprecated-model-name на `n8n/workflows/DESIGN.md`) были найдены
только ручной репродукцией shell-команд из файла, не тестами.
"""

from __future__ import annotations

from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
CI_TEXT = (REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
CI_YAML = yaml.safe_load(CI_TEXT)


def _docker_job_steps() -> list[dict]:
    return CI_YAML["jobs"]["docker"]["steps"]


def _all_steps() -> list[dict]:
    steps = []
    for job in CI_YAML["jobs"].values():
        steps.extend(job["steps"])
    return steps


def _step(name: str) -> dict:
    for step in _all_steps():
        if step.get("name") == name:
            return step
    raise AssertionError(f"шаг {name!r} не найден ни в одном job'е ci.yml")


def test_ci_parses_as_valid_yaml() -> None:
    assert "docker" in CI_YAML["jobs"]
    assert "security" in CI_YAML["jobs"]


def test_docker_build_step_does_not_tolerate_failure() -> None:
    """Регресс-тест (Stage 0.9, 2026-07-21): реальная сборка подтверждена
    владельцем (`docker build --platform linux/amd64`, 2026-07-21) — CI
    больше не имеет права молча проглатывать провал `docker build`."""
    build_step = _step("Build image")
    assert "continue-on-error" not in build_step


def test_docker_build_step_targets_linux_amd64_explicitly() -> None:
    assert "--platform linux/amd64" in _step("Build image")["run"]


def test_smoke_verification_step_exists_and_checks_expected_properties() -> None:
    smoke = _step("Image smoke verification")["run"]
    assert "platform.machine()" in smoke  # архитектура
    assert "platform.system()" in smoke  # ОС
    assert "candidate_parser.main" in smoke  # entrypoint-модуль существует
    assert "candidate_parser.health" in smoke  # healthcheck-модуль существует
    assert "10001" in smoke  # ожидаемый UID:GID


def test_smoke_verification_uses_hardened_docker_run_flags() -> None:
    smoke = _step("Image smoke verification")["run"]
    flags = ("--rm", "--network none", "--read-only", "--cap-drop ALL")
    for flag in flags:
        assert flag in smoke
    assert "--security-opt no-new-privileges" in smoke


def test_smoke_verification_never_invokes_the_real_entrypoint() -> None:
    """Реальный `ENTRYPOINT` (`candidate_parser.main`) не должен запускаться —
    только `--entrypoint python ... -c "import ..."` (см. Dockerfile: `main()`
    вызывается лишь под `if __name__ == '__main__':`, обычный import — нет)."""
    smoke = _step("Image smoke verification")["run"]
    assert "--entrypoint python" in smoke
    assert "candidate_parser.main.main()" not in smoke


def test_smoke_verification_requires_no_real_secrets() -> None:
    """Smoke-проверка не должна ссылаться на GitHub secrets вообще — образ
    проверяется без Telegram/n8n/реальных credentials."""
    smoke = _step("Image smoke verification")["run"]
    assert "${{ secrets." not in smoke


def test_docker_job_never_publishes_the_image() -> None:
    """Ни один шаг `docker`-job'а не должен пушить образ в registry —
    сборка только локальная, для верификации."""
    for step in _docker_job_steps():
        run = step.get("run", "") or ""
        uses = step.get("uses", "") or ""
        assert "docker push" not in run
        assert "docker/login-action" not in uses
        assert "docker/build-push-action" not in uses


def test_deprecated_model_name_check_excludes_markdown_docs() -> None:
    """Регресс-тест (Stage 0.9, 2026-07-21): раньше `n8n/workflows/DESIGN.md`
    (обсуждает миграцию с deepseek-chat намеренно, ADR-0010) ложно ловился
    этой проверкой — исправлено добавлением `--exclude='*.md'`, при этом
    `src/`/`prompts/`/`n8n/`/`config/` по-прежнему сканируются целиком."""
    check = _step("No deprecated model name")["run"]
    assert "--exclude='*.md'" in check
    for target in ("src/", "prompts/", "n8n/", "config/"):
        assert target in check


def test_env_example_placeholder_check_exempts_network_name_variable() -> None:
    """Регресс-тест (Stage 0.6/0.7 → исправлено Stage 0.8, 2026-07-21): эта
    проверка использует СВОЙ, отдельный от `tests/test_smoke.py`, regex —
    `N8N_NETWORK_NAME` (имя Docker-сети, не секрет) должен быть в исключениях,
    иначе CI падает на переменной, добавленной для parser↔n8n network."""
    check = _step("Placeholders only in .env.example")["run"]
    assert "N8N_NETWORK_NAME=" in check
