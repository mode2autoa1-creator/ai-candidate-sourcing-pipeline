"""`bootstrap.load_app_config` — fail-fast разбор окружения (offline runtime bootstrap).

Ничего здесь не трогает сеть/диск/Telegram — только словарь `env` → `AppConfig`
или `ConfigError`. Секреты (`TELEGRAM_API_HASH`/`PARSER_N8N_HMAC_SECRET`) везде
получают заведомо узнаваемые значения (`SENTINEL_*`), чтобы тесты могли строго
проверить их отсутствие в тексте любой ошибки и в `repr(AppConfig)`
(requirement 5 задачи: секреты нигде не логируются).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from candidate_parser.bootstrap import load_app_config
from candidate_parser.domain.errors import ConfigError

SENTINEL_API_HASH = "sentinel-telegram-api-hash-do-not-leak"
SENTINEL_HMAC_SECRET = "sentinel-hmac-secret-do-not-leak"


def _valid_env(**overrides: str) -> dict[str, str]:
    env = {
        "TELEGRAM_API_ID": "12345",
        "TELEGRAM_API_HASH": SENTINEL_API_HASH,
        "TELETHON_SESSION_PATH": "/session/parser.session",
        "N8N_BASE_URL": "http://n8n:5678/",
        "N8N_ANALYSIS_WEBHOOK_PATH": "/webhook/candidate-message-analysis",
        "N8N_REPORT_WEBHOOK_PATH": "/webhook/send-candidate-report",
        "PARSER_N8N_HMAC_SECRET": SENTINEL_HMAC_SECRET,
        "DATABASE_PATH": "/data/parser.sqlite3",
    }
    env.update(overrides)
    return env


# --- счастливый путь -----------------------------------------------------------


def test_valid_env_produces_expected_app_config() -> None:
    config = load_app_config(_valid_env())

    assert config.telegram_api_id == 12345
    assert config.telegram_api_hash == SENTINEL_API_HASH
    assert config.telethon_session_path == "/session/parser.session"
    # Хвостовой "/" у N8N_BASE_URL не даёт двойной "//" на стыке с путём.
    assert config.n8n_analysis_url == "http://n8n:5678/webhook/candidate-message-analysis"
    assert config.n8n_report_url == "http://n8n:5678/webhook/send-candidate-report"
    assert config.n8n_hmac_secret == SENTINEL_HMAC_SECRET.encode("utf-8")
    assert config.database_path == "/data/parser.sqlite3"
    assert config.config_dir == Path("config")


def test_default_config_dir_can_be_overridden() -> None:
    config = load_app_config(_valid_env(), config_dir=Path("/tmp/custom-config"))
    assert config.config_dir == Path("/tmp/custom-config")


def test_defaults_applied_for_optional_operational_knobs() -> None:
    config = load_app_config(_valid_env())
    assert config.catchup_interval_seconds == 180.0
    # Requirement: без ANALYSIS_INTERVAL_SECONDS используется тот же кадэнс,
    # что и у catch-up — явный, задокументированный дефолт, не 0/None.
    assert config.analysis_interval_seconds == 180.0
    # Тот же приём: без CANDIDATE_INDEX_INTERVAL_SECONDS используется кадэнс
    # анализа, а не отдельная магическая константа.
    assert config.candidate_index_interval_seconds == 180.0
    # Тот же приём: без REPORT_INTERVAL_SECONDS используется кадэнс
    # Candidate Index, а не отдельная магическая константа.
    assert config.report_interval_seconds == 180.0
    # Heartbeat — дефолты из health.py (единственный источник правды и для
    # writer'а, и для checker'а, requirement Phase 8: не рассинхронизировать).
    assert config.heartbeat_path == "/tmp/candidate_parser.heartbeat"
    assert config.heartbeat_interval_seconds == 20.0
    assert config.n8n_timeout_seconds == 60.0
    assert config.log_level == 20  # logging.INFO


def test_analysis_interval_can_be_configured_independently_of_catchup() -> None:
    config = load_app_config(
        _valid_env(CATCHUP_INTERVAL_SECONDS="120", ANALYSIS_INTERVAL_SECONDS="45")
    )
    assert config.catchup_interval_seconds == 120.0
    assert config.analysis_interval_seconds == 45.0


def test_candidate_index_interval_defaults_to_analysis_interval_not_catchup() -> None:
    config = load_app_config(
        _valid_env(CATCHUP_INTERVAL_SECONDS="120", ANALYSIS_INTERVAL_SECONDS="45")
    )
    assert config.candidate_index_interval_seconds == 45.0


def test_candidate_index_interval_can_be_configured_independently() -> None:
    config = load_app_config(
        _valid_env(
            CATCHUP_INTERVAL_SECONDS="120",
            ANALYSIS_INTERVAL_SECONDS="45",
            CANDIDATE_INDEX_INTERVAL_SECONDS="10",
        )
    )
    assert config.candidate_index_interval_seconds == 10.0


def test_report_interval_defaults_to_candidate_index_interval_not_analysis() -> None:
    config = load_app_config(
        _valid_env(
            CATCHUP_INTERVAL_SECONDS="120",
            ANALYSIS_INTERVAL_SECONDS="45",
            CANDIDATE_INDEX_INTERVAL_SECONDS="10",
        )
    )
    assert config.report_interval_seconds == 10.0


def test_report_interval_can_be_configured_independently() -> None:
    config = load_app_config(
        _valid_env(
            CATCHUP_INTERVAL_SECONDS="120",
            ANALYSIS_INTERVAL_SECONDS="45",
            CANDIDATE_INDEX_INTERVAL_SECONDS="10",
            REPORT_INTERVAL_SECONDS="3",
        )
    )
    assert config.report_interval_seconds == 3.0


def test_heartbeat_interval_can_be_configured_independently() -> None:
    config = load_app_config(_valid_env(HEARTBEAT_INTERVAL_SECONDS="5"))
    assert config.heartbeat_interval_seconds == 5.0


def test_heartbeat_path_can_be_configured() -> None:
    config = load_app_config(_valid_env(HEARTBEAT_PATH="/data/heartbeat.txt"))
    assert config.heartbeat_path == "/data/heartbeat.txt"


def test_blank_heartbeat_path_falls_back_to_default() -> None:
    config = load_app_config(_valid_env(HEARTBEAT_PATH="   "))
    assert config.heartbeat_path == "/tmp/candidate_parser.heartbeat"


@pytest.mark.parametrize(
    ("name", "level"),
    [("DEBUG", 10), ("INFO", 20), ("WARNING", 30), ("ERROR", 40), ("CRITICAL", 50)],
)
def test_log_level_names_map_to_stdlib_levels(name: str, level: int) -> None:
    config = load_app_config(_valid_env(LOG_LEVEL=name))
    assert config.log_level == level


def test_log_level_is_case_insensitive() -> None:
    config = load_app_config(_valid_env(LOG_LEVEL="debug"))
    assert config.log_level == 10


# --- обязательные переменные -----------------------------------------------


@pytest.mark.parametrize(
    "key",
    [
        "TELEGRAM_API_ID",
        "TELEGRAM_API_HASH",
        "TELETHON_SESSION_PATH",
        "N8N_BASE_URL",
        "N8N_ANALYSIS_WEBHOOK_PATH",
        "N8N_REPORT_WEBHOOK_PATH",
        "PARSER_N8N_HMAC_SECRET",
        "DATABASE_PATH",
    ],
)
def test_missing_required_var_raises_config_error(key: str) -> None:
    env = _valid_env()
    del env[key]
    with pytest.raises(ConfigError, match=key):
        load_app_config(env)


@pytest.mark.parametrize(
    "key",
    [
        "TELEGRAM_API_ID",
        "TELEGRAM_API_HASH",
        "N8N_BASE_URL",
        "DATABASE_PATH",
    ],
)
def test_blank_required_var_is_treated_as_missing(key: str) -> None:
    env = _valid_env(**{key: "   "})
    with pytest.raises(ConfigError, match=key):
        load_app_config(env)


def test_non_integer_api_id_raises_config_error() -> None:
    with pytest.raises(ConfigError, match="TELEGRAM_API_ID"):
        load_app_config(_valid_env(TELEGRAM_API_ID="not-a-number"))


# --- числовые поля -----------------------------------------------------------


@pytest.mark.parametrize(
    "key",
    [
        "CATCHUP_INTERVAL_SECONDS",
        "ANALYSIS_INTERVAL_SECONDS",
        "CANDIDATE_INDEX_INTERVAL_SECONDS",
        "REPORT_INTERVAL_SECONDS",
        "HEARTBEAT_INTERVAL_SECONDS",
        "N8N_TIMEOUT_SECONDS",
    ],
)
def test_non_numeric_optional_float_raises_config_error(key: str) -> None:
    with pytest.raises(ConfigError, match=key):
        load_app_config(_valid_env(**{key: "soon"}))


@pytest.mark.parametrize(
    "key",
    [
        "CATCHUP_INTERVAL_SECONDS",
        "ANALYSIS_INTERVAL_SECONDS",
        "CANDIDATE_INDEX_INTERVAL_SECONDS",
        "REPORT_INTERVAL_SECONDS",
        "HEARTBEAT_INTERVAL_SECONDS",
        "N8N_TIMEOUT_SECONDS",
    ],
)
@pytest.mark.parametrize("value", ["0", "-5"])
def test_non_positive_interval_raises_config_error(key: str, value: str) -> None:
    with pytest.raises(ConfigError, match=key):
        load_app_config(_valid_env(**{key: value}))


def test_unknown_log_level_raises_config_error() -> None:
    with pytest.raises(ConfigError, match="LOG_LEVEL"):
        load_app_config(_valid_env(LOG_LEVEL="VERBOSE"))


# --- requirement 5: запрещённые переменные окружения ------------------------


@pytest.mark.parametrize(
    "key", ["TELEGRAM_BOT_TOKEN", "DEEPSEEK_API_KEY", "REPORT_CHAT_ID"]
)
def test_forbidden_secret_in_env_refuses_to_start(key: str) -> None:
    with pytest.raises(ConfigError, match=key):
        load_app_config(_valid_env(**{key: "should-not-be-here"}))


def test_forbidden_secret_value_never_appears_in_error_message() -> None:
    secret_value = "leaked-bot-token-1234567890"
    with pytest.raises(ConfigError) as exc_info:
        load_app_config(_valid_env(TELEGRAM_BOT_TOKEN=secret_value))
    assert secret_value not in str(exc_info.value)


def test_blank_forbidden_var_does_not_block_startup() -> None:
    # Пустая строка — как если бы переменную забыли удалить из .env, но не
    # заполнили: не тот же риск, что реальное значение, не должно блокировать.
    config = load_app_config(_valid_env(TELEGRAM_BOT_TOKEN=""))
    assert config.telegram_api_id == 12345


# --- requirement 5: секреты никогда не попадают в текст ошибки/repr ---------


def test_secrets_never_leak_into_any_config_error_message() -> None:
    """Ломаем КАЖДОЕ обязательное поле по очереди — ни разу secret-значения,
    заданные в остальных полях, не должны просочиться в сообщение об ошибке."""
    required_keys = [
        "TELEGRAM_API_ID",
        "TELEGRAM_API_HASH",
        "TELETHON_SESSION_PATH",
        "N8N_BASE_URL",
        "N8N_ANALYSIS_WEBHOOK_PATH",
        "N8N_REPORT_WEBHOOK_PATH",
        "PARSER_N8N_HMAC_SECRET",
        "DATABASE_PATH",
    ]
    for key in required_keys:
        env = _valid_env()
        del env[key]
        with pytest.raises(ConfigError) as exc_info:
            load_app_config(env)
        message = str(exc_info.value)
        assert SENTINEL_API_HASH not in message
        assert SENTINEL_HMAC_SECRET not in message


def test_app_config_repr_redacts_all_secrets() -> None:
    config = load_app_config(_valid_env())
    text = repr(config)
    assert SENTINEL_API_HASH not in text
    assert SENTINEL_HMAC_SECRET not in text
    assert str(config.telegram_api_id) not in text
    assert config.database_path not in text
    assert config.telethon_session_path not in text
    # Несекретные операционные поля остаются читаемыми для диагностики.
    assert config.n8n_analysis_url in text


def test_app_config_str_uses_redacted_repr() -> None:
    config = load_app_config(_valid_env())
    assert SENTINEL_HMAC_SECRET not in str(config)


def test_app_config_is_frozen() -> None:
    config = load_app_config(_valid_env())
    with pytest.raises(AttributeError):
        config.database_path = "/somewhere/else"  # type: ignore[misc]


def test_app_config_repr_is_stable_across_instances_with_same_values() -> None:
    a = load_app_config(_valid_env())
    b = load_app_config(_valid_env())
    assert repr(a) == repr(b)
    assert a == b


# --- DRY_RUN (Defect B fix, 2026-07-21) ---------------------------------------


def test_dry_run_defaults_to_true_when_unset() -> None:
    """Fail-safe: отсутствие DRY_RUN трактуется как «не отправлять», не
    наоборот — забытая переменная не должна тихо включить реальную отправку."""
    config = load_app_config(_valid_env())
    assert config.dry_run is True


@pytest.mark.parametrize("value", ["true", "TRUE", "True", "1", "yes"])
def test_dry_run_true_values_are_recognized(value: str) -> None:
    config = load_app_config(_valid_env(DRY_RUN=value))
    assert config.dry_run is True


@pytest.mark.parametrize("value", ["false", "FALSE", "False", "0", "no"])
def test_dry_run_false_values_are_recognized(value: str) -> None:
    config = load_app_config(_valid_env(DRY_RUN=value))
    assert config.dry_run is False


def test_dry_run_invalid_value_raises_config_error() -> None:
    with pytest.raises(ConfigError, match="DRY_RUN"):
        load_app_config(_valid_env(DRY_RUN="maybe"))


def test_dry_run_blank_value_falls_back_to_default() -> None:
    config = load_app_config(_valid_env(DRY_RUN="   "))
    assert config.dry_run is True


def test_app_config_repr_shows_dry_run_plainly() -> None:
    """dry_run — не секрет, оператору важно видеть его в диагностике (тот же
    уровень чувствительности, что log_level/heartbeat_path)."""
    config = load_app_config(_valid_env(DRY_RUN="false"))
    assert "dry_run=False" in repr(config)


# --- MAX_ANALYSES_* rate-limit (fix перед Phase 10, 2026-07-22) --------------


def test_max_analyses_defaults_match_env_example() -> None:
    """Дефолты — те же 200/60, что в `.env.example` (дневной лимит снижен с
    500 на 200 — 2026-08-13, осознанное решение владельца после инцидента с
    backlog, см. CHANGELOG.md)."""
    config = load_app_config(_valid_env())
    assert config.max_analyses_per_day == 200
    assert config.max_analyses_per_source_per_hour == 60


def test_max_analyses_can_be_configured() -> None:
    config = load_app_config(
        _valid_env(MAX_ANALYSES_PER_DAY="1000", MAX_ANALYSES_PER_SOURCE_PER_HOUR="120")
    )
    assert config.max_analyses_per_day == 1000
    assert config.max_analyses_per_source_per_hour == 120


@pytest.mark.parametrize("key", ["MAX_ANALYSES_PER_DAY", "MAX_ANALYSES_PER_SOURCE_PER_HOUR"])
def test_non_numeric_max_analyses_raises_config_error(key: str) -> None:
    with pytest.raises(ConfigError, match=key):
        load_app_config(_valid_env(**{key: "unlimited"}))


@pytest.mark.parametrize("key", ["MAX_ANALYSES_PER_DAY", "MAX_ANALYSES_PER_SOURCE_PER_HOUR"])
@pytest.mark.parametrize("value", ["0", "-1"])
def test_non_positive_max_analyses_raises_config_error(key: str, value: str) -> None:
    """Ноль/отрицательное — ошибка конфигурации, не «лимит отключён»: тихая
    опечатка в `.env` не должна снимать защиту бюджета (см. докстринг
    `_require_positive_int`)."""
    with pytest.raises(ConfigError, match=key):
        load_app_config(_valid_env(**{key: value}))


def test_max_analyses_float_value_is_rejected() -> None:
    """Целочисленный лимит — `"60.5"` не парсится `int()`, тот же fail-fast
    дух, что и остальные числовые поля этого модуля."""
    with pytest.raises(ConfigError, match="MAX_ANALYSES_PER_SOURCE_PER_HOUR"):
        load_app_config(_valid_env(MAX_ANALYSES_PER_SOURCE_PER_HOUR="60.5"))


def test_app_config_repr_shows_max_analyses_plainly() -> None:
    """Не секреты — оператору важно видеть текущие лимиты в диагностике."""
    config = load_app_config(_valid_env(MAX_ANALYSES_PER_DAY="750"))
    text = repr(config)
    assert "max_analyses_per_day=750" in text
    assert "max_analyses_per_source_per_hour=60" in text
