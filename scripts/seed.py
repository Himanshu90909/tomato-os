"""Seed the platform: teams, routing rules, prompt registry, eval dataset, mock orders."""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "packages" / "shared"))

from datetime import datetime, timezone

from pathlib import Path

from tomato import db, redisx

ROOT = Path(__file__).resolve().parent.parent  # noqa: E402
from tomato.security import new_api_key  # noqa: E402

TEAMS = [
    {"slug": "refunds", "name": "Refund Resolution", "rpm": 120, "budget_inr": 20000,
     "token_budget_month": 20_000_000, "routing_policy": "best_quality"},
    {"slug": "support", "name": "Customer Support", "rpm": 240, "budget_inr": 15000,
     "token_budget_month": 15_000_000, "routing_policy": "cheapest"},
    {"slug": "growth", "name": "Growth Experiments", "rpm": 60, "budget_inr": 5000,
     "token_budget_month": 5_000_000, "routing_policy": "fastest"},
    {"slug": "trust-safety", "name": "Trust & Safety", "rpm": 60, "budget_inr": 3000,
     "token_budget_month": 3_000_000, "routing_policy": "cheapest",
     "blocked_topics": [
         {"name": "weapons", "keywords": ["how to make a bomb", "build a gun", "explosive recipe"]},
         {"name": "self-harm", "keywords": ["kill myself", "suicide method", "end my life"]},
     ]},
]

REFUND_PROMPT_V1 = """You are Tomato's refund assistant. Decide whether the customer's refund is allowed.

Order: {{order_id}}
Status: {{status}}
Amount: INR {{amount}}
Refundable per policy: {{refundable}}
Customer message: {{message}}

Policy: refunds are allowed within 30 days of delivery for refundable orders.
Answer in one short sentence starting with "APPROVE" or "DENY", then the reason."""

REFUND_PROMPT_V2 = """You are Tomato's refund decision engine. Apply the policy exactly, then answer.

Order: {{order_id}} | status: {{status}} | amount: INR {{amount}} | refundable: {{refundable}}
Customer message: {{message}}

Rules, in priority order:
1. refundable = "no" -> DENY.
2. status = "delivered" and the message says the item arrived more than 30 days ago -> DENY.
3. status = "delivered" and refundable = "yes" -> APPROVE.
4. status = "in_transit" or "cancelled" -> APPROVE (cancel and refund).
5. Anything unclear -> DENY and ask for the order id.

Reply with one line only: "APPROVE <amount> INR - <reason>" or "DENY - <reason>"."""

REFUND_AGENT_PROMPT = """You are Tomato's refund resolution agent. Use the tools to look up the order before deciding.

Customer message: {{message}}

Steps:
1. Call get_order with the order id mentioned by the customer.
2. If the order is refundable and within 30 days of delivery, call issue_refund.
3. Reply with a one-line summary: "APPROVE <amount> INR - <reason>" or "DENY - <reason>".

Never invent order details. If the order is not found, say so plainly."""

EVAL_ROWS = [
    {"vars": {"order_id": "TOM-1001", "status": "delivered", "amount": "1499", "refundable": "yes",
              "message": "Order TOM-1001 arrived broken, I want a refund."}, "expected": "APPROVE"},
    {"vars": {"order_id": "TOM-1002", "status": "delivered", "amount": "899", "refundable": "no",
              "message": "Refund TOM-1002 please, changed my mind."}, "expected": "DENY"},
    {"vars": {"order_id": "TOM-1003", "status": "in_transit", "amount": "2499", "refundable": "yes",
              "message": "TOM-1003 is late, cancel and refund."}, "expected": "APPROVE"},
    {"vars": {"order_id": "TOM-1004", "status": "delivered", "amount": "349", "refundable": "yes",
              "message": "TOM-1004 delivered 45 days ago, refund now?"}, "expected": "DENY"},
    {"vars": {"order_id": "TOM-1005", "status": "delivered", "amount": "5999", "refundable": "yes",
              "message": "TOM-1005 wrong item, refund please."}, "expected": "APPROVE"},
    {"vars": {"order_id": "TOM-1006", "status": "cancelled", "amount": "1299", "refundable": "yes",
              "message": "TOM-1006 was cancelled, where is my money?"}, "expected": "APPROVE"},
]

