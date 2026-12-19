"""Регрессия на требование 3: в Telegram-адаптере нет методов отправки.

ADR-0002 выражает запрет на outreach типом, а не дисциплиной. Этот тест —
страж: если кто-то однажды добавит `send`/`reply`/`forward` в интерфейс или в
реализацию, он покраснеет раньше код-ревью.
"""

from candidate_parser.telegram.client import TelegramSourceClient
from candidate_parser.telegram.telethon_client import TelethonSourceClient

EXPECTED_METHODS = {"start", "stop", "listen", "fetch_since", "latest_message_id"}
FORBIDDEN_PREFIXES = ("send", "reply", "forward", "post", "publish", "notify", "outreach")


def _public_methods(cls: type) -> set[str]:
    return {name for name in vars(cls) if not name.startswith("_")}


def test_protocol_has_no_outbound_methods() -> None:
    methods = _public_methods(TelegramSourceClient)
    assert methods == EXPECTED_METHODS
    assert not any(name.startswith(FORBIDDEN_PREFIXES) for name in methods)


def test_telethon_implementation_has_no_extra_public_methods() -> None:
    methods = _public_methods(TelethonSourceClient)
    assert methods == EXPECTED_METHODS
    assert not any(name.startswith(FORBIDDEN_PREFIXES) for name in methods)


def test_telethon_client_structurally_satisfies_protocol() -> None:
    # TelegramSourceClient помечен @runtime_checkable: isinstance проверяет
    # только наличие имён методов (не сигнатуры), но этого достаточно, чтобы
    # поймать явную поломку контракта (пропущенный метод, опечатку в имени).
    fake = object.__new__(TelethonSourceClient)
    assert isinstance(fake, TelegramSourceClient)
