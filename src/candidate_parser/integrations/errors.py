"""Типизированные ошибки границы n8n (Phase 5 — анализ; Phase 7.4 — отправка отчёта,
ADR-0003/0008/0010/0011).

Ни одна из ошибок не несёт в атрибутах или ``args`` текст сообщения, HMAC
secret, сырое тело запроса/ответа или иную PII (``SECURITY.md §5``,
requirement 7): ``str(exc)`` безопасен для лога на уровне ``WARNING``.

Четыре причины отказа `N8nAnalysisClient.analyze` различаются по тому, что с
ними допустимо делать (`ARCHITECTURE.md §5.1`):

* :class:`N8nConnectionError` — n8n недоступен на транспортном уровне. Внутри
  одного вызова ``analyze`` не повторяется — «n8n недоступен → статус
  pending_analysis, повтор позже» реализован СНАРУЖИ, через
  `services/ingestion.py` (сообщение остаётся в очереди и подбирается
  периодическим обслуживанием), а не циклом внутри одной попытки анализа.
* :class:`N8nUpstreamError` — n8n ответил, но кодом 5xx (апстрим временно
  недоступен, например DeepSeek). Повторяется ограниченное число раз внутри
  ``analyze`` — «DeepSeek недоступен → ограниченный retry» — и поднимается,
  только когда повторы исчерпаны.
* :class:`N8nClientError` — n8n отклонил запрос кодом 4xx (наша подпись,
  версия схемы или payload). Не временная ошибка — повтор с тем же телом не
  исправит её, поэтому не повторяется вовсе.
* :class:`N8nResponseError` — ответ пришёл (HTTP 2xx), но не парсится как
  JSON или не проходит `AnalysisResponse` даже после одного повтора
  (`PROJECT_LOGIC §19.4`, COST_MODEL §5: «разрешён ровно один повтор»).
"""

from __future__ import annotations


class N8nError(Exception):
    """Базовая ошибка интеграции с n8n."""


class N8nConnectionError(N8nError):
    """n8n недоступен на транспортном уровне (DNS/connect/timeout)."""


class N8nUpstreamError(N8nError):
    """n8n ответил кодом, означающим временную недоступность апстрима (5xx)."""

    def __init__(self, status_code: int) -> None:
        super().__init__(f"n8n analysis webhook reported upstream error: HTTP {status_code}")
        self.status_code = status_code


class N8nClientError(N8nError):
    """n8n отклонил запрос кодом 4xx — подпись/схема/payload, не временная ошибка.

    Тело ответа НЕ включается (requirement 7): при 4xx оно может содержать
    диагностику от n8n, которая не гарантированно свободна от эха запроса.
    """

    def __init__(self, status_code: int) -> None:
        super().__init__(f"n8n analysis webhook rejected request: HTTP {status_code}")
        self.status_code = status_code


class N8nResponseError(N8nError):
    """Ответ n8n не прошёл разбор JSON/валидацию `AnalysisResponse`, либо
    ссылается на ``vacancy_id`` вне отправленного набора — после повтора.

    ``reason`` — уже санитизированная строка (`domain.errors.
    sanitized_validation_message` для ошибок Pydantic, фиксированная
    константа для невалидного JSON/неизвестного ``vacancy_id``) — путь поля
    и суть, без входных значений.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(f"n8n analysis response invalid after retry: {reason}")
        self.reason = reason


# --- Отправка отчёта (Phase 7.4, `integrations/n8n_report_client.py`) --------
#
# Отдельная от анализа тройка ошибок, а не переиспользование
# `N8nUpstreamError`/`N8nClientError`/`N8nResponseError` выше: те несут в
# сообщении слово «analysis» и подразумевают retry-семантику своего клиента
# (`N8nAnalysisClient` повторяет 5xx с backoff и один раз — невалидный
# ответ). `N8nReportSender` НЕ повторяет НИЧЕГО (requirement 5 задачи Phase
# 7.4: отправка необратима, retry после закоммиченного `claim` рискует
# дублирующим отчётом) — общий `N8nError` как база сохраняет возможность
# ловить «любая ошибка n8n-границы» одним `except`, но конкретный класс и
# текст здесь не путают читателя с политикой анализа.


class N8nReportUpstreamError(N8nError):
    """`send_candidate_report` ответил кодом, означающим временную недоступность
    апстрима (5xx). В отличие от `N8nUpstreamError` — НЕ повторяется автоматически
    нигде в этом клиенте (requirement 5): вызывающий код (`ReportDeliveryService`)
    оставляет `sent_reports` строку `pending` для ручного разбора (Phase 7.3)."""

    def __init__(self, status_code: int) -> None:
        super().__init__(
            f"n8n send_candidate_report webhook reported upstream error: HTTP {status_code}"
        )
        self.status_code = status_code


class N8nReportClientError(N8nError):
    """`send_candidate_report` отклонил запрос кодом 4xx (подпись/схема/payload).

    Тело ответа НЕ включается (requirement 6): при 4xx оно может содержать
    диагностику от n8n, не гарантированно свободную от эха запроса.
    """

    def __init__(self, status_code: int) -> None:
        super().__init__(f"n8n send_candidate_report webhook rejected request: HTTP {status_code}")
        self.status_code = status_code


class N8nReportResponseError(N8nError):
    """Ответ `send_candidate_report` не парсится как JSON или не проходит
    `SendReportResponse` — и НЕ получает право на повтор (в отличие от
    `N8nResponseError` для анализа): отправка уже могла реально произойти на
    стороне n8n/Telegram даже при непрочитываемом ответе, повторный вызов
    рискует вторым сообщением у рекрутёра (requirement 5).

    ``reason`` — санитизированная строка, без сырого тела ответа (requirement 6).
    """

    def __init__(self, reason: str) -> None:
        super().__init__(f"n8n send_candidate_report response invalid: {reason}")
        self.reason = reason
