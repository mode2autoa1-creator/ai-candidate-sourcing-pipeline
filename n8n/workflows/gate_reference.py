"""Reference implementation of the n8n HMAC/nonce webhook gate (ADR-0011, ADR-0012).

This module does NOT run in production. The actual gate executes as
JavaScript inside n8n Code-nodes (`n8n/workflows/*.json`), because verifying
requests arriving AT n8n is n8n's job, not the parser's (ADR-0003: parser
signs, n8n verifies — the two sides of one boundary). This module exists so
the gate's algorithm — timestamp window, constant-time HMAC comparison, and
the `INCR`-based nonce TTL formula — is written once, testable by `pytest`
(ADR-0003: "вся логика тестируется одним pytest"), and version-controlled
outside n8n's UI, before being hand-transcribed into the Code-node
JavaScript (`n8n/workflows/DESIGN.md` documents the transcription). Any
change to the algorithm is made HERE first, proven by
`tests/unit/test_n8n_gate_reference.py`, then mirrored into the JS — never
the other way around.

Not part of the installed `candidate_parser` package (not imported by any
production code, not in `pyproject.toml`'s package list) — it is a
specification/testing aid for logic that runs outside this repository's
runtime, kept in Git for the same reason ADR-0003 keeps everything else in
Git rather than n8n's UI: "логика версионируется в Git, а не в UI n8n."
"""

from __future__ import annotations

import hashlib
import hmac as hmac_lib
from dataclasses import dataclass, field

# ADR-0011: symmetric ±300s window on the HMAC timestamp header.
NONCE_REPLAY_WINDOW_SECONDS = 300

# Gate-execution latency + rounding margin for the nonce TTL — NOT a
# clock-skew allowance. Clock skew between the parser (which stamps `ts`)
# and n8n (which checks it) is what NONCE_REPLAY_WINDOW_SECONDS itself
# already tolerates; this constant only covers the small gap between
# reading "now" for the timestamp check and calling Redis EXPIRE within the
# same gate execution.
PROCESSING_MARGIN_SECONDS = 10

# A zero/negative EXPIRE deletes the key immediately in real Redis — the
# floor guarantees compute_nonce_ttl() never returns anything that would do
# that, even for a timestamp sitting right at the old edge of the window.
MIN_NONCE_TTL_SECONDS = PROCESSING_MARGIN_SECONDS

# Mathematical ceiling given verify_timestamp_window() already holds when
# compute_nonce_ttl() is called: the replay window for a signed request can
# never extend more than 2 * NONCE_REPLAY_WINDOW_SECONDS past "now" (see
# compute_nonce_ttl docstring for the derivation). Defensive clamp, not
# expected to ever bind in practice.
MAX_NONCE_TTL_SECONDS = 2 * NONCE_REPLAY_WINDOW_SECONDS + PROCESSING_MARGIN_SECONDS


def verify_timestamp_window(*, ts: int, now: int) -> bool:
    """ADR-0011: ``|now - ts| > 300`` is rejected, symmetrically in both directions."""
    return abs(now - ts) <= NONCE_REPLAY_WINDOW_SECONDS


def compute_nonce_ttl(*, ts: int, now: int) -> int:
    """Minimum-sufficient TTL (seconds) for the nonce key, given ``ts`` already
    passed :func:`verify_timestamp_window`.

    Proof (requirement 3, "нельзя слепо ставить 300 секунд"): a signed
    request carrying timestamp ``ts`` can pass the timestamp check at any
    wall-clock time in ``[ts-300, ts+300]`` — a 600-second-wide window in
    the worst case, not 300. A replay is only possible while that window
    remains open. The nonce key, created at wall-clock ``now``, must
    therefore stay alive until at least ``ts + 300`` — the latest instant
    any replay of this exact signed payload could still pass the timestamp
    check. ``remaining = (ts + 300) - now`` is exactly that remaining
    duration; ``PROCESSING_MARGIN_SECONDS`` covers the gap between reading
    ``now`` for the timestamp check and the Redis ``EXPIRE`` call.

    A flat ``TTL = 300`` (or ``310``) is provably insufficient whenever
    ``ts`` sits toward the future edge of the tolerance window: at
    ``ts == now + 300``, the true required TTL is ``600 + margin``, roughly
    double a flat constant — see
    ``test_flat_300_second_ttl_is_provably_insufficient_for_future_edge_timestamp``.

    Clamped to ``[MIN_NONCE_TTL_SECONDS, MAX_NONCE_TTL_SECONDS]``: the floor
    guards against a zero/negative ``EXPIRE`` for timestamps at the old edge
    of the window (``remaining`` can be ~0 there); the ceiling is a
    defensive sanity clamp that should never actually bind given
    :func:`verify_timestamp_window` already holds by the time this is called.
    """
    remaining = (ts + NONCE_REPLAY_WINDOW_SECONDS) - now
    ttl = remaining + PROCESSING_MARGIN_SECONDS
    return max(MIN_NONCE_TTL_SECONDS, min(MAX_NONCE_TTL_SECONDS, ttl))


