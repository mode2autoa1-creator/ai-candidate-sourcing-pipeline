"""Однократный интерактивный CLI создания Telethon session (авторизация аккаунта).

Запуск (вне обычного рантайма, при ОСТАНОВЛЕННОМ parser):

    python -m candidate_parser.create_session

Зачем отдельный модуль, а не часть адаптера/bootstrap:

* `telegram/telethon_client.py` намеренно НЕ выполняет интерактивный login
  (код из Telegram, ввод с stdin) — это заблокировало бы event loop и подменило
  бы ручной контролируемый шаг молчаливым ожиданием на сервере
  (`TelegramNotAuthorizedError`, блокер Phase 3). Авторизация — отдельный
  разовый шаг, и живёт он здесь;
* `bootstrap.py`/`main.py` поднимают ingestion/analysis/report-конвейеры. Этот
  CLI не импортирует ничего из них и НЕ запускает listener, catch-up, получение
  истории, обход групп или полный bootstrap — только `connect` → авторизация →
  один `get_me` для проверки → `disconnect`.

Секреты: код подтверждения и пароль 2FA нигде не логируются и не передаются в
`emit` — 2FA читается через `getpass` (ввод не отображается). После успешной
авторизации session-файл получает права `0600` (`SECURITY.md §1`: session
Telethon = полный доступ к аккаунту). `TELEGRAM_PHONE` читается ЗДЕСЬ, а не в
`AppConfig`: рантайм телефоном не пользуется (интерактивного login у него нет),
поэтому auth-only значение не расширяет рантайм-контракт.
"""

from __future__ import annotations

import asyncio
import getpass
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, cast

from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError

from candidate_parser.domain.errors import ConfigError

# Те же секреты, которых в окружении parser'а быть не должно НИКОГДА
# (bootstrap._FORBIDDEN_ENV_VARS, project invariants инвариант 7). CLI читает тот же
# `.env`, поэтому guard дублируется здесь осознанно: авторизация — отдельный
# вход, и он обязан независимо отказать, если .env перепутан с n8n-credentials.
_FORBIDDEN_ENV_VARS: tuple[str, ...] = (
    "TELEGRAM_BOT_TOKEN",
    "DEEPSEEK_API_KEY",
    "REPORT_CHAT_ID",
)

_PHONE_RE = re.compile(r"\+\d{7,15}")

# Побочные файлы SQLite-сессии Telethon — транзиентны, но пока существуют,
# содержат те же чувствительные данные, поэтому им тоже выставляются 0600.
_SESSION_SIDECAR_SUFFIXES: tuple[str, ...] = ("-journal", "-wal", "-shm")


@dataclass(frozen=True, slots=True)
class SessionAuthConfig:
    """Минимальный набор значений для интерактивной авторизации.

    `__repr__` редактирует секрет и PII (api_hash, телефон), чтобы случайный
    `repr()` в трейсбеке не раскрыл их.
    """

    telegram_api_id: int
    telegram_api_hash: str
    telegram_phone: str
    telethon_session_path: str

    def __repr__(self) -> str:
        return (
            "SessionAuthConfig(telegram_api_id=***, telegram_api_hash=***, "
            "telegram_phone=***, "
            f"telethon_session_path={self.telethon_session_path!r})"
        )


def _require(env: Mapping[str, str], key: str) -> str:
    value = env.get(key, "").strip()
    if not value:
        raise ConfigError(f"{key}: обязательная переменная окружения не задана")
    return value


def load_session_auth_config(env: Mapping[str, str]) -> SessionAuthConfig:
    """Fail-fast разбор окружения только для авторизации. Значения не логируются.

    Отдельный от `bootstrap.load_app_config` загрузчик: рантайм-`AppConfig`
    остаётся без auth-only телефона, а CLI не тянет composition root
    (`aiosqlite`/httpx и весь конвейер) ради четырёх значений.
    """
    present_forbidden = sorted(key for key in _FORBIDDEN_ENV_VARS if env.get(key, "").strip())
    if present_forbidden:
        raise ConfigError(
            "в окружении обнаружены переменные, которых в parser'е быть не "
            f"должно ({', '.join(present_forbidden)}): эти секреты живут только "
            "в n8n credentials (project invariants, ADR-0003/ADR-0011)"
        )

    api_id_raw = _require(env, "TELEGRAM_API_ID")
    try:
        api_id = int(api_id_raw)
    except ValueError:
        raise ConfigError("TELEGRAM_API_ID: ожидалось целое число") from None

    phone = _require(env, "TELEGRAM_PHONE")
    if not _PHONE_RE.fullmatch(phone):
        # Сообщение НЕ содержит само значение (санитайзинг, как везде в проекте).
        raise ConfigError(
            "TELEGRAM_PHONE: ожидался международный формат +<код><номер> "
            "(знак + и 7–15 цифр)"
        )

    return SessionAuthConfig(
        telegram_api_id=api_id,
        telegram_api_hash=_require(env, "TELEGRAM_API_HASH"),
        telegram_phone=phone,
        telethon_session_path=_require(env, "TELETHON_SESSION_PATH"),
    )


