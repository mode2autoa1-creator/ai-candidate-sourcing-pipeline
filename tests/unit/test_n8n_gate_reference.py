"""Boundary/replay/TTL tests for the n8n HMAC/nonce gate (ADR-0011, ADR-0012).

Tests the pure algorithm in `n8n/workflows/gate_reference.py` — the actual
runtime is n8n Code-node JavaScript (`n8n/workflows/*.json`); this file is
the executable proof the JS is required to match (see that module's
docstring). Not testing n8n itself — n8n is not invoked anywhere here.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

from candidate_parser.integrations.signing import sign_request

_REPO_ROOT = Path(__file__).resolve().parents[2]
_GATE_REF_PATH = _REPO_ROOT / "n8n" / "workflows" / "gate_reference.py"
_MOCKS_DIR = _REPO_ROOT / "n8n" / "workflows" / "mocks"


def _load_gate_reference() -> ModuleType:
    spec = importlib.util.spec_from_file_location("n8n_gate_reference", _GATE_REF_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Register before exec: Python 3.14's dataclass machinery resolves
    # forward references via sys.modules[cls.__module__], which fails on an
    # unregistered dynamically-loaded module.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


gate = _load_gate_reference()

NOW = 1_700_000_000  # arbitrary fixed epoch second, only relative offsets matter


# ---------------------------------------------------------------------------
# Timestamp window (ADR-0011: symmetric ±300s)
# ---------------------------------------------------------------------------


def test_timestamp_exactly_at_boundary_is_accepted() -> None:
    assert gate.verify_timestamp_window(ts=NOW - 300, now=NOW) is True
    assert gate.verify_timestamp_window(ts=NOW + 300, now=NOW) is True


def test_timestamp_one_second_past_boundary_is_rejected() -> None:
    assert gate.verify_timestamp_window(ts=NOW - 301, now=NOW) is False
    assert gate.verify_timestamp_window(ts=NOW + 301, now=NOW) is False


def test_timestamp_at_now_is_accepted() -> None:
    assert gate.verify_timestamp_window(ts=NOW, now=NOW) is True


# ---------------------------------------------------------------------------
# TTL formula (requirement 3: не константа 300, доказанный запас)
# ---------------------------------------------------------------------------


def test_ttl_at_oldest_allowed_timestamp_hits_floor() -> None:
    ttl = gate.compute_nonce_ttl(ts=NOW - 300, now=NOW)
    assert ttl == gate.MIN_NONCE_TTL_SECONDS == gate.PROCESSING_MARGIN_SECONDS


def test_ttl_at_newest_allowed_timestamp_hits_ceiling() -> None:
    ttl = gate.compute_nonce_ttl(ts=NOW + 300, now=NOW)
    expected_ceiling = 2 * gate.NONCE_REPLAY_WINDOW_SECONDS + gate.PROCESSING_MARGIN_SECONDS
    assert ttl == gate.MAX_NONCE_TTL_SECONDS == expected_ceiling


def test_ttl_at_current_timestamp_is_window_plus_margin() -> None:
    ttl = gate.compute_nonce_ttl(ts=NOW, now=NOW)
    assert ttl == gate.NONCE_REPLAY_WINDOW_SECONDS + gate.PROCESSING_MARGIN_SECONDS


def test_flat_300_second_ttl_is_provably_insufficient_for_future_edge_timestamp() -> None:
    """The previous checkpoint used a flat TTL=310 for every nonce. This
    proves that was insufficient for a timestamp at the future edge of the
    window (ts=now+300): the replay window for such a request extends to
    ts+300 = now+600, needing ~610s of TTL — a flat 310s would let the key
    expire ~300s too early, silently reopening a replay window. This is the
    exact defect requirement 3 asked to be found and fixed, not hypothetical.
    """
    ts_future_edge = NOW + 300
    flat_ttl_used_previously = 310
    correct_ttl = gate.compute_nonce_ttl(ts=ts_future_edge, now=NOW)
    assert correct_ttl > flat_ttl_used_previously
    assert correct_ttl == 610


@pytest.mark.parametrize("ts_offset", [-300, -150, 0, 150, 300])
def test_ttl_never_allows_expiry_before_latest_possible_replay(ts_offset: int) -> None:
    """For every valid ts, the key must still be alive at wall-clock ts+300 —
    the latest moment any replay of this exact request could still pass the
    timestamp check."""
    ts = NOW + ts_offset
    ttl = gate.compute_nonce_ttl(ts=ts, now=NOW)
    key_expires_at = NOW + ttl
    latest_possible_replay_time = ts + gate.NONCE_REPLAY_WINDOW_SECONDS
    assert key_expires_at >= latest_possible_replay_time


def test_ttl_is_always_positive_never_zero_or_negative() -> None:
    """A zero/negative EXPIRE deletes the key immediately in real Redis —
    would break the gate at exactly the moment it matters most."""
    for ts_offset in range(-300, 301, 25):
        ttl = gate.compute_nonce_ttl(ts=NOW + ts_offset, now=NOW)
        assert ttl > 0


# ---------------------------------------------------------------------------
# Replay vs. leak (requirement 2: доказать строго, не молча)
# ---------------------------------------------------------------------------


def test_first_use_of_a_nonce_is_accepted() -> None:
    store = gate.FakeNonceStore.empty()
    decision = gate.evaluate_nonce_gate(nonce="abc", ts=NOW, now=NOW, store=store)
    assert decision.accepted is True
    assert decision.reason == "fresh"


def test_second_use_of_the_same_nonce_is_rejected_as_replay() -> None:
    store = gate.FakeNonceStore.empty()
    gate.evaluate_nonce_gate(nonce="abc", ts=NOW, now=NOW, store=store)
    second = gate.evaluate_nonce_gate(nonce="abc", ts=NOW, now=NOW + 1, store=store)
    assert second.accepted is False
    assert second.reason == "replay"


def test_incr_expire_gap_does_not_allow_replay_even_if_expire_fails() -> None:
    """Core claim of ADR-0012, proven here: if EXPIRE fails/never runs after
    a successful INCR (process crash, Redis error), the key is left without
    a TTL forever — but a replay of the SAME nonce is still rejected,
    because INCR's own atomicity already advanced the counter past 1. The
    only cost is an orphaned key (storage/availability risk), never a
    security bypass."""
    store = gate.FakeNonceStore.empty()
    first = gate.evaluate_nonce_gate(
        nonce="abc", ts=NOW, now=NOW, store=store, expire_should_fail=True
    )
    assert first.accepted is False  # EXPIRE failed -> this request is rejected, fail closed
    assert first.reason == "expire_failed"
    assert store.counts["nonce:abc"] == 1  # but the counter DID advance

    replay = gate.evaluate_nonce_gate(nonce="abc", ts=NOW, now=NOW + 5, store=store)
    assert replay.accepted is False
    assert replay.reason == "replay"


def test_concurrent_incr_on_same_nonce_gives_exactly_one_winner() -> None:
    """`INCR` is atomic in real Redis: for any number of racing callers on
    the same key, exactly one gets back `1`. `FakeNonceStore` isn't
    threaded, but the property this test checks — at most one caller is
    ever accepted for a given nonce — is the only guarantee the gate's
    safety actually depends on, regardless of arrival order."""
    store = gate.FakeNonceStore.empty()
    results = [
        gate.evaluate_nonce_gate(nonce="race", ts=NOW, now=NOW, store=store) for _ in range(20)
    ]
    accepted = [r for r in results if r.accepted]
    assert len(accepted) == 1


def test_different_nonces_do_not_interfere() -> None:
    store = gate.FakeNonceStore.empty()
    a = gate.evaluate_nonce_gate(nonce="aaa", ts=NOW, now=NOW, store=store)
    b = gate.evaluate_nonce_gate(nonce="bbb", ts=NOW, now=NOW, store=store)
    assert a.accepted is True
    assert b.accepted is True


def test_expire_with_non_positive_ttl_is_rejected_by_fake_store() -> None:
    """Guards the test double itself against silently accepting the exact
    bug compute_nonce_ttl's floor exists to prevent."""
    store = gate.FakeNonceStore.empty()
    with pytest.raises(ValueError):
        store.expire("nonce:x", 0)


