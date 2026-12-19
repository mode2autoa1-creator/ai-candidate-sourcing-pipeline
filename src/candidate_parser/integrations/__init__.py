"""Граница с n8n: HTTP, подпись, retry (Phase 5 — анализ; Phase 7.4 — отправка
отчёта, `PROJECT_RULES §3`).

`n8n_client.py` — `N8nAnalysisClient` для workflow `candidate_message_analysis`
за интерфейсом `transport.N8nTransport` (реальный `HttpxN8nTransport`, тесты —
fake). `n8n_report_client.py` — `N8nReportSender` для workflow
`send_candidate_report`, тот же `N8nTransport`, но БЕЗ автоматического retry
(отправка необратима, Phase 7.4) — реализует `services.report_delivery.
TelegramReportSender` Protocol. `signing.py` — HMAC-контракт ADR-0011
(canonical payload, заголовки), общий для обоих клиентов. `errors.py` —
типизированные, санитизированные ошибки границы, отдельные наборы для
анализа и отправки (разная retry-семантика).

Ни scoring, ни статусов `processed_messages`, ни решения об отчёте здесь нет —
это `services/` и `matching/` (Phase 6-7).
"""

from candidate_parser.integrations.errors import (
    N8nClientError,
    N8nConnectionError,
    N8nError,
    N8nReportClientError,
    N8nReportResponseError,
    N8nReportUpstreamError,
    N8nResponseError,
    N8nUpstreamError,
)
from candidate_parser.integrations.n8n_client import N8nAnalysisClient
from candidate_parser.integrations.n8n_report_client import N8nReportSender
from candidate_parser.integrations.transport import (
    HttpxN8nTransport,
    N8nTransport,
    TransportResponse,
)

__all__ = [
    "HttpxN8nTransport",
    "N8nAnalysisClient",
    "N8nClientError",
    "N8nConnectionError",
    "N8nError",
    "N8nReportClientError",
    "N8nReportResponseError",
    "N8nReportSender",
    "N8nReportUpstreamError",
    "N8nResponseError",
    "N8nTransport",
    "N8nUpstreamError",
    "TransportResponse",
]