class _AuthClient(Protocol):
    """Подмножество TelegramClient, которое нужно авторизации.

    Позволяет тестам подставить фейк без реального клиента и сети (offline,
    требование автотестов). Реальный `TelegramClient` (типизирован как `Any`
    из-за отсутствия inline-типов у Telethon) этому протоколу удовлетворяет.
    """

    async def connect(self) -> None: ...
    async def is_user_authorized(self) -> bool: ...
    async def send_code_request(self, phone: str) -> object: ...
    async def sign_in(
        self,
        phone: str | None = None,
        code: str | None = None,
        *,
        password: str | None = None,
    ) -> object: ...
    async def get_me(self) -> object: ...
    async def disconnect(self) -> None: ...


ClientFactory = Callable[[SessionAuthConfig], _AuthClient]
Prompt = Callable[[], str]
Emit = Callable[[str], None]


def _make_real_client(config: SessionAuthConfig) -> _AuthClient:
    """Строит реальный TelegramClient. Сам конструктор создаёт session-файл на
    диске (SQLiteSession.__init__), но сетевых запросов ещё не делает."""
    client = TelegramClient(
        config.telethon_session_path,
        config.telegram_api_id,
        config.telegram_api_hash,
    )
    return cast(_AuthClient, client)


def _prompt_code() -> str:
    # Одноразовый код из Telegram — транзиентный, но всё равно не логируется.
    return input("Код подтверждения из Telegram: ").strip()


def _prompt_password() -> str:
    # Пароль 2FA — постоянный секрет: getpass не отображает ввод и не логирует.
    return getpass.getpass("Пароль 2FA (ввод скрыт): ")


def _session_file_path(session_path: str) -> Path:
    """Фактический путь .session-файла (Telethon добавляет суффикс, если его нет)."""
    path = Path(session_path)
    if path.suffix == ".session":
        return path
    return path.with_name(path.name + ".session")


def _harden_session_permissions(session_path: str, *, emit: Emit) -> None:
    """Выставляет 0600 на session-файл (и его транзиентные sidecar'ы, если есть)."""
    main = _session_file_path(session_path)
    if not main.exists():
        emit(f"ВНИМАНИЕ: ожидаемый session-файл не найден: {main}")
        return
    targets = [main, *(main.with_name(main.name + suffix) for suffix in _SESSION_SIDECAR_SUFFIXES)]
    for target in targets:
        if target.exists():
            os.chmod(target, 0o600)
    emit(f"Права session-файла установлены в 0600: {main}")


def _emit_identity(me: object, *, emit: Emit) -> None:
    """Печатает минимальный результат проверки get_me (свой же аккаунт оператора)."""
    user_id = getattr(me, "id", None)
    username = getattr(me, "username", None)
    handle = f"@{username}" if username else "(без username)"
    emit(f"Авторизация успешна. Текущий пользователь: id={user_id} {handle}")


async def create_session(
    config: SessionAuthConfig,
    *,
    make_client: ClientFactory,
    prompt_code: Prompt,
    prompt_password: Prompt,
    emit: Emit,
) -> object:
    """Интерактивная авторизация + один проверочный get_me. Больше ничего.

    Идемпотентно: если session уже авторизована, код не запрашивается. Ни
    ingestion, ни catch-up, ни история сюда не входят (требование задачи).
    """
    emit("Подключение к Telegram — это единственный реальный сетевой шаг.")
    client = make_client(config)
    try:
        await client.connect()
        if await client.is_user_authorized():
            emit("Session уже авторизована — код подтверждения не запрашивается.")
        else:
            await client.send_code_request(config.telegram_phone)
            code = prompt_code()
            try:
                await client.sign_in(phone=config.telegram_phone, code=code)
            except SessionPasswordNeededError:
                emit("Включена двухфакторная защита (2FA) — требуется пароль.")
                password = prompt_password()
                await client.sign_in(password=password)
        me = await client.get_me()
    finally:
        await client.disconnect()

    _harden_session_permissions(config.telethon_session_path, emit=emit)
    _emit_identity(me, emit=emit)
    return me


def main(env: Mapping[str, str] | None = None) -> int:
    # Приватная маска: session-файл создаётся SQLiteSession при конструировании
    # клиента — сразу с правами 0600, а не «широко, потом сузим».
    os.umask(0o077)
    environ: Mapping[str, str] = os.environ if env is None else env
    try:
        config = load_session_auth_config(environ)
    except ConfigError as exc:
        print(f"конфигурация: {exc}")
        return 2

    asyncio.run(
        create_session(
            config,
            make_client=_make_real_client,
            prompt_code=_prompt_code,
            prompt_password=_prompt_password,
            emit=print,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
