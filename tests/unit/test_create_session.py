"""CLI создания Telethon session — только offline, через фейковый клиент.

Ни один тест не строит реальный `TelegramClient` и не трогает сеть (требование
автотестов: offline через fake-клиенты). Проверяется: загрузчик конфигурации
(наличие/формат/запрет секретов), три ветки авторизации (уже авторизован / код /
код+2FA), права 0600 на session-файле, единственный `get_me`, отсутствие кода и
пароля 2FA в выводе `emit`.
"""

from __future__ import annotations

import asyncio
import stat
from pathlib import Path

import pytest
from telethon.errors import SessionPasswordNeededError

from candidate_parser.create_session import (
    SessionAuthConfig,
    create_session,
    load_session_auth_config,
)
from candidate_parser.domain.errors import ConfigError

SENTINEL_API_HASH = "sentinel-telegram-api-hash-do-not-leak"
SENTINEL_CODE = "99999-secret-otp-do-not-leak"
SENTINEL_PASSWORD = "sentinel-2fa-password-do-not-leak"
PHONE = "+15551234567"


def _valid_env(**overrides: str) -> dict[str, str]:
    env = {
        "TELEGRAM_API_ID": "12345",
        "TELEGRAM_API_HASH": SENTINEL_API_HASH,
        "TELEGRAM_PHONE": PHONE,
        "TELETHON_SESSION_PATH": "/session/parser.session",
    }
    env.update(overrides)
    return env


# --- загрузчик -----------------------------------------------------------------


def test_valid_env_loads() -> None:
    config = load_session_auth_config(_valid_env())
    assert config.telegram_api_id == 12345
    assert config.telegram_api_hash == SENTINEL_API_HASH
    assert config.telegram_phone == PHONE
    assert config.telethon_session_path == "/session/parser.session"


def test_repr_redacts_secret_and_pii() -> None:
    config = load_session_auth_config(_valid_env())
    rendered = repr(config)
    assert SENTINEL_API_HASH not in rendered
    assert PHONE not in rendered
    assert "***" in rendered


@pytest.mark.parametrize(
    "missing",
    ["TELEGRAM_API_ID", "TELEGRAM_API_HASH", "TELEGRAM_PHONE", "TELETHON_SESSION_PATH"],
)
def test_missing_required_var_raises(missing: str) -> None:
    env = _valid_env()
    del env[missing]
    with pytest.raises(ConfigError) as exc:
        load_session_auth_config(env)
    assert missing in str(exc.value)


def test_non_integer_api_id_raises() -> None:
    with pytest.raises(ConfigError, match="TELEGRAM_API_ID"):
        load_session_auth_config(_valid_env(TELEGRAM_API_ID="not-a-number"))


@pytest.mark.parametrize("bad_phone", ["1234567", "+abc", "+123", "phone", "++15551234567"])
def test_bad_phone_format_raises_without_leaking_value(bad_phone: str) -> None:
    with pytest.raises(ConfigError) as exc:
        load_session_auth_config(_valid_env(TELEGRAM_PHONE=bad_phone))
    assert "TELEGRAM_PHONE" in str(exc.value)
    assert bad_phone not in str(exc.value)


@pytest.mark.parametrize("forbidden", ["TELEGRAM_BOT_TOKEN", "DEEPSEEK_API_KEY", "REPORT_CHAT_ID"])
def test_forbidden_secret_present_is_rejected(forbidden: str) -> None:
    with pytest.raises(ConfigError) as exc:
        load_session_auth_config(_valid_env(**{forbidden: "some-value"}))
    assert forbidden in str(exc.value)


# --- фейковый клиент -----------------------------------------------------------


class _FakeUser:
    def __init__(self, user_id: int, username: str | None) -> None:
        self.id = user_id
        self.username = username


