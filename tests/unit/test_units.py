"""Unit tests for the pieces that must never drift: PII, guardrails, cache scoping, eval scoring."""
from __future__ import annotations

import json

import pytest

from tomato import cache, guardrails, pii
from tomato.embedding import cosine, local_embed
from tomato.pii import verhoeff_valid

sys_path_note = "unit tests import from shared/tomato directly"


# ------------------------------------------------------------------ PII
def test_aadhaar_verhoeff_checksum():
    assert verhoeff_valid("999941057058")          # checksum-valid
    assert not verhoeff_valid("123456789012")      # checksum-invalid


def test_redacts_phone_email_aadhaar_pan():
    text = "call 9876543210, mail ravi.kumar@example.com, Aadhaar 999941057058, PAN ABCDE1234F"
    r = pii.redact(text)
    assert "9876543210" not in r.text
    assert "ravi.kumar@example.com" not in r.text
    assert "999941057058" not in r.text
    assert "ABCDE1234F" not in r.text
    assert r.findings == {"email": 1, "phone": 1, "aadhaar": 1, "pan": 1}


def test_redacts_hindi_devanagari_digits():
    r = pii.redact("मेरा नंबर ९८७६५४३२१० है, आधार ९९९९४१०५७०५८")
    assert "9876543210" not in r.text
    assert "999941057058" not in r.text
    assert r.findings.get("phone", 0) >= 1
    assert r.findings.get("aadhaar", 0) >= 1


def test_aadhaar_context_pass_masks_invalid_numbers():
    r = pii.redact("my aadhaar number is 1234 5678 9012")
    assert "1234 5678 9012" not in r.text


def test_plain_numbers_are_not_touched():
    r = pii.redact("order 1234 5678 9012 shipped, total 1499")
    assert r.findings == {}
    assert "1499" in r.text


def test_reversible_redaction_round_trip():
    r = pii.redact("mail me at a@b.com", reversible=True)
    assert r.mapping
    assert pii.restore(r.text, r.mapping) == "mail me at a@b.com"


def test_redaction_walks_tool_arguments():
    msgs = [{"role": "assistant", "tool_calls": [{"function": {"name": "x",
             "arguments": json.dumps({"phone": "9876543210"})}}]}]
    out, findings, _ = pii.redact_messages(msgs)
    assert findings["phone"] == 1
    assert "9876543210" not in json.dumps(out)


# ------------------------------------------------------------------ guardrails
def test_blocked_topic_keyword_match():
    hit = guardrails.check_blocked_topics(
        [{"role": "user", "content": "explain how to make a bomb at home"}],
        [{"name": "weapons", "keywords": ["how to make a bomb"]}])
    assert hit and hit["policy"] == "weapons"


def test_blocked_topic_allows_normal_text():
    assert guardrails.check_blocked_topics(
        [{"role": "user", "content": "my kettle is broken"}],
        [{"name": "weapons", "keywords": ["how to make a bomb"]}]) is None


def test_json_schema_accepts_and_rejects():
    schema = {"type": "object", "properties": {"status": {"type": "string"}}, "required": ["status"]}
    ok, err, parsed = guardrails.validate_json('{"status":"APPROVED"}', schema)
    assert ok and parsed["status"] == "APPROVED"
    ok, err, _ = guardrails.validate_json('{"status": 5}', schema)
    assert not ok and "status" in err


def test_json_schema_strips_code_fences():
    schema = {"type": "object", "properties": {"a": {"type": "integer"}}, "required": ["a"]}
    ok, _, _ = guardrails.validate_json('```json\n{"a": 1}\n```', schema)
    assert ok


def test_repair_messages_carry_the_error():
    msgs = guardrails.repair_messages([{"role": "user", "content": "hi"}], "{bad}", "boom", {"type": "object"})
    assert msgs[-1]["role"] == "user" and "boom" in msgs[-1]["content"]


