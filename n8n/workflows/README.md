# n8n workflows

Два тонких workflow (ADR-0003):

- `candidate_message_analysis.json` — webhook → HMAC → DeepSeek → validate → respond
- `send_candidate_report.json` — webhook → HMAC → Telegram sendMessage → respond

Здесь **нет** scoring и решений об отчёте: они в Python (ADR-0005).

> **Статус: экспорты `*.json` созданы и работают в эксплуатации.** Целевая версия
> n8n — **2.13.4**. Nonce-хранилище — Redis-sidecar рядом с n8n, вне parser runtime
> (ADR-0012, `../redis-nonce-store.compose.yml`), примитив — атомарный `INCR`.
> Полная спецификация обоих workflow (включая nonce-гейт) — в [DESIGN.md](DESIGN.md)
> (исторический журнал сборки). Безопасные mock payloads и тест-вектор HMAC — в
> [mocks/](mocks/).

## Перед коммитом экспорта

n8n экспортирует credential-идентификаторы и может выгрузить chat_id.

- [ ] удалить значения credentials, оставить только ссылки по имени;
- [ ] проверить, что нет `REPORT_CHAT_ID` и реальных chat_id;
- [ ] проверить, что нет API-ключей;
- [ ] модель указана как `deepseek-v4-flash`, `thinking: disabled` (ADR-0010).

Локальные грязные экспорты класть как `*.local.json` — они в .gitignore.
