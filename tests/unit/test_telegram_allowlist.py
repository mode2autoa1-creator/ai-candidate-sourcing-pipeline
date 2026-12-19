"""Тесты allowlist источников (Phase 3, acceptance: выключенный источник игнорируется)."""

from candidate_parser.domain.enums import LanguageCode
from candidate_parser.domain.models import SourceConfig
from candidate_parser.telegram.allowlist import SourceAllowlist

ALLOWED = SourceConfig(
    id="portugal_jobs",
    name="Portugal Jobs",
    telegram_chat_id=-1001234567890,
    enabled=True,
    languages=[LanguageCode.EN],
)

DISABLED = SourceConfig(
    id="paused_source",
    name="Paused",
    telegram_chat_id=-1009999999999,
    enabled=False,
    languages=[LanguageCode.RU],
)


def test_resolves_enabled_source_by_chat_id() -> None:
    allowlist = SourceAllowlist([ALLOWED])
    assert allowlist.resolve(-1001234567890) is ALLOWED


def test_unknown_chat_id_resolves_to_none() -> None:
    allowlist = SourceAllowlist([ALLOWED])
    assert allowlist.resolve(-1) is None


def test_disabled_source_is_not_resolved() -> None:
    allowlist = SourceAllowlist([ALLOWED, DISABLED])
    assert allowlist.resolve(-1009999999999) is None
    assert len(allowlist) == 1


def test_empty_allowlist_resolves_nothing() -> None:
    allowlist = SourceAllowlist([])
    assert allowlist.resolve(-1001234567890) is None
    assert len(allowlist) == 0
