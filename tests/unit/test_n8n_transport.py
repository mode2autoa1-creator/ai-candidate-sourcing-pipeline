"""`HttpxN8nTransport` — реальная реализация `N8nTransport` (Phase 5).

Единственное поведение, которое стоит проверять здесь (не через fake, а на
самой реализации): перевод `httpx`-исключений в `N8nConnectionError` и
проброс статуса/тела ответа как есть. Настоящей сети нет — `httpx.AsyncClient.
post` замокан (`unittest.mock`, stdlib), ни один сокет не открывается.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import httpx
import pytest

from candidate_parser.integrations.errors import N8nConnectionError
from candidate_parser.integrations.transport import HttpxN8nTransport


async def test_connect_error_is_translated_to_n8n_connection_error() -> None:
    transport = HttpxN8nTransport()
    with patch.object(
        httpx.AsyncClient, "post", AsyncMock(side_effect=httpx.ConnectError("refused"))
    ):
        with pytest.raises(N8nConnectionError):
            await transport.post(
                "http://n8n.internal/webhook/x", content=b"{}", headers={}, timeout_seconds=1.0
            )


async def test_timeout_is_translated_to_n8n_connection_error() -> None:
    transport = HttpxN8nTransport()
    with patch.object(
        httpx.AsyncClient, "post", AsyncMock(side_effect=httpx.ConnectTimeout("timed out"))
    ):
        with pytest.raises(N8nConnectionError):
            await transport.post(
                "http://n8n.internal/webhook/x", content=b"{}", headers={}, timeout_seconds=1.0
            )


async def test_successful_response_is_passed_through() -> None:
    transport = HttpxN8nTransport()
    fake_response = httpx.Response(status_code=200, content=b'{"ok":true}')
    with patch.object(httpx.AsyncClient, "post", AsyncMock(return_value=fake_response)):
        result = await transport.post(
            "http://n8n.internal/webhook/x", content=b"{}", headers={}, timeout_seconds=1.0
        )
    assert result.status_code == 200
    assert result.body == b'{"ok":true}'
