"""Allowlist источников: chat_id → `SourceConfig` для включённых источников.

Проверяется ДО чтения содержимого сообщения (Phase 3 acceptance: «сообщение не
из allowlist игнорируется до чтения содержимого»; «выключенный источник
игнорируется»). Строится из уже провалидированной конфигурации (Phase 1,
`config.load_sources`) — сам адаптер не решает, что доверенно, а только
сверяется со списком.
"""

from __future__ import annotations

from collections.abc import Iterable

from candidate_parser.domain.models import SourceConfig


class SourceAllowlist:
    """Разрешённые источники, проиндексированные по `telegram_chat_id`.

    Источники с `enabled=False` не попадают в индекс: для адаптера выключенный
    источник неотличим от источника вне allowlist вообще.
    """

    def __init__(self, sources: Iterable[SourceConfig]) -> None:
        self._by_chat_id: dict[int, SourceConfig] = {
            source.telegram_chat_id: source for source in sources if source.enabled
        }

    def resolve(self, chat_id: int) -> SourceConfig | None:
        """Возвращает источник для `chat_id` или `None`, если чат не разрешён."""
        return self._by_chat_id.get(chat_id)

    def __len__(self) -> int:
        return len(self._by_chat_id)
