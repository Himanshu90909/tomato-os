from __future__ import annotations

from .config import ModelSpec


def cost_inr(spec: ModelSpec | None, prompt_tokens: int, completion_tokens: int) -> float:
    if spec is None:
        return 0.0
    return round(
        (prompt_tokens / 1000.0) * spec.cost_in_inr + (completion_tokens / 1000.0) * spec.cost_out_inr,
        6,
    )


def estimate_tokens(text: str) -> int:
    """Cheap pre-flight estimate (chars/4). Real counts always come from the provider."""
    if not text:
        return 0
    return max(1, len(text) // 4)


def messages_text(messages: list[dict]) -> str:
    parts: list[str] = []
    for m in messages or []:
        c = m.get("content")
        if isinstance(c, str):
            parts.append(c)
        elif isinstance(c, list):
            for p in c:
                if isinstance(p, dict) and isinstance(p.get("text"), str):
                    parts.append(p["text"])
    return "\n".join(parts)
