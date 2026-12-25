from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any


@dataclass
class TeamConfig:
    team_id: str
    slug: str
    name: str
    rpm: int
    budget_inr: float
    token_budget_month: int
    blocked_topics: list[dict[str, Any]] = field(default_factory=list)
    routing_policy: str = "cheapest"
    cache_enabled: bool = True
    cache_threshold: float = 0.92
    cache_ttl_seconds: int = 3600
    pii_redaction: bool = True
    shadow_model: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    org_id: str | None = None

    @classmethod
    def from_row(cls, row: Any) -> "TeamConfig":
        d = dict(row)
        return cls(
            team_id=str(d["id"]),
            slug=d["slug"],
            name=d["name"],
            rpm=int(d["rpm"]),
            budget_inr=float(d["budget_inr"]),
            token_budget_month=int(d["token_budget_month"]),
            blocked_topics=d.get("blocked_topics") or [],
            routing_policy=d.get("routing_policy") or "cheapest",
            cache_enabled=bool(d.get("cache_enabled", True)),
            cache_threshold=float(d.get("cache_threshold", 0.92)),
            cache_ttl_seconds=int(d.get("cache_ttl_seconds", 3600)),
            pii_redaction=bool(d.get("pii_redaction", True)),
            shadow_model=d.get("shadow_model"),
            metadata=d.get("metadata") or {},
            org_id=str(d["org_id"]) if d.get("org_id") else None,
        )


@dataclass
class KeyContext:
    key_id: str
    team: TeamConfig
    rpm: int
    prefix: str

    def to_json(self) -> dict[str, Any]:
        t = self.team
        return {
            "key_id": self.key_id,
            "prefix": self.prefix,
            "rpm": self.rpm,
            "team": {
                "team_id": t.team_id, "slug": t.slug, "name": t.name, "rpm": t.rpm,
                "budget_inr": t.budget_inr, "token_budget_month": t.token_budget_month,
                "blocked_topics": t.blocked_topics, "routing_policy": t.routing_policy,
                "cache_enabled": t.cache_enabled, "cache_threshold": t.cache_threshold,
                "cache_ttl_seconds": t.cache_ttl_seconds, "pii_redaction": t.pii_redaction,
                "shadow_model": t.shadow_model, "metadata": t.metadata, "org_id": t.org_id,
            },
        }

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> "KeyContext":
        t = d["team"]
        team = TeamConfig(
            team_id=t["team_id"], slug=t["slug"], name=t["name"], rpm=t["rpm"],
            budget_inr=t["budget_inr"], token_budget_month=t["token_budget_month"],
            blocked_topics=t.get("blocked_topics") or [],
            routing_policy=t.get("routing_policy", "cheapest"),
            cache_enabled=t.get("cache_enabled", True),
            cache_threshold=t.get("cache_threshold", 0.92),
            cache_ttl_seconds=t.get("cache_ttl_seconds", 3600),
            pii_redaction=t.get("pii_redaction", True),
            shadow_model=t.get("shadow_model"), metadata=t.get("metadata") or {},
            org_id=t.get("org_id"),
        )
        return cls(key_id=d["key_id"], team=team, rpm=d["rpm"], prefix=d.get("prefix", ""))


@dataclass
class Attempt:
    provider: str
    model: str
    status: str            # ok | error | timeout | breaker_open | skipped
    error: str | None = None
    latency_ms: int = 0
    retry_after: float | None = None

    def to_json(self) -> dict[str, Any]:
        return {"provider": self.provider, "model": self.model, "status": self.status,
                "error": self.error, "latency_ms": self.latency_ms,
                "retry_after": self.retry_after}


@dataclass
class TraceRecord:
    request_id: str
    ts: float
    team_id: str | None = None
    team_slug: str | None = None
    key_id: str | None = None
    model_requested: str | None = None
    model_used: str | None = None
    provider: str | None = None
    route_policy: str | None = None
    status_code: int = 200
    error_code: str | None = None
    latency_ms: int = 0
    ttft_ms: int | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cost_inr: float = 0.0
    cache_hit: bool = False
    fallback_count: int = 0
    fallback_from: str | None = None
    attempts: list[Attempt] = field(default_factory=list)
    guardrail: dict[str, Any] = field(default_factory=dict)
    stream: bool = False
    tool_calls: int = 0
    shadow: dict[str, Any] | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id, "ts": self.ts, "team_id": self.team_id,
            "team_slug": self.team_slug, "key_id": self.key_id,
            "model_requested": self.model_requested, "model_used": self.model_used,
            "provider": self.provider, "route_policy": self.route_policy,
            "status_code": self.status_code, "error_code": self.error_code,
            "latency_ms": self.latency_ms, "ttft_ms": self.ttft_ms,
            "prompt_tokens": self.prompt_tokens, "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens, "cost_inr": round(self.cost_inr, 6),
            "cache_hit": self.cache_hit, "fallback_count": self.fallback_count,
            "fallback_from": self.fallback_from,
            "attempts": [a.to_json() for a in self.attempts],
            "guardrail": self.guardrail, "stream": self.stream,
            "tool_calls": self.tool_calls, "shadow": self.shadow,
        }


def now() -> float:
    return time.time()
