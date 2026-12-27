"""Central configuration + provider catalog.

Money is tracked in INR everywhere (the brief's budget unit). Provider list prices are
USD per 1M tokens; we convert with USD_TO_INR at import time. Every price row records
its source so the README/dashboard can be honest about chargeback estimates vs list price.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any


def _env(name: str, default: str | None = None) -> str | None:
    v = os.getenv(name)
    return v if v not in (None, "") else default


def _envf(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)) or default)
    except ValueError:
        return default


def _envi(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)) or default)
    except ValueError:
        return default


USD_TO_INR = _envf("USD_TO_INR", 88.0)


def inr_per_1k(usd_per_1m: float) -> float:
    """USD per 1M tokens -> INR per 1k tokens."""
    return round(usd_per_1m * USD_TO_INR / 1000.0, 6)


@dataclass(frozen=True)
class ModelSpec:
    provider: str
    model: str                     # provider-native model id
    cost_in_inr: float             # per 1k input tokens
    cost_out_inr: float            # per 1k output tokens
    quality: float                 # 0..1 static prior, replaced by eval scores when available
    context: int = 128_000
    supports_tools: bool = True
    supports_stream: bool = True
    price_source: str = "list"     # list | chargeback_estimate | free_tier
    notes: str = ""
    reasoning: bool = False        # bills thinking tokens as output; poor fit for short answers

    @property
    def key(self) -> str:
        return f"{self.provider}/{self.model}"


@dataclass(frozen=True)
class ProviderSpec:
    name: str
    adapter: str                   # openai_compat | anthropic | mock
    base_url: str
    api_key_env: str | None
    models: tuple[ModelSpec, ...]
    timeout_seconds: float = 30.0
    requires_key: bool = True

    def model(self, name: str) -> ModelSpec | None:
        for m in self.models:
            if m.model == name:
                return m
        return None


def _build_catalog() -> dict[str, ProviderSpec]:
    g = lambda m, ci, co, q, ctx=1_000_000, src="list", notes="": ModelSpec(
        "gemini", m, inr_per_1k(ci), inr_per_1k(co), q, ctx, True, True, src, notes)

    gemini = ProviderSpec(
        name="gemini",
        adapter="openai_compat",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        api_key_env="GEMINI_API_KEY",
        models=(
            g("gemini-3.5-flash-lite", 0.10, 0.40, 0.62, src="assumed_tier",
              notes="lite tier; list price for this model is not published, priced as the flash-lite tier"),
            g("gemini-2.5-flash", 0.30, 2.50, 0.80, notes="verified live; non-reasoning default"),
            g("gemini-3-flash-preview", 0.30, 2.50, 0.86, src="assumed_tier",
              notes="reasoning model: thinking tokens bill as output and consume max_tokens"),
            g("gemini-3.1-pro-preview", 1.25, 10.00, 0.94, src="assumed_tier",
              notes="pro tier; free-tier keys usually get 429 here, which the router treats as a fallback"),
        ),
        timeout_seconds=_envf("GEMINI_TIMEOUT_SECONDS", 40.0),
    )

    poll = ProviderSpec(
        name="pollinations",
        adapter="openai_compat",
        base_url="https://text.pollinations.ai/openai",
        api_key_env="POLLINATIONS_API_KEY",
        requires_key=False,
        models=(
            ModelSpec("pollinations", "openai-fast", inr_per_1k(0.15), inr_per_1k(0.60), 0.78,
                      128_000, True, True, "chargeback_estimate",
                      "Azure-hosted GPT-6 Luna via Pollinations; anonymous tier, chargeback at gpt-4o-mini list"),
        ),
        timeout_seconds=_envf("POLLINATIONS_TIMEOUT_SECONDS", 45.0),
    )

    openai = ProviderSpec(
        name="openai", adapter="openai_compat", base_url="https://api.openai.com/v1",
        api_key_env="OPENAI_API_KEY",
        models=(
            ModelSpec("openai", "gpt-4o-mini", inr_per_1k(0.15), inr_per_1k(0.60), 0.80),
            ModelSpec("openai", "gpt-4.1-mini", inr_per_1k(0.40), inr_per_1k(1.60), 0.85),
        ),
        timeout_seconds=_envf("OPENAI_TIMEOUT_SECONDS", 30.0),
    )

    groq = ProviderSpec(
        name="groq", adapter="openai_compat", base_url="https://api.groq.com/openai/v1",
        api_key_env=_env("GROQ_KEY_ENV", "GROQ_API_KEY"),
        models=(
            # Model ids below were checked against GET /openai/v1/models with a live key and exercised with a
            # real chat call. Groq retires models often: re-verify with scripts/verify_providers.py.
            ModelSpec("groq", "openai/gpt-oss-20b", inr_per_1k(0.10), inr_per_1k(0.50), 0.74, 131_072, True, True,
                      "assumed_tier", "verified live; reasoning model, needs max_tokens headroom"),
            ModelSpec("groq", "openai/gpt-oss-120b", inr_per_1k(0.15), inr_per_1k(0.60), 0.85, 131_072, True, True,
                      "assumed_tier", "listed live"),
        ),
        timeout_seconds=_envf("GROQ_TIMEOUT_SECONDS", 20.0),
    )

    nvidia = ProviderSpec(
        name="nvidia",
        adapter="openai_compat",
        base_url=_env("NVIDIA_BASE_URL", "https://integrate.api.nvidia.com/v1"),
        api_key_env="NVIDIA_API_KEY",
        models=(
            # Seed only: the full list is discovered at runtime from GET /models
            # (see packages/shared/tomato/discovery.py). Prices below are our estimates;
            # NVIDIA's catalogue price per token is not published for every hosted model.
            ModelSpec("nvidia", "nvidia/nemotron-3.5-lightning-30b-a3b", inr_per_1k(0.10),
                      inr_per_1k(0.40), 0.78, 128_000, True, True, "estimated_default",
                      "fast Nemotron tier; price estimated"),
            ModelSpec("nvidia", "nvidia/nemotron-3.5-super-vl-120b-a12b", inr_per_1k(0.30),
                      inr_per_1k(1.20), 0.90, 128_000, True, True, "estimated_default",
                      "large reasoning/VL tier; price estimated"),
            ModelSpec("nvidia", "qwen/qwen4-35b-a3b", inr_per_1k(0.20), inr_per_1k(0.80),
                      0.84, 128_000, True, True, "estimated_default", "price estimated"),
            ModelSpec("nvidia", "z-ai/glm-5.3-flash", inr_per_1k(0.12), inr_per_1k(0.50),
                      0.80, 128_000, True, True, "estimated_default", "price estimated"),
        ),
        timeout_seconds=_envf("NVIDIA_TIMEOUT_SECONDS", 60.0),
    )

    anthropic = ProviderSpec(
        name="anthropic", adapter="anthropic", base_url="https://api.anthropic.com/v1",
        api_key_env="ANTHROPIC_API_KEY",
        models=(
            ModelSpec("anthropic", "claude-3-5-haiku-latest", inr_per_1k(0.80), inr_per_1k(4.00), 0.83),
            ModelSpec("anthropic", "claude-sonnet-4-20250514", inr_per_1k(3.00), inr_per_1k(15.00), 0.95),
        ),
        timeout_seconds=_envf("ANTHROPIC_TIMEOUT_SECONDS", 45.0),
    )

    mock = ProviderSpec(
        name="mock", adapter="mock", base_url="", api_key_env=None, requires_key=False,
        models=(
            ModelSpec("mock", "mock-echo", 0.0, 0.0, 0.1, 8_192, True, True, "free_tier",
                      "deterministic in-process provider; only for load tests and offline tests"),
        ),
        timeout_seconds=1.0,
    )
    return {p.name: p for p in (gemini, poll, openai, groq, nvidia, anthropic, mock)}


PROVIDER_CATALOG: dict[str, ProviderSpec] = _build_catalog()


def _org_provider_names() -> set[str]:
    """Providers for which the *current request's org* has its own credential (see tomato.orgcreds)."""
    try:
        from .providers import ORG_CREDS
        return set(ORG_CREDS.get())
    except Exception:
        return set()


