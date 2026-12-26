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


def worst_case_inr_per_1k() -> float:
    """Upper bound on cost per 1k tokens across the configured catalog.

    Budget holds are taken before the route is chosen, so the hold uses the most expensive
    configured model. Reconciliation replaces it with the real, selected-model cost.
    """
    from .config import settings
    catalog = settings.providers() if callable(getattr(settings, "providers", None)) else settings.providers
    worst = 0.0
    for spec in catalog:
        for m in spec.models:
            worst = max(worst, float(m.cost_in_inr) + float(m.cost_out_inr))
    return worst or 1.0