class FakeClient:
    """Фейк подмножества TelegramClient (`_AuthClient`), без сети и без диска."""

    def __init__(
        self,
        session_file: Path,
        *,
        authorized: bool = False,
        needs_password: bool = False,
    ) -> None:
        self._session_file = session_file
        self._authorized = authorized
        self._needs_password = needs_password
        self.calls: list[str] = []
        self.code_seen: str | None = None
        self.password_seen: str | None = None
        # Session-файл «создан конструктором», как у реального SQLiteSession —
        # так проверка прав 0600 работает без реального клиента.
        session_file.parent.mkdir(parents=True, exist_ok=True)
        session_file.write_bytes(b"fake-session")
        session_file.chmod(0o644)  # намеренно «широко», чтобы проверить сужение

    async def connect(self) -> None:
        self.calls.append("connect")

    async def is_user_authorized(self) -> bool:
        return self._authorized

    async def send_code_request(self, phone: str) -> object:
        self.calls.append("send_code_request")
        return object()

    async def sign_in(
        self,
        phone: str | None = None,
        code: str | None = None,
        *,
        password: str | None = None,
    ) -> object:
        if password is not None:
            self.password_seen = password
            self._authorized = True
            self.calls.append("sign_in_password")
            return _FakeUser(1, "op")
        self.code_seen = code
        if self._needs_password:
            raise SessionPasswordNeededError(request=None)
        self._authorized = True
        self.calls.append("sign_in_code")
        return _FakeUser(1, "op")

    async def get_me(self) -> object:
        self.calls.append("get_me")
        return _FakeUser(4242, "operator")

    async def disconnect(self) -> None:
        self.calls.append("disconnect")


def _run(config: SessionAuthConfig, client: FakeClient, **kw: object) -> tuple[list[str], object]:
    lines: list[str] = []
    result = asyncio.run(
        create_session(
            config,
            make_client=lambda _cfg: client,
            prompt_code=kw.get("prompt_code", lambda: SENTINEL_CODE),  # type: ignore[arg-type]
            prompt_password=kw.get("prompt_password", lambda: SENTINEL_PASSWORD),  # type: ignore[arg-type]
            emit=lines.append,
        )
    )
    return lines, result


def _config(tmp_path: Path) -> tuple[SessionAuthConfig, Path]:
    session_file = tmp_path / "parser.session"
    config = SessionAuthConfig(
        telegram_api_id=12345,
        telegram_api_hash=SENTINEL_API_HASH,
        telegram_phone=PHONE,
        telethon_session_path=str(session_file),
    )
    return config, session_file


# --- ветки авторизации ---------------------------------------------------------


def test_already_authorized_skips_code(tmp_path: Path) -> None:
    config, session_file = _config(tmp_path)
    client = FakeClient(session_file, authorized=True)
    lines, _ = _run(config, client)
    assert "send_code_request" not in client.calls
    assert client.code_seen is None
    assert client.calls.count("get_me") == 1
    assert client.calls[-1] == "disconnect"
    assert any("уже авторизована" in line for line in lines)


def test_code_flow_signs_in_and_verifies_once(tmp_path: Path) -> None:
    config, session_file = _config(tmp_path)
    client = FakeClient(session_file, authorized=False)
    lines, result = _run(config, client)
    assert "sign_in_code" in client.calls
    assert "sign_in_password" not in client.calls
    assert client.code_seen == SENTINEL_CODE
    assert client.calls.count("get_me") == 1  # ровно один проверочный вызов
    assert getattr(result, "id", None) == 4242
    assert any("id=4242" in line for line in lines)


def test_two_factor_flow_prompts_password(tmp_path: Path) -> None:
    config, session_file = _config(tmp_path)
    client = FakeClient(session_file, authorized=False, needs_password=True)
    lines, _ = _run(config, client)
    assert client.calls.count("sign_in_password") == 1
    assert client.password_seen == SENTINEL_PASSWORD
    assert any("2FA" in line for line in lines)


# --- права и утечки ------------------------------------------------------------


def test_session_file_hardened_to_0600(tmp_path: Path) -> None:
    config, session_file = _config(tmp_path)
    client = FakeClient(session_file, authorized=False)
    _run(config, client)
    mode = stat.S_IMODE(session_file.stat().st_mode)
    assert mode == 0o600, oct(mode)


def test_code_and_password_never_emitted(tmp_path: Path) -> None:
    config, session_file = _config(tmp_path)
    client = FakeClient(session_file, authorized=False, needs_password=True)
    lines, _ = _run(config, client)
    blob = "\n".join(lines)
    assert SENTINEL_CODE not in blob
    assert SENTINEL_PASSWORD not in blob
    assert SENTINEL_API_HASH not in blob


def test_session_path_without_suffix_hardened(tmp_path: Path) -> None:
    # TELETHON_SESSION_PATH без ".session": Telethon добавляет суффикс — проверяем,
    # что chmod находит фактический файл.
    base = tmp_path / "parser"
    session_file = tmp_path / "parser.session"
    config = SessionAuthConfig(
        telegram_api_id=12345,
        telegram_api_hash=SENTINEL_API_HASH,
        telegram_phone=PHONE,
        telethon_session_path=str(base),
    )
    client = FakeClient(session_file, authorized=True)
    _run(config, client)
    assert stat.S_IMODE(session_file.stat().st_mode) == 0o600
