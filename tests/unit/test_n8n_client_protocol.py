"""Регрессия: граница анализа физически не умеет отправлять в Telegram.

Phase 5 acceptance (`docs/phases/phase-5.md`): «analysis workflow физически не
умеет писать в Telegram». На стороне Python это выражено тем, что
`N8nAnalysisClient`/`N8nTransport` не содержат ни одного метода, похожего на
отправку отчёта — тот же приём, что
`tests/unit/test_telegram_client_protocol.py` для Telegram-адаптера: страж,
который покраснеет раньше код-ревью, если кто-то однажды добавит
`send_report`/`send_message` в эту границу.
"""

from candidate_parser.integrations.n8n_client import N8nAnalysisClient
from candidate_parser.integrations.transport import HttpxN8nTransport, N8nTransport

FORBIDDEN_PREFIXES = (
    "send",
    "reply",
    "forward",
    "post_report",
    "publish",
    "notify",
    "outreach",
    "report",
)


def _public_methods(cls: type) -> set[str]:
    return {name for name in vars(cls) if not name.startswith("_")}


def test_analysis_client_has_no_send_shaped_methods() -> None:
    methods = _public_methods(N8nAnalysisClient)
    assert methods == {"analyze"}
    assert not any(name.startswith(FORBIDDEN_PREFIXES) for name in methods)


def test_transport_protocol_has_no_send_shaped_methods() -> None:
    methods = _public_methods(N8nTransport)
    assert methods == {"post"}
    assert not any(name.startswith(FORBIDDEN_PREFIXES) for name in methods)


def test_httpx_transport_has_no_extra_public_methods() -> None:
    methods = _public_methods(HttpxN8nTransport)
    assert methods == {"post"}