def sign_canonical(*, secret: bytes, timestamp: int, nonce: str, raw_body: bytes) -> str:
    """Same algorithm as ``integrations/signing.py::sign_request`` — mirrored
    here (not imported) so the two sides of the boundary (parser signs,
    n8n verifies) are provably the same shape, checked by
    ``test_signature_matches_parser_signing_module``, not independently
    re-derived and silently allowed to drift apart.
    """
    prefix = f"{timestamp}.{nonce}.".encode("ascii")
    return hmac_lib.new(secret, prefix + raw_body, hashlib.sha256).hexdigest()


def verify_signature(
    *, secret: bytes, timestamp: int, nonce: str, raw_body: bytes, signature_hex: str
) -> bool:
    """Constant-time comparison, as ADR-0011 requires ("сравнение подписи constant-time")."""
    expected = sign_canonical(secret=secret, timestamp=timestamp, nonce=nonce, raw_body=raw_body)
    return hmac_lib.compare_digest(expected, signature_hex)


@dataclass
class FakeNonceStore:
    """Minimal in-memory stand-in for Redis's ``INCR``/``EXPIRE`` — enough to
    prove the accept-only-count-1 algorithm's replay/leak properties in
    `pytest`, without a real Redis. Not a Redis client: models only the
    counter/TTL semantics the proof needs, not network failures or eviction.
    """

    counts: dict[str, int] = field(default_factory=dict)
    ttls: dict[str, int] = field(default_factory=dict)

    @classmethod
    def empty(cls) -> FakeNonceStore:
        return cls()

    def incr(self, key: str) -> int:
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]

    def expire(self, key: str, ttl_seconds: int) -> None:
        if ttl_seconds <= 0:
            raise ValueError("EXPIRE with ttl <= 0 is a gate bug, not a valid state")
        self.ttls[key] = ttl_seconds


@dataclass(frozen=True)
class GateDecision:
    accepted: bool
    reason: str


def evaluate_nonce_gate(
    *,
    nonce: str,
    ts: int,
    now: int,
    store: FakeNonceStore,
    expire_should_fail: bool = False,
) -> GateDecision:
    """Mirrors the n8n Code-node's nonce step: ``INCR`` → accept only
    ``count == 1`` → ``EXPIRE`` → continue only if ``EXPIRE`` succeeds. Any
    error anywhere → reject (fail closed) — matching the real Redis node's
    own "Continue On Fail = OFF" default, which aborts the whole workflow
    execution (and n8n auto-responds with an error) if either the
    underlying ``incr()`` or ``expire()`` call throws (`DESIGN.md`,
    "Nonce-гейт").

    ``expire_should_fail`` simulates exactly that: a crash/error between a
    successful ``INCR`` and the following ``EXPIRE`` (real cause: process
    kill, Redis connection drop, `OOM` on write) — used by
    ``test_incr_expire_gap_does_not_allow_replay_even_if_expire_fails`` to
    prove the counter has already advanced even though this call is
    rejected, which is the entire basis of ADR-0012's "leak, not replay"
    claim.
    """
    key = f"nonce:{nonce}"
    count = store.incr(key)
    if count != 1:
        return GateDecision(accepted=False, reason="replay")
    if expire_should_fail:
        return GateDecision(accepted=False, reason="expire_failed")
    ttl = compute_nonce_ttl(ts=ts, now=now)
    store.expire(key, ttl)
    return GateDecision(accepted=True, reason="fresh")
