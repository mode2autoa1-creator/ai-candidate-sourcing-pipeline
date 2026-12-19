"""HMAC-подпись запросов к n8n (ADR-0011, `SECURITY.md §4`).

Canonical payload и алгоритм — дословно из ADR-0011/`SECURITY.md §4`:

```text
{timestamp}.{nonce}.{raw_request_body}
hex(HMAC_SHA256(shared_secret, canonical_payload))
```

Подпись считается по СЫРЫМ байтам тела: ``body`` обязан быть ровно тем, что
уйдёт в HTTP-запрос, до любой повторной сериализации (ADR-0011: «подпись
считается по сырому телу до парсинга» — пересериализация может дать другие
байты при том же логическом содержимом и сломать подпись на стороне n8n).

``timestamp`` — Unix-время в целых секундах, не ISO-8601. Ни SECURITY.md, ни
ADR-0011 не фиксируют конкретный формат явно; решение сделано здесь, потому
что верифицирующая сторона — Code-node n8n на JavaScript, где `Date.now() /
1000` и целочисленная разность переносятся без риска ошибок разбора часовых
поясов, в отличие от парсинга ISO8601-строки. При смене формата нужно менять
обе стороны одновременно, как и сам секрет (`SECURITY.md §8`).
"""

from __future__ import annotations

import hashlib
import hmac

TIMESTAMP_HEADER = "X-Parser-Timestamp"
NONCE_HEADER = "X-Parser-Nonce"
SIGNATURE_HEADER = "X-Parser-Signature"
SCHEMA_VERSION_HEADER = "X-Parser-Schema-Version"


def sign_request(*, secret: bytes, timestamp: int, nonce: str, body: bytes) -> str:
    """``hex(HMAC_SHA256(secret, "{timestamp}.{nonce}."+body))``.

    ``nonce`` генерируется как hex-строка (`secrets.token_hex`, см.
    `n8n_client.py`) — она и `str(timestamp)` заведомо ASCII, поэтому
    ``.encode("ascii")`` префикса безопасен и не теряет и не искажает байты.
    """
    prefix = f"{timestamp}.{nonce}.".encode("ascii")
    return hmac.new(secret, prefix + body, hashlib.sha256).hexdigest()
