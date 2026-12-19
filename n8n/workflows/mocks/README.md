# Mock payloads (безопасные, синтетические)

Тестовые полезные нагрузки для ручной сверки n8n workflow с контрактами Python
(`domain/analysis.py`, `domain/delivery.py`). **Всё синтетическое**: нет
секретов, нет реальных `chat_id`, нет реального PII, нет ключей и токенов.

| Файл | Контракт | Направление |
|---|---|---|
| `analysis_request.mock.json` | `AnalysisRequest` | Python → Workflow 1 (тело запроса) |
| `analysis_response.mock.json` | `AnalysisResponse` | DeepSeek → Workflow 1 → Python |
| `send_report_request.mock.json` | `SendReportRequest` | Python → Workflow 2 (тело запроса) |
| `send_report_response.mock.json` | `SendReportResponse` | Workflow 2 → Python |
| `hmac_test_vector.json` | подпись ADR-0011 | сверка Code-node ↔ `integrations/signing.py` |

## Тест-вектор HMAC

`hmac_test_vector.json` самодостаточен: секрет (ЗАВЕДОМО фейковый), `timestamp`,
`nonce`, точные байты тела, canonical-префикс и ожидаемая подпись. Node.js
Code-node в n8n обязан на этом входе дать ту же `expected_signature_hex`, что и
Python `sign_request` — иначе стороны считают подпись по-разному и живой запрос
будет отклонён.

Пересчёт:

```text
signature = hex( HMAC_SHA256( secret_utf8, canonical_prefix + body_bytes_utf8 ) )
```

⚠️ Подпись считается по **точным байтам** тела. `body_bytes_utf8` в векторе —
компактная сериализация (то, что отдаёт `model_dump_json`), с многобайтовым
`—` (em-dash) специально: это проверяет, что n8n подписывает UTF-8 **байты**, а
не символы. Отдельные `*.mock.json` отформатированы для чтения и **не**
байт-идентичны подписанному телу — не подписывать их «как есть».

`body_base64` — то же тело, закодированное в Base64: подтверждённый на
n8n 2.13.4 (2026-07-20) формат, в котором Webhook-node с опцией *Raw Body*
отдаёт байты Code-node'у (`$binary.data.data`, строка). Гейт (`n8n/workflows/
*.json`, нода «Verify HMAC + parse body») сначала Base64-декодирует это
значение и только потом считает подпись — `body_base64` в векторе позволяет
проверить именно эту цепочку целиком (decode → HMAC), не только «подпись по
уже готовым байтам». `n8n/workflows/gate_reference.py` подписывает
`body_bytes_utf8` напрямую (Python-эталон работает с уже декодированными
байтами — Base64-декодирование само по себе не часть алгоритма подписи, а
особенность транспорта Raw Body в n8n).

Секрет из вектора — фейковый и годится только для сверки алгоритма. Настоящий
`PARSER_N8N_HMAC_SECRET` в этих файлах отсутствует и не должен появляться.
