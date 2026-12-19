"""Транспортный протокол к n8n (Phase 5, расширен Phase 7.4): интерфейс +
реальная httpx-реализация, общая для ОБОИХ webhook (`candidate_message_analysis`
и `send_candidate_report`).

`N8nTransport` — узкая граница, за которой прячется HTTP-библиотека:
`N8nAnalysisClient`/`N8nReportSender` знают только про этот `Protocol`,
поэтому тесты подставляют fake без единого реального сетевого вызова
(requirement 4/9), а реальный код использует `HttpxN8nTransport` для обоих.

Разделение ответственности между этим модулем и клиентами webhook:

* транспорт отвечает только за то, чтобы попытаться отправить байты и
  вернуть сырой HTTP-ответ (статус + тело) либо поднять
  `N8nConnectionError`, если запрос физически не дошёл (DNS/connect/timeout);
* смысл статус-кода (2xx/4xx/5xx), retry-политику (разную для двух webhook —
  анализ безопасно повторить, отправка отчёта необратима, `N8nReportSender`
  не повторяет вовсе) и разбор тела (`AnalysisResponse`/`SendReportResponse`)
  решает конкретный клиент — транспорт об этом не знает.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

import httpx

from candidate_parser.integrations.errors import N8nConnectionError


@dataclass(frozen=True, slots=True)
class TransportResponse:
    """Сырой HTTP-ответ: статус + тело, без заголовков.

    n8n возвращает в теле JSON-конверт ответа (`AnalysisResponse` для
    `candidate_message_analysis`, `SendReportResponse` для
    `send_candidate_report`) — собственных HMAC-заголовков в ответе на любой
    из webhook протокол не предусматривает (подписывает только Python свои
    исходящие запросы, ADR-0011).
    """

    status_code: int
    body: bytes


class N8nTransport(Protocol):
    """Отправить подписанные байты, получить сырой ответ.

    Реализация ОБЯЗАНА поднимать `N8nConnectionError` на сетевых отказах
    (timeout/DNS/connect), а не пропускать исключения конкретной HTTP-
    библиотеки наружу — ни `N8nAnalysisClient`, ни `N8nReportSender` не
    должны знать про `httpx`.
    """

    async def post(
        self, url: str, *, content: bytes, headers: dict[str, str], timeout_seconds: float
    ) -> TransportResponse: ...


class HttpxN8nTransport:
    """Реализация `N8nTransport` поверх `httpx.AsyncClient` (allowlisted, `AGENTS §4`).

    Новый `AsyncClient` на каждый вызов: объём трафика — единицы запросов в
    минуту (`COST_MODEL §6`: лимит 500 анализов/день, отчётов — не больше, чем
    отправленных отчётов), стоимость установления соединения на этом
    масштабе незначительна, а отсутствие
    долгоживущего клиента снимает вопрос его жизненного цикла/закрытия при
    graceful shutdown (симметрично простоте, которую даёт `services/
    ingestion.py::run_ingestion` для остальных ресурсов).
    """

    async def post(
        self, url: str, *, content: bytes, headers: dict[str, str], timeout_seconds: float
    ) -> TransportResponse:
        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(
                    url, content=content, headers=headers, timeout=timeout_seconds
                )
        except httpx.TransportError as exc:
            # Покрывает и таймауты, и connect-ошибки: `httpx.TimeoutException`
            # и `httpx.ConnectError` — оба потомки `httpx.TransportError`.
            # Сообщение не называет конкретный webhook — этот транспорт общий
            # для анализа и отправки отчёта (см. докстринг модуля).
            raise N8nConnectionError("n8n webhook unreachable or timed out") from exc
        return TransportResponse(status_code=response.status_code, body=response.content)
