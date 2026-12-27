"""M8: the refund agent's seven tools, tested against a real database.

The rules that matter are authorization, idempotency and the human gate. Each test drives
the tool functions directly (the same functions the model calls) so a prompt change cannot
make them pass or fail.
"""
from __future__ import annotations

import importlib.util
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tomato import db

AGENT_PATH = Path(__file__).resolve().parents[2] / "services" / "refund-agent" / "main.py"


@pytest.fixture(scope="module")
def agent():
    spec = importlib.util.spec_from_file_location("refund_agent_main", AGENT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


async def _order(order_id: str, *, amount: float = 1200.0, status: str = "delivered",
                 days_ago: int = 3, refundable: bool = True, customer_id: str | None = None) -> str:
    delivered = datetime.now(timezone.utc) - timedelta(days=days_ago)
    cid = customer_id or f"CUS-{uuid.uuid4().hex[:6]}"
    await db.execute("INSERT INTO customers (customer_id, name) VALUES ($1,$2) ON CONFLICT DO NOTHING",
                     cid, "Test Customer")
    await db.execute(
        """INSERT INTO orders (order_id, customer_id, customer_name, amount_inr, status, items,
                               ordered_at, delivered_at, refundable)
           VALUES ($1,$2,'Test Customer',$3,$4,'[]'::jsonb, now(), $5, $6)""",
        order_id, cid, amount, status, delivered, refundable)
    return cid


@pytest.fixture(autouse=True)
async def clean_refunds():
    await db.execute("DELETE FROM refund_actions WHERE order_id LIKE 'TOM-T%'")
    await db.execute("DELETE FROM refund_approvals WHERE order_id LIKE 'TOM-T%'")
    await db.execute("DELETE FROM orders WHERE order_id LIKE 'TOM-T%'")
    yield


async def test_get_customer_confirms_ownership(agent):
    cid = await _order("TOM-T1001")
    out = await agent.tool_get_customer({"order_id": "TOM-T1001"})
    assert out["customer_id"] == cid
    assert out["orders"] >= 1
    assert "email" not in out and "phone" not in out, "contact data must not reach the model"


async def test_eligibility_denies_outside_the_window(agent):
    await _order("TOM-T1002", days_ago=45)
    out = await agent.tool_check_eligibility({"order_id": "TOM-T1002"})
    assert out["eligible"] is False
    assert any("exceeds the 30 day window" in r for r in out["reasons"])


async def test_eligibility_denies_non_refundable_and_over_amount(agent):
    await _order("TOM-T1003", refundable=False)
    out = await agent.tool_check_eligibility({"order_id": "TOM-T1003"})
    assert out["eligible"] is False
    await _order("TOM-T1004", amount=500)
    over = await agent.tool_check_eligibility({"order_id": "TOM-T1004", "amount_inr": 900})
    assert over["eligible"] is False
    assert any("exceeds the order total" in r for r in over["reasons"])


async def test_small_refund_executes_and_is_idempotent(agent):
    await _order("TOM-T1005", amount=900)
    first = await agent.tool_execute_refund(
        {"order_id": "TOM-T1005", "amount_inr": 900, "idempotency_key": "k-1005"}, "trace-1")
    assert first["executed"] is True
    second = await agent.tool_execute_refund(
        {"order_id": "TOM-T1005", "amount_inr": 900, "idempotency_key": "k-1005"}, "trace-1")
    assert second["executed"] is False
    assert second["decision"] == "DUPLICATE"
    assert second["refund_id"] == first["refund_id"]
    paid = await db.fetchval(
        "SELECT count(*) FROM refund_actions WHERE order_id='TOM-T1005' AND decision='APPROVED'")
    assert paid == 1, "a retried execute must not pay twice"


async def test_large_refund_requires_a_human_approval(agent):
    await _order("TOM-T1006", amount=9000)
    blocked = await agent.tool_execute_refund({"order_id": "TOM-T1006", "amount_inr": 9000}, "trace-2")
    assert blocked["executed"] is False
    assert blocked["decision"] == "APPROVAL_REQUIRED"

    req = await agent.tool_request_approval({"order_id": "TOM-T1006", "amount_inr": 9000, "reason": "damaged"})
    assert req["state"] == "pending"

    still_blocked = await agent.tool_execute_refund(
        {"order_id": "TOM-T1006", "amount_inr": 9000, "approval_id": req["approval_id"]}, "trace-3")
    assert still_blocked["executed"] is False, "a pending approval must not authorise a payout"
    assert still_blocked["decision"] == "PENDING_APPROVAL"

    await db.execute(
        "UPDATE refund_approvals SET state='approved', decided_by='human' WHERE approval_id::text=$1",
        req["approval_id"])
    done = await agent.tool_execute_refund(
        {"order_id": "TOM-T1006", "amount_inr": 9000, "approval_id": req["approval_id"],
         "idempotency_key": "k-1006"}, "trace-4")
    assert done["executed"] is True
    assert done["approval_id"] == req["approval_id"]

    status = await agent.tool_refund_status({"order_id": "TOM-T1006"})
    assert status["status"] == "refunded"
    assert status["amount_inr"] == 9000.0


async def test_cannot_refund_more_than_once_across_approvals(agent):
    await _order("TOM-T1007", amount=1000)
    first = await agent.tool_execute_refund(
        {"order_id": "TOM-T1007", "amount_inr": 800, "idempotency_key": "k-1007a"}, "t")
    assert first["executed"] is True
    second = await agent.tool_execute_refund(
        {"order_id": "TOM-T1007", "amount_inr": 800, "idempotency_key": "k-1007b"}, "t")
    assert second["executed"] is False, "cumulative refunds must not exceed the order total"
    assert any("already refunded" in r for r in second["reasons"])
