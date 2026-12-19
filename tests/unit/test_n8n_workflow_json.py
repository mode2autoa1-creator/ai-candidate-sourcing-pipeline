"""Static structural checks for the importable n8n workflow exports (ADR-0003/
0010/0011/0012, `n8n/workflows/DESIGN.md`).

These are regression tests, not a substitute for actually importing into a
real n8n instance (which this repository has no access to — see
`n8n/workflows/DESIGN.md`, "Импортируемость... не доказана"). They turn the
previous hand-run "чеклист гигиены экспорта" (grep commands) into automated
assertions, so a future re-export from n8n's UI cannot silently reintroduce
a secret, a dead model name, or a disabled fail-closed setting without
`pytest` catching it.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

WORKFLOWS_DIR = Path(__file__).resolve().parents[2] / "n8n" / "workflows"
GATE_REF_PATH = WORKFLOWS_DIR / "gate_reference.py"

WORKFLOW_FILES = {
    "candidate_message_analysis": WORKFLOWS_DIR / "candidate_message_analysis.json",
    "send_candidate_report": WORKFLOWS_DIR / "send_candidate_report.json",
}

ALLOWED_HTTP_HOSTS = {
    "api.deepseek.com",
    # Inert "$schema" metadata inside the embedded JSON Schema text
    # (schemas/analysis_response.schema.json) — descriptive reference text,
    # not a URL the workflow ever calls.
    "json-schema.org",
}

# Secret-shaped strings we must never find literally in the exported JSON.
FORBIDDEN_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9]{16,}"),  # generic API-key shape
    re.compile(r"\bbot\d{6,}:[A-Za-z0-9_-]{30,}\b"),  # Telegram bot token shape
    re.compile(r"(?i)openssl rand -hex 32\s*[:=]\s*[0-9a-f]{32,}"),  # a resolved secret
]


def _load(name: str) -> dict[str, Any]:
    return json.loads(WORKFLOW_FILES[name].read_text())


def _all_nodes(wf: dict[str, Any]) -> list[dict[str, Any]]:
    return wf["nodes"]


def _nodes_by_type(wf: dict[str, Any], node_type: str) -> list[dict[str, Any]]:
    return [n for n in _all_nodes(wf) if n["type"] == node_type]


def _code_js_blocks(wf: dict[str, Any]) -> dict[str, str]:
    return {
        n["name"]: n["parameters"]["jsCode"]
        for n in _nodes_by_type(wf, "n8n-nodes-base.code")
    }


# ---------------------------------------------------------------------------
# Both files: basic well-formedness
# ---------------------------------------------------------------------------


def test_both_workflow_files_exist_and_are_valid_json() -> None:
    for name in WORKFLOW_FILES:
        wf = _load(name)
        assert wf["name"] == name
        assert isinstance(wf["nodes"], list) and len(wf["nodes"]) > 0
        assert isinstance(wf["connections"], dict)


def test_neither_workflow_is_active_by_default() -> None:
    """Importing must never silently start accepting production traffic —
    the owner activates explicitly after reviewing (DESIGN.md, "Инструкция
    импорта")."""
    for name in WORKFLOW_FILES:
        assert _load(name)["active"] is False


# ---------------------------------------------------------------------------
# Hygiene: no secrets, no dead model name, no real chat_id, no stray URLs
# ---------------------------------------------------------------------------


def test_no_forbidden_secret_shaped_strings() -> None:
    for name, path in WORKFLOW_FILES.items():
        raw = path.read_text()
        for pattern in FORBIDDEN_PATTERNS:
            assert not pattern.search(raw), f"{name}: matched forbidden pattern {pattern.pattern}"


def test_no_dead_model_name_deepseek_chat() -> None:
    """ADR-0010: `deepseek-chat` is dead 2026-07-24, forbidden in the codebase."""
    for name, path in WORKFLOW_FILES.items():
        assert "deepseek-chat" not in path.read_text(), name


def test_analysis_workflow_uses_pinned_model_and_thinking_disabled() -> None:
    wf = _load("candidate_message_analysis")
    assert "Build DeepSeek messages" in _code_js_blocks(wf)
    deepseek_node = _nodes_by_type(wf, "n8n-nodes-base.httpRequest")[0]
    body_expr = deepseek_node["parameters"]["jsonBody"]
    assert "deepseek-v4-flash" in body_expr
    assert "thinking" in body_expr and "disabled" in body_expr
    assert "response_format" in body_expr and "json_object" in body_expr
    # built by the upstream Code node, not re-inlined here
    assert "$json.messages" in body_expr


def test_deepseek_url_is_the_only_external_host_and_is_https() -> None:
    wf = _load("candidate_message_analysis")
    for node in _nodes_by_type(wf, "n8n-nodes-base.httpRequest"):
        url = node["parameters"]["url"]
        assert url.startswith("https://"), url
        host = url.split("://", 1)[1].split("/", 1)[0]
        assert host in ALLOWED_HTTP_HOSTS, f"unexpected external host: {host}"


def test_no_arbitrary_external_urls_anywhere_in_either_file() -> None:
    url_pattern = re.compile(r"https?://[^\s\"'\\]+")
    for name, path in WORKFLOW_FILES.items():
        raw = path.read_text()
        for match in url_pattern.findall(raw):
            host = match.split("://", 1)[1].split("/", 1)[0]
            assert host in ALLOWED_HTTP_HOSTS, f"{name}: unexpected URL host {host} ({match[:80]})"


def test_report_chat_id_is_a_placeholder_not_a_real_value() -> None:
    wf = _load("send_candidate_report")
    telegram_node = _nodes_by_type(wf, "n8n-nodes-base.telegram")[0]
    chat_id = telegram_node["parameters"]["chatId"]
    assert chat_id == "SET_REPORT_CHAT_ID_IN_N8N"
    assert not re.fullmatch(r"-?\d{5,}", chat_id)  # not a real numeric Telegram chat id


def test_credentials_are_referenced_by_name_only_never_populated_with_data() -> None:
    for name in WORKFLOW_FILES:
        wf = _load(name)
        for node in _all_nodes(wf):
            creds = node.get("credentials")
            if creds is None:
                continue
            for cred_type, cred_ref in creds.items():
                assert set(cred_ref.keys()) <= {"id", "name"}, (
                    f"{name}/{node['name']}/{cred_type}: credential carries more than "
                    f"id/name -> {sorted(cred_ref.keys())}"
                )
                assert "REPLACE_WITH" in cred_ref["id"] or cred_ref["id"], cred_ref


# ---------------------------------------------------------------------------
# Fail-closed: Continue On Fail / Retry On Fail must stay off on the
# security- and delivery-critical nodes
# ---------------------------------------------------------------------------


def test_gate_and_nonce_nodes_never_continue_on_fail() -> None:
    critical_types = {
        "n8n-nodes-base.code",
        "n8n-nodes-base.redis",
        "n8n-nodes-base.httpRequest",
    }
    for name in WORKFLOW_FILES:
        wf = _load(name)
        for node in _all_nodes(wf):
            if node["type"] in critical_types:
                assert node.get("continueOnFail") is False, (
                    f"{name}/{node['name']}: continueOnFail must be explicitly False"
                )


def test_telegram_node_has_no_retry_and_no_continue_on_fail() -> None:
    """Requirement (send_candidate_report): delivery is irreversible, a retry
    after a committed claim risks a duplicate report (ADR-0008)."""
    wf = _load("send_candidate_report")
    telegram_node = _nodes_by_type(wf, "n8n-nodes-base.telegram")[0]
    assert telegram_node.get("retryOnFail") is False
    assert telegram_node.get("continueOnFail") is False


# ---------------------------------------------------------------------------
# Webhook: Raw Body on, path matches .env.example, respond via dedicated node
# ---------------------------------------------------------------------------


def test_webhook_paths_match_env_example() -> None:
    env_example = (WORKFLOWS_DIR.parents[1] / ".env.example").read_text()
    assert "N8N_ANALYSIS_WEBHOOK_PATH=/webhook/candidate-message-analysis" in env_example
    assert "N8N_REPORT_WEBHOOK_PATH=/webhook/send-candidate-report" in env_example

    analysis_wf = _load("candidate_message_analysis")
    report_wf = _load("send_candidate_report")
    analysis_webhook = _nodes_by_type(analysis_wf, "n8n-nodes-base.webhook")[0]
    report_webhook = _nodes_by_type(report_wf, "n8n-nodes-base.webhook")[0]
    assert analysis_webhook["parameters"]["path"] == "candidate-message-analysis"
    assert report_webhook["parameters"]["path"] == "send-candidate-report"


def test_webhook_raw_body_option_is_enabled() -> None:
    """Blocker A (n8n/workflows/DESIGN.md): HMAC must be computed over raw
    bytes, never over a re-parsed $json.body."""
    for name in WORKFLOW_FILES:
        webhook = _nodes_by_type(_load(name), "n8n-nodes-base.webhook")[0]
        assert webhook["parameters"]["options"]["rawBody"] is True


def test_webhook_responds_via_dedicated_response_node() -> None:
    for name in WORKFLOW_FILES:
        webhook = _nodes_by_type(_load(name), "n8n-nodes-base.webhook")[0]
        assert webhook["parameters"]["responseMode"] == "responseNode"


def test_analysis_workflow_has_no_telegram_node() -> None:
    """Structural guarantee (Phase 5 acceptance): the analysis workflow
    physically cannot send to Telegram."""
    wf = _load("candidate_message_analysis")
    assert _nodes_by_type(wf, "n8n-nodes-base.telegram") == []


def test_report_workflow_has_no_deepseek_or_http_request_node() -> None:
    """Symmetric guarantee: the report-sending workflow never calls an LLM."""
    wf = _load("send_candidate_report")
    assert _nodes_by_type(wf, "n8n-nodes-base.httpRequest") == []


# ---------------------------------------------------------------------------
# Nonce gate: INCR-based, not SET NX (unavailable), TTL formula matches the
# tested Python reference exactly — not re-derived independently in the JS.
# ---------------------------------------------------------------------------


def test_redis_node_uses_incr_not_set_nx() -> None:
    for name in WORKFLOW_FILES:
        redis_node = _nodes_by_type(_load(name), "n8n-nodes-base.redis")[0]
        assert redis_node["parameters"]["operation"] == "incr"
        assert redis_node["parameters"]["expire"] is True
        assert "nx" not in json.dumps(redis_node["parameters"]).lower()


def test_gate_js_constants_match_python_reference_exactly() -> None:
    """The JS embedded in both workflows and gate_reference.py (tested by
    test_n8n_gate_reference.py) must use the identical REPLAY_WINDOW /
    PROCESSING_MARGIN constants — this test fails loudly if someone edits
    one side without the other."""
    py_source = GATE_REF_PATH.read_text()
    py_window = int(re.search(r"NONCE_REPLAY_WINDOW_SECONDS = (\d+)", py_source).group(1))
    py_margin = int(re.search(r"PROCESSING_MARGIN_SECONDS = (\d+)", py_source).group(1))

    for name in WORKFLOW_FILES:
        js = _code_js_blocks(_load(name))["Verify HMAC + parse body"]
        js_window = int(re.search(r"REPLAY_WINDOW_SECONDS = (\d+)", js).group(1))
        js_margin = int(re.search(r"PROCESSING_MARGIN_SECONDS = (\d+)", js).group(1))
        assert js_window == py_window, name
        assert js_margin == py_margin, name


def _strip_js_line_comments(js: str) -> str:
    """Drop `//`-comment text so a check for "is this identifier actually
    used in code" isn't tripped by the same identifier appearing in an
    explanatory comment (e.g. "NOT via $json.body, because...")."""
    return "\n".join(line.split("//", 1)[0] for line in js.splitlines())


def test_gate_js_never_uses_json_body_for_signature_only_binary_data() -> None:
    """The one thing this whole round exists to fix: the signature must be
    computed over $binary.data.data (raw bytes), never $json.body (which may
    have been re-parsed/re-serialized). Comments are allowed to mention
    $json.body (to explain why it's avoided) — only executable use is checked."""
    for name in WORKFLOW_FILES:
        js = _code_js_blocks(_load(name))["Verify HMAC + parse body"]
        assert "binary.data.data" in js
        code_only = _strip_js_line_comments(js)
        assert "$json.body" not in code_only
        assert "item.json.body" not in code_only


def test_gate_js_uses_constant_time_comparison() -> None:
    for name in WORKFLOW_FILES:
        js = _code_js_blocks(_load(name))["Verify HMAC + parse body"]
        assert "timingSafeEqual" in js


def test_gate_js_reads_hmac_secret_from_environment_not_hardcoded() -> None:
    """n8n 2.13.4 Self Hosted runs Code nodes through the Task Runner, where
    `process` is not defined (`ReferenceError: process is not defined`,
    confirmed live, Stage 7 2026-07-22) — the secret must come from n8n's own
    `$env`, never `process.env`."""
    for name in WORKFLOW_FILES:
        js = _code_js_blocks(_load(name))["Verify HMAC + parse body"]
        assert "$env.PARSER_N8N_HMAC_SECRET" in js


def test_no_code_node_reads_process_env_anywhere() -> None:
    """Same Task Runner constraint as above, checked across every Code node
    in both workflows, not just the gate — `process` (env or otherwise) is
    never available. Comments are allowed to mention `process.env` (to
    explain why it's avoided); only executable use is checked."""
    for name in WORKFLOW_FILES:
        for node_name, js in _code_js_blocks(_load(name)).items():
            code_only = _strip_js_line_comments(js)
            assert "process.env" not in code_only, f"{name}/{node_name}"
            assert "process." not in code_only, f"{name}/{node_name}"


# ---------------------------------------------------------------------------
# Code node mode vs. return shape (Stage 7, 2026-07-22 live test): "Run Once
# for Each Item" must return a single `{ json: ... }`, not `[{ json: ... }]`.
# ---------------------------------------------------------------------------


def test_run_once_for_each_item_code_nodes_never_return_an_array() -> None:
    array_return = re.compile(r"return\s*\[\s*\{")
    for name in WORKFLOW_FILES:
        wf = _load(name)
        for n in _nodes_by_type(wf, "n8n-nodes-base.code"):
            if n["parameters"].get("mode") == "runOnceForEachItem":
                js = n["parameters"]["jsCode"]
                assert not array_return.search(js), (
                    f"{name}/{n['name']}: array-wrapped return in "
                    f"runOnceForEachItem mode"
                )


# ---------------------------------------------------------------------------
# Post-Redis field access: the Redis node (Increment) replaces the item's
# `json` payload, so anything downstream of Redis+IF that needs data from
# the HMAC gate's output must reference that node explicitly, not `$json`.
# ---------------------------------------------------------------------------


def test_telegram_text_reads_report_html_via_explicit_node_reference() -> None:
    """Regression guard (Stage 7, 2026-07-22 live test): a bare
    `$json.request.report_html` broke here because `$json` no longer carries
    `request` after Redis+IF — must reference the HMAC node's own output."""
    wf = _load("send_candidate_report")
    telegram_node = _nodes_by_type(wf, "n8n-nodes-base.telegram")[0]
    text_expr = telegram_node["parameters"]["text"]
    assert "$('Verify HMAC + parse body').first().json.request.report_html" in text_expr
    assert text_expr != "={{ $json.request.report_html }}"


def test_build_deepseek_messages_reads_request_via_explicit_node_reference() -> None:
    """Same architectural position as the Telegram node above (immediately
    after Redis+IF) — applied for consistency, not independently exercised
    by a live test the way the Telegram case was (see Stage 7 report)."""
    wf = _load("candidate_message_analysis")
    js = _code_js_blocks(wf)["Build DeepSeek messages"]
    assert "$('Verify HMAC + parse body').first().json.request" in js
    code_only = _strip_js_line_comments(js)
    assert "$json.request" not in code_only


# ---------------------------------------------------------------------------
# Response contract: replay is always 401 + {"error":"replay_detected"};
# success always carries a positive integer telegram_message_id.
# ---------------------------------------------------------------------------


def test_replay_response_is_exactly_401_with_error_body() -> None:
    for name in WORKFLOW_FILES:
        wf = _load(name)
        respond_nodes = _nodes_by_type(wf, "n8n-nodes-base.respondToWebhook")
        replay_node = next(n for n in respond_nodes if n["name"] == "Respond 401 (replay)")
        assert replay_node["parameters"]["options"]["responseCode"] == 401
        assert replay_node["parameters"]["responseBody"] == "={{ {error: 'replay_detected'} }}"


def test_extract_telegram_id_enforces_positive_integer() -> None:
    wf = _load("send_candidate_report")
    js = _code_js_blocks(wf)["Extract telegram_message_id"]
    assert "Number.isInteger(messageId)" in js
    assert "messageId <= 0" in js
    assert "telegram_message_id: messageId" in js


# ---------------------------------------------------------------------------
# Stage 7 fixture: valid against schemas/send_report_request.schema.json,
# and carries no PII/secret-shaped content.
# ---------------------------------------------------------------------------


def test_stage7_report_fixture_matches_send_report_request_schema() -> None:
    repo_root = WORKFLOWS_DIR.parents[1]
    fixture_path = repo_root / "tests" / "fixtures" / "stage7_send_report_request.json"
    schema_path = repo_root / "schemas" / "send_report_request.schema.json"
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    schema = json.loads(schema_path.read_text(encoding="utf-8"))

    assert set(schema["required"]) <= set(fixture.keys())
    if schema.get("additionalProperties") is False:
        assert set(fixture.keys()) <= set(schema["properties"].keys())
    assert isinstance(fixture["report_html"], str) and fixture["report_html"]
    assert fixture.get("schema_version", "1.2") == "1.2"

    # No secret/PII-shaped content in a fixture meant to be committed to Git.
    raw = fixture_path.read_text(encoding="utf-8")
    for pattern in FORBIDDEN_PATTERNS:
        assert not pattern.search(raw)
    assert not re.search(r"-?\d{5,}", raw)  # no real-looking chat_id / phone-shaped digits


def _assert_matches_defn(instance: dict, defn: dict, schema: dict) -> None:
    """Minimal $ref-aware required/additionalProperties check — not a full
    JSON Schema validator, just enough to catch a fixture drifting from the
    Pydantic-generated schema (same spirit as the other structural checks
    in this file: parse and check, don't just grep)."""
    assert set(defn.get("required", [])) <= set(instance.keys())
    if defn.get("additionalProperties") is False:
        assert set(instance.keys()) <= set(defn["properties"].keys())
    for key, sub_schema in defn.get("properties", {}).items():
        ref = sub_schema.get("$ref")
        if ref and key in instance and isinstance(instance[key], dict):
            sub_defn = schema["$defs"][ref.rsplit("/", 1)[-1]]
            _assert_matches_defn(instance[key], sub_defn, schema)


def test_stage7_analysis_fixture_matches_analysis_request_schema() -> None:
    repo_root = WORKFLOWS_DIR.parents[1]
    fixtures_dir = repo_root / "tests" / "fixtures"
    fixture_path = fixtures_dir / "stage7_candidate_message_analysis_request.json"
    schema_path = repo_root / "schemas" / "analysis_request.schema.json"
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    schema = json.loads(schema_path.read_text(encoding="utf-8"))

    _assert_matches_defn(fixture, schema, schema)
    assert fixture.get("schema_version", "1.2") == "1.2"
    assert fixture["vacancies"] == []  # empty is valid — no vacancies needed for a gate smoke-test
    assert isinstance(fixture["message"]["text"], str) and fixture["message"]["text"]

    raw = fixture_path.read_text(encoding="utf-8")
    for pattern in FORBIDDEN_PATTERNS:
        assert not pattern.search(raw)


# ---------------------------------------------------------------------------
# Prompt drift: prompts/*.md must stay the source of truth for what is actually
# sent. Audit 2026-08-27 found them at v2 while the live workflow ran v3 — the
# `axes.role` fix (2026-08-17) was applied in n8n's UI and never mirrored back.
# ---------------------------------------------------------------------------

PROMPTS_DIR = Path(__file__).resolve().parents[2] / "prompts"
SYSTEM_PROMPT_PATH = PROMPTS_DIR / "candidate_analysis_system.md"
USER_PROMPT_PATH = PROMPTS_DIR / "candidate_analysis_user.md"


def _js_string_literal_after(js: str, marker: str) -> str:
    """Decode the JSON string literal that follows `marker` in a JS source."""
    start = js.index(marker) + len(marker)
    value, _ = json.JSONDecoder().raw_decode(js[start:])
    assert isinstance(value, str)
    return value


def test_system_prompt_file_matches_workflow_byte_for_byte() -> None:
    """`SYSTEM_PROMPT_TEXT` in the workflow IS the cached prefix (ADR-0010).

    A single differing byte between the file and the workflow means the
    repository documents a prompt that is not the one being paid for, and the
    next person editing `prompts/` silently edits nothing. Verified against the
    live n8n instance on 2026-08-27 (sha256 5ed852775ad1b8ec, 5960 chars) —
    the workflow export is a faithful mirror of production for this node.
    """
    js = _code_js_blocks(_load("candidate_message_analysis"))["Build DeepSeek messages"]
    embedded = _js_string_literal_after(js, "const SYSTEM_PROMPT_TEXT = ")
    assert SYSTEM_PROMPT_PATH.read_text() == embedded


def test_prompt_version_marker_agrees_across_both_prompt_files_and_workflow() -> None:
    """`prompt_version` is a versioned contract (AGENTS §8): all three must agree."""
    js = _code_js_blocks(_load("candidate_message_analysis"))["Build DeepSeek messages"]
    embedded = _js_string_literal_after(js, "const SYSTEM_PROMPT_TEXT = ")

    pattern = re.compile(r"prompt_version:\s*(candidate-analysis-v\d+)")
    versions = {
        "workflow": pattern.search(embedded).group(1),
        "system prompt file": pattern.search(SYSTEM_PROMPT_PATH.read_text()).group(1),
        "user prompt file": pattern.search(USER_PROMPT_PATH.read_text()).group(1),
    }
    assert len(set(versions.values())) == 1, versions