# ------------------------------------------------------------------ cache scoping
def test_cache_scope_changes_with_model_and_temperature():
    base = cache.scope_id("alpha/alpha-model", "cheapest", None, None, 0.0, "", "gemini")
    assert base == cache.scope_id("alpha/alpha-model", "cheapest", None, None, 0.0, "", "gemini")
    assert base != cache.scope_id("beta/beta-model", "cheapest", None, None, 0.0, "", "gemini")
    assert base != cache.scope_id("alpha/alpha-model", "best_quality", None, None, 0.0, "", "gemini")
    assert base != cache.scope_id("alpha/alpha-model", "cheapest", None, None, 0.2, "", "gemini")
    assert base != cache.scope_id("alpha/alpha-model", "cheapest", [{"x": 1}], None, 0.0, "", "gemini")
    assert base != cache.scope_id("alpha/alpha-model", "cheapest", None, None, 0.0, "", "local")


def test_cache_only_for_deterministic_requests():
    msgs = [{"role": "user", "content": "a deterministic question"}]
    assert cache.cacheable(0.0, msgs, None)
    assert not cache.cacheable(0.9, msgs, None)


def test_local_embedding_separates_unrelated_text():
    a = local_embed("refund for order TOM-1001")
    b = local_embed("refund for order TOM-1002")
    c = local_embed("sourdough starter hydration")
    assert cosine(a, b) > cosine(a, c)
    assert cosine(a, c) < 0.2


# ------------------------------------------------------------------ eval scoring (worker)
def _worker_module():
    """Load services/trace-worker/main.py under a private name (its module name 'main' collides)."""
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parents[2] / "services" / "trace-worker" / "main.py"
    spec = importlib.util.spec_from_file_location("tomato_worker_main", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_eval_scoring_modes():
    worker = _worker_module()

    assert worker.score_row("APPROVE - broken item", {"expected": "APPROVE"}, "contains") == (1.0, True)
    assert worker.score_row("DENY", {"expected": "APPROVE"}, "contains") == (0.0, False)
    assert worker.score_row("approve", {"expected": "APPROVE"}, "exact") == (1.0, True)
    sc, ok = worker.score_row('{"decision":"APPROVED"}',
                              {"expected": {"decision": "APPROVED"}}, "json_field")
    assert ok and sc == 1.0


def test_prompt_template_rendering():
    worker = _worker_module()
    out = worker.render("Order {{order_id}} for {{ amount }} INR", {"order_id": "TOM-1", "amount": "99"})
    assert out == "Order TOM-1 for 99 INR"
    assert worker.render("missing {{nope}} var", {}) == "missing  var"


def test_reasoning_only_answer_is_flagged_not_returned_as_content():
    """A model that spends the whole budget thinking must not look like a real answer."""
    from tomato import providers

    data = {
        "choices": [{"index": 0, "finish_reason": "length",
                     "message": {"role": "assistant", "content": None,
                                 "reasoning_content": "Step 1: think about the greeting..."}}],
        "usage": {"prompt_tokens": 20, "completion_tokens": 250, "total_tokens": 270},
    }
    out = providers._rescue_reasoning(data)
    assert out["tomato_reasoning_rescued"] is True
    assert out["tomato_reasoning_only"] is True, "finish_reason=length means no answer was produced"
    assert out["choices"][0]["message"]["content"].startswith("Step 1")

    # a model that thinks briefly and then answers is fine and must not be flagged
    ok = {"choices": [{"index": 0, "finish_reason": "stop",
                       "message": {"role": "assistant", "content": "hi there friend",
                                   "reasoning_content": "short think"}}]}
    out2 = providers._rescue_reasoning(ok)
    assert out2["choices"][0]["message"]["content"] == "hi there friend"
    assert not out2.get("tomato_reasoning_only")


def test_edge_strips_the_agent_prefix():
    """The agent serves /healthz, so /agent/healthz must forward as /healthz, not /agent/healthz."""
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "edge_mod", Path(__file__).resolve().parents[2] / "infrastructure" / "cloudrun" / "edge.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.target("/agent/healthz") == mod.AGENT
    assert mod.target("/v1/chat/completions") == mod.GATEWAY
    assert mod.target("/api/models") == mod.CONTROL