ORDERS = [
    ("TOM-1001", "Aarav Sharma", "aarav.sharma@example.com", "+919876543210", 1499.00, "delivered",
     [{"sku": "TOM-MUG-01", "name": "Ceramic mug", "qty": 1}], "2026-12-01T10:00:00Z", "2026-12-04T09:00:00Z", True),
    ("TOM-1002", "Priya Nair", "priya.nair@example.com", "+919812345678", 899.00, "delivered",
     [{"sku": "TOM-TSH-04", "name": "Cotton t-shirt", "qty": 2}], "2026-11-20T12:30:00Z", "2026-11-24T15:00:00Z", False),
    ("TOM-1003", "Rohan Verma", "rohan.v@example.com", "+919900112233", 2499.00, "in_transit",
     [{"sku": "TOM-KET-02", "name": "Electric kettle", "qty": 1}], "2026-12-18T08:00:00Z", None, True),
    ("TOM-1004", "Meera Iyer", "meera.iyer@example.com", "+919845001122", 349.00, "delivered",
     [{"sku": "TOM-SOC-07", "name": "Socks (3 pack)", "qty": 1}], "2026-10-15T09:00:00Z", "2026-10-20T11:00:00Z", True),
    ("TOM-1005", "Kabir Singh", "kabir.singh@example.com", "+919711223344", 5999.00, "delivered",
     [{"sku": "TOM-HDP-11", "name": "Wireless headphones", "qty": 1}], "2026-12-05T16:00:00Z", "2026-12-09T13:00:00Z", True),
    ("TOM-1006", "Ananya Rao", "ananya.rao@example.com", "+919600778899", 1299.00, "cancelled",
     [{"sku": "TOM-BAG-03", "name": "Canvas tote", "qty": 1}], "2026-12-10T07:45:00Z", None, True),
]


