# Tomato AI Platform — How this makes money

Written as the CEO, from the actual product that is live today, not from a wish list.
Every claim below maps to something in this repository.

## 1. What we are selling

We are the **control plane for LLM spend inside a large engineering org**. Not a model,
not a chatbot. The customer is a company with 40+ product teams where every team is
buying its own OpenAI/Gemini key, nobody knows the monthly total until finance asks, and
a provider outage quietly breaks six products at once.

Tomato sits between those teams and the providers and sells four things they cannot get
from a raw key:

| What they buy | Where it lives in this repo |
|---|---|
| One API for every provider, OpenAI-compatible | `services/gateway/main.py`, `packages/shared/tomato/providers.py` |
| No outages when a provider degrades | `router.py` (cheapest/fastest/best-quality, fallback, breakers, deadlines) |
| A hard INR ceiling per team | `limits.py` (atomic reservations, ledger in `traces`) |
| Proof of what was spent and why | `trace-worker`, `/api/metrics/*`, traces with provider, tokens, INR |

The refund agent (`services/refund-agent/`) is not the product. It is the demo that proves
the gateway can run a real business workflow with money-moving tools and a human approval
gate. It closes enterprise deals; it is not what we bill for.

## 2. Pricing (what the invoice looks like)

Three lines, in this order. Never a single "contact us" number.

1. **Platform fee, per team per month** — ₹4,000 for a team, ₹1,50,000 for a 40-team org.
   This is the SaaS. It pays for routing, budget enforcement, traces, guardrails, SSO,
   support. Charged whether or not they send traffic, which is what makes revenue
   predictable.
2. **Gateway fee on inference** — 6% of the provider spend that flows through us, with a
   floor and a cap. The floor stops a tiny team from costing us support time; the cap stops
   the fee from ever exceeding what the customer would pay to build this themselves.
3. **Enterprise add-ons** — data residency, custom provider bring-your-own-contract,
   on-prem/VPC deployment, audit export, SLA 99.9%. Sold as a separate line at 2-3x the
   platform fee. This is where the margin actually is.

Why a percentage instead of per-token markup: customers compare us to their raw bill. A
transparent 6% on a number they already trust is an easy signature. A hidden markup on
tokens gets found in month two and kills the renewal.

## 3. Unit economics (the reason this is a business and not a project)

- Cost to serve one request is a Postgres insert, a Redis round trip and a few hundred
  microseconds of Python. Measured gateway overhead is the number to defend: the target in
  this repo is p95 < 50 ms excluding provider time.
- A 40-team org doing 3 crore tokens/day at ₹0.06/1k is roughly ₹54,000/day of inference.
  6% of that is ₹3,240/day, or about ₹1 lakh/month, on top of the platform fee. Our
  marginal cost for that traffic is one small Postgres instance plus Redis.
- The expensive part is **not** compute, it is onboarding: getting a team's keys, budgets
  and policies right. That is why the admin console and the eval hooks matter — they make
  onboarding a self-serve 20-minute job instead of a two-week integration project.

## 4. How we win the deal

- **Land**: a free 30-day "shadow mode". They point one product team's traffic at us with
  `model: "auto"` and we show them, from their own traces, what they would have saved by
  routing cheap requests to a cheaper model and what they lost to provider outages. The
  `/api/shadow/report` endpoint exists exactly for this.
- **Prove**: the reliability report. Every fallback, every breaker open, every 429 is a row
  in their dashboard. Ops teams buy evidence, not promises.
- **Expand**: once budgets are enforced per team, the CFO asks for it org-wide. That is the
  upsell, and it comes from finance, not from us.
- **Defend**: the longer they run, the more their traces, prompt versions and eval history
  live with us. That data is the moat; a competitor can copy the gateway, not the history.

## 5. What we deliberately do not do

- Do not train or host models. Zero model risk, zero GPU capex.
- Do not sell "AI features" to end users. Our buyer is an infrastructure owner with a
  budget line, not a marketing team.
- Do not compete on price per token. We compete on the invoice being explainable and the
  pager not going off.

## 6. The next three things that must be true before this earns a rupee

1. **A real provider key on the live instance.** Today inference returns 502 because the
   free tier is exhausted. Nothing else matters until a paying provider answers.
2. **Traces persisting on the live instance.** The trace worker is not in the lite
   profile, so the dashboard a customer would judge us on is empty. Fixing this is the
   single highest-value engineering task in `docs/IMPLEMENTATION_PLAN.md`.
3. **A one-page security answer**: keys hashed, PII redacted before egress, provider
   secrets server-side, no raw prompt in logs. Enterprise procurement asks this in the
   first call. `docs/PROJECT_AUDIT.md` §4 already lists what we can and cannot claim.
