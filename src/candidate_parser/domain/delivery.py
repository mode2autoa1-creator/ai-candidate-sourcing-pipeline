"""Контракт n8n workflow `send_candidate_report` (Phase 7.4, ADR-0003/0008/0011).

n8n остаётся держателем `bot_token`/chat_id в своих credentials и выполняет
реальный вызов Telegram Bot API `sendMessage` (project invariants, девятый инвариант:
«Ключ DeepSeek и токен бота — только в n8n; parser их не знает»; ADR-0003:
«Parser не знает ни ключа, ни токена»; ADR-0011: то же самое дословно). Phase
7.4 явно рассматривала прямой `TelegramBotApiSender` с `bot_token` в
конструкторе parser'а и отклонила его — это было бы нарушением инварианта,
а не его уточнением (см. `docs/phases/phase-7.md`).

Конверт минимален и симметричен `domain/analysis.py::AnalysisRequest`/
`AnalysisResponse`, но для ВТОРОГО webhook: `report_html` — уже полностью
отрендеренный и экранированный Telegram HTML (`matching/formatter.py::
render_report`, Phase 7.1), не сырой `CandidateReport` — n8n не должен
повторно форматировать или экранировать текст, единственная точка
форматирования остаётся в Python (ADR-0003: «вся логика — Python»).
`SendReportResponse.telegram_message_id` — единственное, что нужно
`ReportDeliveryService`/`SentReportRepository.mark_sent`; проверку
`ok`/`result.message_id` самого ответа Telegram Bot API выполняет n8n (вне
этого репозитория) — parser получает уже свёрнутый минимальный контракт.
"""

from candidate_parser import SCHEMA_VERSION
from candidate_parser.domain.base import NonEmptyStr, PositiveInt, _StrictModel


class SendReportRequest(_StrictModel):
    """Полезная нагрузка запроса `send_candidate_report`."""

    schema_version: str = SCHEMA_VERSION
    report_html: NonEmptyStr


class SendReportResponse(_StrictModel):
    """Провалидированный ответ `send_candidate_report`."""

    telegram_message_id: PositiveInt