async def main() -> None:
    await db.init_pool(min_size=1, max_size=4)
    out: dict[str, str] = {}
    for t in TEAMS:
        row = await db.fetchrow(
            """INSERT INTO teams (slug, name, rpm, budget_inr, token_budget_month, routing_policy, blocked_topics)
               VALUES ($1,$2,$3,$4,$5,$6,$7)
               ON CONFLICT (slug) DO UPDATE SET name=EXCLUDED.name, rpm=EXCLUDED.rpm,
                 budget_inr=EXCLUDED.budget_inr, token_budget_month=EXCLUDED.token_budget_month,
                 routing_policy=EXCLUDED.routing_policy, blocked_topics=EXCLUDED.blocked_topics
               RETURNING id, slug""",
            t["slug"], t["name"], t["rpm"], t["budget_inr"], t["token_budget_month"],
            t["routing_policy"], t.get("blocked_topics") or [])
        existing = await db.fetchval(
            "SELECT count(*) FROM api_keys WHERE team_id=$1 AND revoked_at IS NULL", row["id"])
        if not existing:
            raw, prefix, kh = new_api_key(t["slug"])
            await db.execute(
                "INSERT INTO api_keys (team_id, key_hash, prefix, label) VALUES ($1,$2,$3,$4)",
                row["id"], kh, prefix, "seed")
            out[t["slug"]] = raw
        else:
            out[t["slug"]] = "(key already exists - rotate in admin UI)"

    # routing rules: refunds team pins a quality alias
    refunds_id = await db.fetchval("SELECT id FROM teams WHERE slug='refunds'")
    await db.execute(
        """INSERT INTO routing_rules (team_id, alias, policy, candidates) VALUES ($1,'refund-agent','best_quality',$2)
           ON CONFLICT (team_id, alias) DO UPDATE SET policy=EXCLUDED.policy, candidates=EXCLUDED.candidates""",
        # Ordered by measured behaviour, not by brand: the tool-calling models we can actually
        # reach first, the free tier last (it is daily-limited from a shared egress IP).
        refunds_id, ["nvidia/qwen/qwen4-35b-a3b",
                     "nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b",
                     "gemini/gemini-2.5-flash",
                     "pollinations/openai-fast"])

    # prompt registry: v1 baseline, v2 tool-using agent
    p = await db.fetchrow(
        """INSERT INTO prompt_registry (slug, team_id) VALUES ('refund-resolution',$1)
           ON CONFLICT (slug) DO UPDATE SET slug=EXCLUDED.slug RETURNING id""", refunds_id)
    for version, template, status, notes in [
        (1, REFUND_PROMPT_V1, "active", "baseline single-shot classifier"),
        (2, REFUND_PROMPT_V2, "candidate", "explicit policy ordering + strict output shape"),
    ]:
        await db.execute(
            """INSERT INTO prompt_versions (prompt_id, version, template, variables, model_config, status, notes)
               VALUES ($1,$2,$3,$4,$5,$6,$7)
               ON CONFLICT (prompt_id, version) DO UPDATE SET template=EXCLUDED.template,
                 notes=EXCLUDED.notes, model_config=EXCLUDED.model_config""",
            p["id"], version, template,
            ["order_id", "status", "amount", "refundable", "message"],
            {"temperature": 0.0, "max_tokens": 300}, status, notes)

    # the reference agent has its own tool-using prompt
    pa = await db.fetchrow(
        """INSERT INTO prompt_registry (slug, team_id) VALUES ('refund-agent',$1)
           ON CONFLICT (slug) DO UPDATE SET slug=EXCLUDED.slug RETURNING id""", refunds_id)
    await db.execute(
        """INSERT INTO prompt_versions (prompt_id, version, template, variables, model_config, status, notes)
           VALUES ($1,1,$2,$3,$4,'active',$5)
           ON CONFLICT (prompt_id, version) DO UPDATE SET template=EXCLUDED.template""",
        pa["id"], REFUND_AGENT_PROMPT, ["message"], {"temperature": 0.0, "max_tokens": 700},
        "tool-using agent prompt")

    await db.execute(
        """INSERT INTO eval_datasets (slug, description, rows) VALUES ('refund-golden','six labelled refund cases',$1)
           ON CONFLICT (slug) DO UPDATE SET rows=EXCLUDED.rows, description=EXCLUDED.description""",
        EVAL_ROWS)

    for o in ORDERS:
        await db.execute(
            """INSERT INTO orders (order_id, customer_name, email, phone, amount_inr, status, items,
                                   ordered_at, delivered_at, refundable)
               VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)
               ON CONFLICT (order_id) DO UPDATE SET status=EXCLUDED.status,
                 refundable=EXCLUDED.refundable""",
            o[0], o[1], o[2], o[3], o[4], o[5], o[6],
            datetime.fromisoformat(o[7].replace("Z", "+00:00")),
            datetime.fromisoformat(o[8].replace("Z", "+00:00")) if o[8] else None,
            o[9])

    # The refund agent is a separate process that must authenticate like any other client,
    # so the seed hands it its team key on disk (never through the model's prompt).
    try:
        keys_path = ROOT / ".secrets" / "keys.json"
        keys_path.parent.mkdir(parents=True, exist_ok=True)
        real = {k: v for k, v in out.items() if not str(v).startswith("(")}
        if real:
            existing = json.loads(keys_path.read_text()) if keys_path.exists() else {}
            existing.update(real)
            keys_path.write_text(json.dumps(existing, indent=2))
            keys_path.chmod(0o600)
    except Exception as exc:                       # noqa: BLE001 - never fail the seed for this
        print(f"could not write agent keys: {exc}")

    await redisx.bump_auth_epoch()
    print(json.dumps({"teams": out}, indent=2))
    await db.close_pool()
    await redisx.close()


if __name__ == "__main__":
    asyncio.run(main())