# ---------------------------------------------------------------------------
# HMAC signature — cross-checked against the parser's own signer and the
# committed test vector, not independently re-derived
# ---------------------------------------------------------------------------


def test_signature_matches_committed_hmac_test_vector() -> None:
    vector = json.loads((_MOCKS_DIR / "hmac_test_vector.json").read_text())
    signature = gate.sign_canonical(
        secret=vector["secret_utf8"].encode("utf-8"),
        timestamp=vector["timestamp"],
        nonce=vector["nonce"],
        raw_body=vector["body_bytes_utf8"].encode("utf-8"),
    )
    assert signature == vector["expected_signature_hex"]


def test_signature_matches_parser_signing_module() -> None:
    secret = b"cross-check-secret"
    timestamp = 1_700_000_000
    nonce = "deadbeef"
    body = b'{"schema_version":"1.2","report_html":"<b>x</b>"}'
    reference = gate.sign_canonical(secret=secret, timestamp=timestamp, nonce=nonce, raw_body=body)
    production = sign_request(secret=secret, timestamp=timestamp, nonce=nonce, body=body)
    assert reference == production


def test_verify_signature_rejects_tampered_body() -> None:
    secret = b"s"
    ts, nonce, body = NOW, "n", b"original"
    sig = gate.sign_canonical(secret=secret, timestamp=ts, nonce=nonce, raw_body=body)
    assert (
        gate.verify_signature(
            secret=secret, timestamp=ts, nonce=nonce, raw_body=b"tampered", signature_hex=sig
        )
        is False
    )
    assert (
        gate.verify_signature(
            secret=secret, timestamp=ts, nonce=nonce, raw_body=body, signature_hex=sig
        )
        is True
    )


def test_verify_signature_rejects_wrong_secret() -> None:
    ts, nonce, body = NOW, "n", b"payload"
    sig = gate.sign_canonical(secret=b"secret-a", timestamp=ts, nonce=nonce, raw_body=body)
    assert (
        gate.verify_signature(
            secret=b"secret-b", timestamp=ts, nonce=nonce, raw_body=body, signature_hex=sig
        )
        is False
    )
