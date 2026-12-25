"""Blocked-topic policy + JSON-schema output validation with a single repair retry."""
from __future__ import annotations

import json
import re
from typing import Any

import jsonschema


def _compile(topic: Any) -> tuple[str, list[re.Pattern]]:
    if isinstance(topic, str):
        return topic, [re.compile(re.escape(topic), re.IGNORECASE)]
    name = str(topic.get("name") or topic.get("id") or "policy")
    pats: list[re.Pattern] = []
    for p in topic.get("patterns", []) or []:
        try:
            pats.append(re.compile(p, re.IGNORECASE))
        except re.error:
            continue
    for kw in topic.get("keywords", []) or []:
        pats.append(re.compile(r"\b" + re.escape(str(kw)) + r"\b", re.IGNORECASE))
    return name, pats


def check_blocked_topics(messages: list[dict], topics: list[Any]) -> dict[str, Any] | None:
    """Returns the first policy hit, or None."""
    if not topics:
        return None
    text = "\n".join(
        m.get("content") if isinstance(m.get("content"), str) else json.dumps(m.get("content"))
        for m in messages or []
        if m.get("role") in ("user", "system", "tool", None)
    )
    for topic in topics:
        name, pats = _compile(topic)
        for pat in pats:
            m = pat.search(text)
            if m:
                return {"policy": name, "match": m.group(0)[:80]}
    return None


def extract_schema(response_format: dict | None) -> tuple[dict | None, str | None]:
    """(json_schema, name) from an OpenAI response_format object."""
    if not response_format:
        return None, None
    if response_format.get("type") == "json_schema":
        spec = response_format.get("json_schema") or {}
        return spec.get("schema"), spec.get("name") or "output"
    if response_format.get("type") == "json_object":
        return {"type": "object"}, "output"
    return None, None


def validate_json(content: str, schema: dict | None) -> tuple[bool, str | None, Any]:
    """Validate model output against a JSON schema. Returns (ok, error, parsed)."""
    try:
        parsed = json.loads(_strip_fences(content))
    except Exception as exc:
        return False, f"output is not valid JSON: {exc}", None
    if schema is None:
        return True, None, parsed
    try:
        jsonschema.validate(parsed, schema)
        return True, None, parsed
    except jsonschema.ValidationError as exc:
        path = "/".join(str(p) for p in exc.absolute_path) or "<root>"
        return False, f"schema violation at {path}: {exc.message}", parsed


def _strip_fences(text: str) -> str:
    t = (text or "").strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*\s*", "", t)
        t = re.sub(r"\s*```$", "", t)
    return t.strip()


def repair_messages(messages: list[dict], bad_output: str, error: str, schema: dict) -> list[dict]:
    """One repair attempt: replay the conversation, show the broken output and the exact error."""
    return list(messages) + [
        {"role": "assistant", "content": bad_output[:4000]},
        {
            "role": "user",
            "content": (
                "That response failed JSON-schema validation: " + error +
                "\nReturn ONLY corrected JSON that satisfies this schema:\n" +
                json.dumps(schema)[:4000]
            ),
        },
    ]
