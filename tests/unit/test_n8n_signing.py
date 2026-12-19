"""HMAC-подпись запросов к n8n (ADR-0011, `SECURITY.md §4`).

Проверяет сам контракт подписи независимо от `N8nAnalysisClient`: canonical
payload, чувствительность к каждому из трёх входов, детерминизм.
"""

from __future__ import annotations

import hashlib
import hmac as hmac_stdlib

from candidate_parser.integrations.signing import (
    NONCE_HEADER,
    SCHEMA_VERSION_HEADER,
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    sign_request,
)

SECRET = b"top-secret-hmac-key"


def _reference_signature(secret: bytes, timestamp: int, nonce: str, body: bytes) -> str:
    """Независимая от кода реализация canonical payload — та же формула,
    что ADR-0011/SECURITY.md §4, посчитанная иначе (f-string на весь payload,
    а не конкатенация bytes), чтобы тест не был тавтологией `sign_request ==
    sign_request`."""
    canonical = f"{timestamp}.{nonce}.".encode() + body
    return hmac_stdlib.new(secret, canonical, hashlib.sha256).hexdigest()


def test_signature_matches_canonical_payload_formula() -> None:
    body = b'{"request_id":"abc"}'
    signature = sign_request(secret=SECRET, timestamp=1753000000, nonce="deadbeef", body=body)
    assert signature == _reference_signature(SECRET, 1753000000, "deadbeef", body)


def test_signature_is_hex_sha256_length() -> None:
    signature = sign_request(secret=SECRET, timestamp=1, nonce="n", body=b"{}")
    assert len(signature) == 64
    assert all(c in "0123456789abcdef" for c in signature)


def test_signature_changes_with_body() -> None:
    a = sign_request(secret=SECRET, timestamp=1, nonce="n", body=b'{"a":1}')
    b = sign_request(secret=SECRET, timestamp=1, nonce="n", body=b'{"a":2}')
    assert a != b


def test_signature_changes_with_timestamp() -> None:
    a = sign_request(secret=SECRET, timestamp=1, nonce="n", body=b"{}")
    b = sign_request(secret=SECRET, timestamp=2, nonce="n", body=b"{}")
    assert a != b


def test_signature_changes_with_nonce() -> None:
    a = sign_request(secret=SECRET, timestamp=1, nonce="n1", body=b"{}")
    b = sign_request(secret=SECRET, timestamp=1, nonce="n2", body=b"{}")
    assert a != b


def test_signature_changes_with_secret() -> None:
    a = sign_request(secret=b"secret-a", timestamp=1, nonce="n", body=b"{}")
    b = sign_request(secret=b"secret-b", timestamp=1, nonce="n", body=b"{}")
    assert a != b


def test_signature_is_deterministic() -> None:
    a = sign_request(secret=SECRET, timestamp=1, nonce="n", body=b'{"x":1}')
    b = sign_request(secret=SECRET, timestamp=1, nonce="n", body=b'{"x":1}')
    assert a == b


def test_no_period_ambiguity_between_timestamp_and_nonce() -> None:
    """`1.23` (timestamp=1, nonce="23") не должно совпасть с `12.3`
    (timestamp=12, nonce="3") — оба разделены буквальной точкой перед body,
    но проверяем, что разные (timestamp, nonce) с тем же конкатенированным
    видом всё равно дают разные подписи (защита от path-конфьюжна)."""
    a = sign_request(secret=SECRET, timestamp=1, nonce="23", body=b"{}")
    b = sign_request(secret=SECRET, timestamp=12, nonce="3", body=b"{}")
    assert a != b


def test_header_names_match_security_md() -> None:
    """Регресс-страж: имена заголовков — контракт с n8n (SECURITY.md §4),
    опечатка здесь молча ломает верификацию на стороне n8n."""
    assert TIMESTAMP_HEADER == "X-Parser-Timestamp"
    assert NONCE_HEADER == "X-Parser-Nonce"
    assert SIGNATURE_HEADER == "X-Parser-Signature"
    assert SCHEMA_VERSION_HEADER == "X-Parser-Schema-Version"