@dataclass
class Settings:
    database_url: str = field(default_factory=lambda: _env(
        "DATABASE_URL", "postgresql://tomato:tomato@127.0.0.1:5432/tomato") or "")
    redis_url: str = field(default_factory=lambda: _env("REDIS_URL", "redis://127.0.0.1:6379/0") or "")
    gateway_port: int = field(default_factory=lambda: _envi("GATEWAY_PORT", 8080))
    control_port: int = field(default_factory=lambda: _envi("CONTROL_PORT", 8081))
    worker_port: int = field(default_factory=lambda: _envi("WORKER_PORT", 8082))
    agent_port: int = field(default_factory=lambda: _envi("AGENT_PORT", 8083))
    control_url: str = field(default_factory=lambda: _env("CONTROL_URL", "http://127.0.0.1:8081") or "")
    gateway_url: str = field(default_factory=lambda: _env("GATEWAY_URL", "http://127.0.0.1:8080") or "")
    eval_hooks: bool = field(default_factory=lambda: _env("TOMATO_EVAL_HOOKS", "0") == "1")
    # The lite profile is the single-container demo instance: its dashboard is meant to be
    # shown, so read-only dashboard data is public there unless explicitly switched off.
    # redis  = gateway -> stream -> trace worker -> Postgres (multi-service deployments)
    # inline = gateway writes traces itself (single-container / lite deployments)
    trace_mode: str = field(default_factory=lambda: _env(
        "TOMATO_TRACE_MODE", "inline" if _env("TOMATO_LITE", "0") == "1" else "redis"))
    console_public: bool = field(default_factory=lambda: _env(
        "TOMATO_CONSOLE_PUBLIC", "1" if _env("TOMATO_LITE", "0") == "1" else "0") == "1")
    mock_provider: bool = field(default_factory=lambda: _env("TOMATO_MOCK_PROVIDER", "0") == "1")
    breaker_threshold: int = field(default_factory=lambda: _envi("BREAKER_FAILURE_THRESHOLD", 5))
    breaker_window: int = field(default_factory=lambda: _envi("BREAKER_WINDOW_SECONDS", 60))
    breaker_cooldown: int = field(default_factory=lambda: _envi("BREAKER_COOLDOWN_SECONDS", 15))
    provider_max_attempts: int = field(default_factory=lambda: _envi("PROVIDER_MAX_ATTEMPTS", 2))
    chaos_affects_breaker: bool = field(default_factory=lambda: _env("CHAOS_AFFECTS_BREAKER", "0") == "1")
    trace_stream: str = "tomato:traces"
    trace_group: str = "tracers"
    shadow_stream: str = "tomato:shadow"
    log_level: str = field(default_factory=lambda: _env("LOG_LEVEL", "INFO") or "INFO")

    @staticmethod
    def key_for(spec: ProviderSpec) -> str | None:
        """Env key for a provider, honouring documented aliases.

        A key issued by NVIDIA's OpenAI-compatible endpoint is often stored as
        OPENAI_API_KEY, so the NVIDIA provider accepts either name.
        """
        aliases = {"nvidia": ("NVIDIA_API_KEY", "OPENAI_API_KEY")}.get(spec.name, (spec.api_key_env,))
        for name in aliases:
            if name and _env(name):
                return _env(name)
        return None

    def providers(self) -> list[ProviderSpec]:
        """Providers usable in this deployment (key present, or keyless)."""
        out = []
        for p in PROVIDER_CATALOG.values():
            if p.name == "mock" and not self.mock_provider:
                continue
            if p.requires_key:
                if not self.key_for(p) and p.name not in _org_provider_names():
                    continue
            out.append(p)
        return out

    def provider(self, name: str) -> ProviderSpec | None:
        for p in self.providers():
            if p.name == name:
                return p
        return None

    def model_specs(self) -> list[ModelSpec]:
        return [m for p in self.providers() for m in p.models]

    def find_model(self, provider: str, model: str) -> ModelSpec | None:
        p = self.provider(provider)
        return p.model(model) if p else None

    def resolve_any_model(self, name: str) -> ModelSpec | None:
        """Find a model by bare name across providers ('gemini-2.5-flash')."""
        for m in self.model_specs():
            if m.model == name:
                return m
        return None


settings = Settings()
