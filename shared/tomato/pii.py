"""PII detection and redaction.

Runs on the hot path *before* anything leaves the gateway, and again on everything we
persist (traces, logs, eval rows). Aadhaar candidates are checksum-validated with
Verhoeff so we do not mangle ordinary 12-digit numbers, and Devanagari digits are
normalised first so Hindi-language text is covered too.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

DEVA_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")

_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_PHONE_IN = re.compile(r"(?<![\d])(?:\+?91[\-\s]?)?[6-9]\d{9}(?![\d])")
_PHONE_INTL = re.compile(r"(?<![\d])\+\d{1,3}[\-\s]?\d{6,14}(?![\d])")
_AADHAAR = re.compile(r"(?<![\d])\d{4}[\s\-]?\d{4}[\s\-]?\d{4}(?![\d])")
_PAN = re.compile(r"(?<![A-Z0-9])[A-Z]{5}\d{4}[A-Z](?![A-Z0-9])")
_CARD = re.compile(r"(?<![\d])(?:\d[ \-]?){13,19}(?![\d])")
_AADHAAR_CTX = re.compile(r"(?:aadhaar|aadhar|आधार|uidai|uid)", re.IGNORECASE)
_UPI = re.compile(r"(?<![\w.\-])[a-zA-Z0-9.\-_]{2,}@(?:okaxis|oksbi|okhdfcbank|okicici|paytm|ybl|upi|apl)\b")

# Verhoeff tables (Aadhaar's 12th digit is a Verhoeff check digit)
_D = [
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 2, 3, 4, 0, 6, 7, 8, 9, 5],
    [2, 3, 4, 0, 1, 7, 8, 9, 5, 6], [3, 4, 0, 1, 2, 8, 9, 5, 6, 7],
    [4, 0, 1, 2, 3, 9, 5, 6, 7, 8], [5, 9, 8, 7, 6, 0, 4, 3, 2, 1],
    [6, 5, 9, 8, 7, 1, 0, 4, 3, 2], [7, 6, 5, 9, 8, 2, 1, 0, 4, 3],
    [8, 7, 6, 5, 9, 3, 2, 1, 0, 4], [9, 8, 7, 6, 5, 4, 3, 2, 1, 0],
]
_P = [
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 5, 7, 6, 2, 8, 3, 0, 9, 4],
    [5, 8, 0, 3, 7, 9, 6, 1, 4, 2], [8, 9, 1, 6, 0, 4, 3, 5, 2, 7],
    [9, 4, 5, 3, 1, 2, 6, 8, 7, 0], [4, 2, 8, 6, 5, 7, 3, 9, 0, 1],
    [2, 7, 9, 3, 8, 0, 6, 4, 1, 5], [7, 0, 4, 6, 9, 1, 3, 2, 5, 8],
]


def verhoeff_valid(number: str) -> bool:
    digits = [int(c) for c in number if c.isdigit()]
    if len(digits) != 12:
        return False
    c = 0
    for i, item in enumerate(reversed(digits)):
        c = _D[c][_P[i % 8][item]]
    return c == 0


def luhn_valid(number: str) -> bool:
    digits = [int(c) for c in number if c.isdigit()]
    if len(digits) < 13:
        return False
    total, parity = 0, len(digits) % 2
    for i, d in enumerate(digits):
        if i % 2 == parity:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


@dataclass
class Redaction:
    text: str
    findings: dict[str, int] = field(default_factory=dict)
    mapping: dict[str, str] = field(default_factory=dict)   # token -> original (never persisted)
    reversible: bool = False

    @property
    def count(self) -> int:
        return sum(self.findings.values())


TOKENS = {
    "email": "[EMAIL_REDACTED]",
    "phone": "[PHONE_REDACTED]",
    "aadhaar": "[AADHAAR_REDACTED]",
    "pan": "[PAN_REDACTED]",
    "card": "[CARD_REDACTED]",
    "upi": "[UPI_REDACTED]",
}


def _sub(pattern: re.Pattern, kind: str, text: str, red: Redaction, validator=None) -> str:
    def repl(m: re.Match) -> str:
        value = m.group(0)
        if validator and not validator(value):
            return value
        red.findings[kind] = red.findings.get(kind, 0) + 1
        token = (f"[{kind.upper()}_REDACTED#{red.findings[kind]}]" if red.reversible
                 else TOKENS[kind])
        red.mapping[token] = value
        return token
    return pattern.sub(repl, text)


def redact(text: str, reversible: bool = False) -> Redaction:
    """Detect and mask PII. Order matters: email before phone, card before aadhaar."""
    if not text:
        return Redaction(text="")
    normalised = text.translate(DEVA_DIGITS)
    red = Redaction(text=normalised, reversible=reversible)
    out = _sub(_EMAIL, "email", normalised, red)
    out = _sub(_UPI, "upi", out, red)
    out = _sub(_CARD, "card", out, red, luhn_valid)
    out = _sub(_AADHAAR, "aadhaar", out, red, verhoeff_valid)
    out = _sub(_PHONE_INTL, "phone", out, red)
    out = _sub(_PHONE_IN, "phone", out, red)
    out = _sub(_PAN, "pan", out, red)
    # context pass: a 12-digit number mentioned next to "aadhaar"/"आधार" is PII even if the
    # checksum is wrong (typos and made-up numbers still deserve masking).
    if _AADHAAR_CTX.search(normalised):
        def ctx_repl(m: re.Match) -> str:
            if not m.group(0).isdigit() and "REDACTED" in m.group(0):
                return m.group(0)
            red.findings["aadhaar"] = red.findings.get("aadhaar", 0) + 1
            token = (f"[AADHAAR_REDACTED#{red.findings['aadhaar']}]" if red.reversible
                     else TOKENS["aadhaar"])
            red.mapping[token] = m.group(0)
            return token
        out = _AADHAAR.sub(ctx_repl, out)
    red.text = out
    if not reversible:
        red.mapping = {}
    return red


def restore(text: str, mapping: dict[str, str]) -> str:
    for token, original in (mapping or {}).items():
        text = text.replace(token, original)
    return text


def redact_messages(messages: list[dict], reversible: bool = False) -> tuple[list[dict], dict[str, int], dict[str, str]]:
    """Redact every string field of every message (content + tool args/results)."""
    findings: dict[str, int] = {}
    mapping: dict[str, str] = {}

    def walk(value: Any) -> Any:
        nonlocal findings, mapping
        if isinstance(value, str):
            r = redact(value, reversible=reversible)
            for k, v in r.findings.items():
                findings[k] = findings.get(k, 0) + v
            mapping.update(r.mapping)
            return r.text
        if isinstance(value, list):
            return [walk(v) for v in value]
        if isinstance(value, dict):
            return {k: walk(v) for k, v in value.items()}
        return value

    return walk(messages), findings, mapping


def redact_obj(value: Any) -> Any:
    """Redact PII inside an arbitrary JSON-serialisable object (used for trace/log payloads)."""
    if isinstance(value, str):
        return redact(value).text
    if isinstance(value, list):
        return [redact_obj(v) for v in value]
    if isinstance(value, dict):
        return {k: redact_obj(v) for k, v in value.items()}
    return value
