"""Tomato reference app: refund-resolution agent.

The only LLM access this service has is an HTTP call to the gateway with the refunds team's
API key. No provider SDK, no API key of its own. Every step it takes is therefore visible in
the platform's traces, budgets, cache and guardrails, which is the point of the exercise.

Tools run against the mock orders database (`orders`, `refund_actions`).
"""
from __future__ import annotations

import json
import os
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse

from tomato import db
from tomato.config import settings

ROOT = Path(__file__).resolve().parent.parent.parent
UI = ROOT / "apps" / "docs" / "legacy-console" / "agent.html"
CONTROL_URL = settings.control_url
GATEWAY_URL = settings.gateway_url
PROMPT_SLUG = os.getenv("AGENT_PROMPT_SLUG", "refund-agent")
MAX_TURNS = int(os.getenv("AGENT_MAX_TURNS", "5"))

_prompt_cache: dict[str, Any] = {"at": 0.0, "data": None}
_client: httpx.AsyncClient | None = None


def agent_key() -> str:
    key = os.getenv("AGENT_API_KEY")
    if key:
        return key
    p = ROOT / ".secrets" / "keys.json"
    if p.exists():
        keys = json.loads(p.read_text())
        if "refunds" in keys:
            return keys["refunds"]
    raise RuntimeError("no API key for the refunds team: set AGENT_API_KEY or run scripts/rotate_keys.py")


AUTO_APPROVE_LIMIT_INR = float(os.getenv("AGENT_AUTO_APPROVE_LIMIT_INR", "2500"))
REFUND_WINDOW_DAYS = int(os.getenv("AGENT_REFUND_WINDOW_DAYS", "30"))

TOOLS = [
    {"type": "function", "function": {
        "name": "get_order",
        "description": "Look up a Tomato order by its id (format TOM-1234).",
        "parameters": {"type": "object", "properties": {"order_id": {"type": "string"}},
                       "required": ["order_id"]}}},
    {"type": "function", "function": {
        "name": "get_customer",
        "description": "Look up the customer who owns an order, or a customer by id. Use it to confirm ownership before any refund.",
        "parameters": {"type": "object", "properties": {
            "order_id": {"type": "string"}, "customer_id": {"type": "string"}},
            "required": []}}},
    {"type": "function", "function": {
        "name": "check_refund_policy",
        "description": "Return Tomato's refund policy text for an order status.",
        "parameters": {"type": "object", "properties": {"status": {"type": "string"}},
                       "required": ["status"]}}},
    {"type": "function", "function": {
        "name": "check_refund_eligibility",
        "description": "Decide whether an order can be refunded, for how much, and whether a human approval is required. Never moves money.",
        "parameters": {"type": "object", "properties": {
            "order_id": {"type": "string"}, "amount_inr": {"type": "number"}},
            "required": ["order_id"]}}},
    {"type": "function", "function": {
        "name": "request_refund_approval",
        "description": "Open a human approval request for a refund. Use when eligibility says approval is required.",
        "parameters": {"type": "object", "properties": {
            "order_id": {"type": "string"}, "amount_inr": {"type": "number"},
            "reason": {"type": "string"}}, "required": ["order_id", "amount_inr", "reason"]}}},
    {"type": "function", "function": {
        "name": "execute_refund",
        "description": "Execute an authorized refund. Needs eligibility plus either an approved approval_id or an amount within the auto-approval limit. Idempotent: repeat the same idempotency_key to retry safely.",
        "parameters": {"type": "object", "properties": {
            "order_id": {"type": "string"}, "amount_inr": {"type": "number"},
            "approval_id": {"type": "string"}, "idempotency_key": {"type": "string"}},
            "required": ["order_id", "amount_inr"]}}},
    {"type": "function", "function": {
        "name": "get_refund_status",
        "description": "Read back the status of a refund by refund_id or order_id.",
        "parameters": {"type": "object", "properties": {
            "refund_id": {"type": "string"}, "order_id": {"type": "string"}}, "required": []}}},
]


@asynccontextmanager
async def seed_customers() -> int:
    """Link every mock order to a customer record so ownership checks have something real.

    Idempotent: derives a stable customer id from the order's contact data and only fills
    gaps. A real deployment would not seed itself; the reference app does, so the workflow
    is reproducible from a fresh database.
    """
    created = await db.fetch(
        """INSERT INTO customers (customer_id, name, email, phone)
           SELECT DISTINCT ON (coalesce(email, customer_name))
                  'CUS-' || lpad((row_number() OVER (ORDER BY coalesce(email, customer_name)))::text, 4, '0'),
                  customer_name, email, phone
           FROM orders WHERE customer_id IS NULL
           ORDER BY coalesce(email, customer_name)
           ON CONFLICT (customer_id) DO NOTHING
           RETURNING customer_id, email, name""")
    await db.execute(
        """UPDATE orders o SET customer_id = c.customer_id
           FROM customers c
           WHERE o.customer_id IS NULL
             AND (o.email = c.email OR (o.email IS NULL AND o.customer_name = c.name))""")
    return len(created)


async def lifespan(app: FastAPI):
    await db.init_pool(min_size=1, max_size=5)
    global _client
    _client = httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=10.0))
    try:
        await seed_customers()
    except Exception:                                  # never block the agent on demo seeding
        pass
    yield
    await _client.aclose()
    await db.close_pool()


app = FastAPI(title="Tomato Refund Agent", lifespan=lifespan)


def http() -> httpx.AsyncClient:
    assert _client is not None
    return _client


async def active_prompt() -> dict[str, Any]:
    if _prompt_cache["data"] and time.time() - _prompt_cache["at"] < 30:
        return _prompt_cache["data"]
    r = await http().get(f"{CONTROL_URL}/api/prompts/{PROMPT_SLUG}/active")
    if r.status_code != 200:
        raise HTTPException(503, f"prompt registry unavailable: {r.text[:120]}")
    data = r.json()
    _prompt_cache.update({"at": time.time(), "data": data})
    return data


# --------------------------------------------------------------------------- tools
def _order_row(row) -> dict:
    d = dict(row)
    d["amount_inr"] = float(d.get("amount_inr") or 0)
    for k in ("ordered_at", "delivered_at"):
        v = d.get(k)
        d[k] = v.isoformat() if hasattr(v, "isoformat") else v
    return d


async def _load_order(order_id: str):
    return await db.fetchrow(
        """SELECT order_id, customer_id, customer_name, email, phone, amount_inr, status, items,
                  ordered_at, delivered_at, refundable
           FROM orders WHERE order_id=$1""", order_id)


async def tool_get_order(args: dict) -> dict:
    order_id = str(args.get("order_id", "")).strip().upper()
    row = await _load_order(order_id)
    if not row:
        return {"error": "order not found"}
    d = _order_row(row)
    d.pop("email", None)          # the model does not need contact data to resolve a refund
    d.pop("phone", None)
    delivered = row["delivered_at"]
    d["days_since_delivery"] = ((datetime.now(timezone.utc) - delivered.replace(tzinfo=timezone.utc)).days
                               if delivered else None)
    return d


async def tool_get_customer(args: dict) -> dict:
    order_id = str(args.get("order_id") or "").strip().upper()
    customer_id = str(args.get("customer_id") or "").strip()
    if order_id:
        order = await db.fetchrow("SELECT customer_id FROM orders WHERE order_id=$1", order_id)
        if not order:
            return {"error": "order not found"}
        if not order["customer_id"]:
            return {"error": "order has no linked customer record"}
        customer_id = order["customer_id"]
    if not customer_id:
        return {"error": "pass order_id or customer_id"}
    row = await db.fetchrow(
        "SELECT customer_id, name, tier, created_at FROM customers WHERE customer_id=$1", customer_id)
    if not row:
        return {"error": "customer not found"}
    stats = await db.fetchrow(
        """SELECT count(*) AS orders, coalesce(sum(amount_inr), 0) AS spend_inr,
                  count(*) FILTER (WHERE status='returned') AS returns
           FROM orders WHERE customer_id=$1""", customer_id)
    return {"customer_id": row["customer_id"], "name": row["name"], "tier": row["tier"],
            "orders": int(stats["orders"]), "lifetime_spend_inr": float(stats["spend_inr"]),
            "returns": int(stats["returns"])}


async def tool_refund_policy(args: dict) -> dict:
    status = str(args.get("status") or "").lower()
    rules = {
        "delivered": f"Refund within {REFUND_WINDOW_DAYS} days of delivery if the item is refundable. After that, deny.",
        "in_transit": "Cancel and refund in full; the courier return is handled by Tomato.",
        "cancelled": "Refund in full, including shipping.",
        "returned": "Refund after the warehouse confirms receipt.",
    }
    return {"status": status, "policy": rules.get(status, "No automatic refund: escalate to a human.")}


async def _eligibility(order_id: str, amount: float | None) -> dict:
    """Single source of truth for 'may this be refunded', used by eligibility and execution."""
    row = await _load_order(order_id)
    if not row:
        return {"eligible": False, "reasons": ["order not found"], "amount_inr": 0.0}
    reasons: list[str] = []
    order_amount = float(row["amount_inr"])
    amount = float(amount if amount not in (None, 0) else order_amount)
    if amount > order_amount:
        reasons.append(f"requested {amount} exceeds the order total {order_amount}")
    if amount <= 0:
        reasons.append("amount must be greater than zero")
    if not row["refundable"]:
        reasons.append("order is marked non-refundable")
    status = str(row["status"])
    if status == "delivered":
        delivered = row["delivered_at"]
        if not delivered:
            reasons.append("delivered order has no delivery date")
        else:
            days = (datetime.now(timezone.utc) - delivered.replace(tzinfo=timezone.utc)).days
            if days > REFUND_WINDOW_DAYS:
                reasons.append(f"{days} days since delivery exceeds the {REFUND_WINDOW_DAYS} day window")
    elif status not in ("in_transit", "cancelled", "returned"):
        reasons.append(f"status {status} is not refundable automatically")
    already = await db.fetchrow(
        """SELECT coalesce(sum(amount_inr), 0) AS refunded FROM refund_actions
           WHERE order_id=$1 AND decision='APPROVED'""", order_id)
    refunded = float(already["refunded"])
    if refunded + amount > order_amount:
        reasons.append(f"already refunded {refunded} of {order_amount}")
    return {
        "order_id": order_id, "status": status, "eligible": not reasons, "reasons": reasons,
        "amount_inr": amount, "order_amount_inr": order_amount, "already_refunded_inr": refunded,
        "requires_approval": amount > AUTO_APPROVE_LIMIT_INR,
        "auto_approve_limit_inr": AUTO_APPROVE_LIMIT_INR,
        "window_days": REFUND_WINDOW_DAYS,
    }


async def tool_check_eligibility(args: dict) -> dict:
    order_id = str(args.get("order_id", "")).strip().upper()
    amount = args.get("amount_inr")
    return await _eligibility(order_id, float(amount) if amount is not None else None)


async def tool_request_approval(args: dict) -> dict:
    order_id = str(args.get("order_id", "")).strip().upper()
    amount = float(args.get("amount_inr") or 0)
    reason = str(args.get("reason") or "customer request")
    elig = await _eligibility(order_id, amount)
    if not elig["eligible"]:
        return {"state": "refused", "reasons": elig["reasons"]}
    existing = await db.fetchrow(
        """SELECT approval_id FROM refund_approvals
           WHERE order_id=$1 AND state='pending' AND amount_inr=$2
           ORDER BY created_at DESC LIMIT 1""", order_id, amount)
    if existing:
        return {"approval_id": str(existing["approval_id"]), "state": "pending", "reused": True}
    row = await db.fetchrow(
        """INSERT INTO refund_approvals (order_id, amount_inr, reason, requested_by)
           VALUES ($1, $2, $3, 'refund-agent') RETURNING approval_id, state""",
        order_id, amount, reason)
    return {"approval_id": str(row["approval_id"]), "state": row["state"],
            "message": "A human must approve this refund before it can be executed."}


async def tool_execute_refund(args: dict, request_id: str | None) -> dict:
    order_id = str(args.get("order_id", "")).strip().upper()
    amount = float(args.get("amount_inr") or 0)
    approval_id = str(args.get("approval_id") or "").strip() or None
    idem = str(args.get("idempotency_key") or "").strip() or f"auto:{order_id}:{amount:.2f}"

    # Idempotency is checked before eligibility: a retry of a payout that already happened must
    # return that payout, not a fresh denial caused by its own effect on the order balance.
    prev = await db.fetchrow(
        "SELECT refund_id, amount_inr, decision FROM refund_actions WHERE idempotency_key=$1", idem)
    if prev:
        return {"executed": False, "decision": "DUPLICATE", "refund_id": str(prev["refund_id"]),
                "amount_inr": float(prev["amount_inr"]),
                "message": "this refund was already executed; no second payout was made"}

    elig = await _eligibility(order_id, amount)
    if not elig["eligible"]:
        return {"executed": False, "decision": "DENIED", "reasons": elig["reasons"]}

    approval_state = None
    if approval_id:
        ap = await db.fetchrow(
            "SELECT approval_id, state, amount_inr FROM refund_approvals WHERE approval_id::text=$1", approval_id)
        if not ap:
            return {"executed": False, "decision": "DENIED", "reasons": ["approval not found"]}
        approval_state = ap["state"]
        if approval_state != "approved":
            return {"executed": False, "decision": "PENDING_APPROVAL",
                    "reasons": [f"approval is {approval_state}, not approved"], "approval_id": approval_id}
        if float(ap["amount_inr"]) < amount:
            return {"executed": False, "decision": "DENIED",
                    "reasons": ["amount exceeds the approved amount"]}
    elif elig["requires_approval"]:
        return {"executed": False, "decision": "APPROVAL_REQUIRED",
                "reasons": [f"amount above the {AUTO_APPROVE_LIMIT_INR} auto-approval limit"],
                "next": "call request_refund_approval, then execute with approval_id"}

    refund_id = uuid.uuid4()
    try:
        row = await db.fetchrow(
            """INSERT INTO refund_actions (order_id, amount_inr, reason, decision, trace_id,
                                           refund_id, idempotency_key, approval_id, executed_by)
               VALUES ($1,$2,$3,'APPROVED',$4,$5,$6,$7,'refund-agent')
               ON CONFLICT (idempotency_key) WHERE idempotency_key IS NOT NULL DO NOTHING
               RETURNING refund_id""",
            order_id, amount, f"eligibility: {eligibility_summary(elig)}", request_id, refund_id, idem,
            approval_id)
    except Exception as exc:                      # noqa: BLE001 - surface, never double-pay
        return {"executed": False, "decision": "ERROR", "reasons": [str(exc)[:160]]}

    if row is None:                                # the key was already used: return the original
        prev = await db.fetchrow(
            "SELECT refund_id, amount_inr, created_at FROM refund_actions WHERE idempotency_key=$1", idem)
        return {"executed": False, "decision": "DUPLICATE", "refund_id": str(prev["refund_id"]),
                "amount_inr": float(prev["amount_inr"]),
                "message": "this refund was already executed; no second payout was made"}
    return {"executed": True, "decision": "APPROVED", "refund_id": str(row["refund_id"]),
            "order_id": order_id, "amount_inr": amount, "approval_id": approval_id,
            "idempotency_key": idem, "status": "refunded"}


def eligibility_summary(elig: dict) -> str:
    return f"eligible, {elig['status']}, limit {elig['auto_approve_limit_inr']}"


async def tool_refund_status(args: dict) -> dict:
    refund_id = str(args.get("refund_id") or "").strip()
    order_id = str(args.get("order_id") or "").strip().upper()
    if refund_id:
        row = await db.fetchrow(
            """SELECT refund_id, order_id, amount_inr, decision, created_at, idempotency_key
               FROM refund_actions WHERE refund_id::text=$1""", refund_id)
    elif order_id:
        row = await db.fetchrow(
            """SELECT refund_id, order_id, amount_inr, decision, created_at, idempotency_key
               FROM refund_actions WHERE order_id=$1 ORDER BY created_at DESC LIMIT 1""", order_id)
    else:
        return {"error": "pass refund_id or order_id"}
    if not row:
        pending = await db.fetchrow(
            """SELECT approval_id, state, amount_inr FROM refund_approvals
               WHERE order_id=$1 ORDER BY created_at DESC LIMIT 1""", order_id) if order_id else None
        if pending:
            return {"status": pending["state"], "approval_id": str(pending["approval_id"]),
                    "amount_inr": float(pending["amount_inr"]), "refund_id": None}
        return {"status": "not_found"}
    return {"status": "refunded" if row["decision"] == "APPROVED" else row["decision"].lower(),
            "refund_id": str(row["refund_id"]), "order_id": row["order_id"],
            "amount_inr": float(row["amount_inr"]), "created_at": row["created_at"].isoformat(),
            "idempotency_key": row["idempotency_key"]}


async def tool_issue_refund(args: dict, request_id: str | None) -> dict:
    """Kept for compatibility with the v1 prompt: eligibility, then the authorized execution."""
    order_id = str(args.get("order_id", "")).strip().upper()
    amount = float(args.get("amount_inr") or 0)
    elig = await _eligibility(order_id, amount)
    if not elig["eligible"]:
        await db.execute(
            """INSERT INTO refund_actions (order_id, amount_inr, reason, decision, trace_id)
               VALUES ($1,$2,$3,'DENIED',$4)""",
            order_id, amount, "; ".join(elig["reasons"]), request_id)
        return {"decision": "DENIED", "reasons": elig["reasons"]}
    return await tool_execute_refund(args, request_id)


# --------------------------------------------------------------------------- chat
async def call_gateway(payload: dict) -> tuple[dict, dict, str]:
    headers = {"Authorization": f"Bearer {agent_key()}", "Content-Type": "application/json"}
    t0 = time.perf_counter()
    r = await http().post(f"{GATEWAY_URL}/v1/chat/completions", headers=headers, json=payload)
    latency = int((time.perf_counter() - t0) * 1000)
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=r.json() if r.headers.get(
            "content-type", "").startswith("application/json") else r.text[:300])
    return r.json(), dict(r.headers), str(r.headers.get("x-tomato-request-id", ""))


@app.post("/chat")
async def chat(request: Request):
    body = await request.json()
    message = str(body.get("message") or "").strip()
    if not message:
        raise HTTPException(400, "message is required")
    prompt = await active_prompt()
    system = prompt["template"]
    # the registry template uses {{message}} plus optional order vars; fill what we have
    order_hint = ""
    for token in message.replace(",", " ").split():
        if token.upper().startswith("TOM-"):
            order_hint = token.upper().strip(".")
    variables = {"message": message, "order_id": order_hint, "status": "", "amount": "", "refundable": ""}
    for k, v in variables.items():
        system = system.replace("{{" + k + "}}", v)
    system = system.replace("{{ " + "message" + " }}", message)

    messages: list[dict] = [
        {"role": "system", "content": system},
        {"role": "user", "content": message},
    ]
    steps: list[dict] = []
    trace_ids: list[str] = []
    totals = {"tokens": 0, "cost_inr": 0.0}
    model_used = None
    answer = None

    for turn in range(MAX_TURNS):
        payload = {
            "model": body.get("model") or "refund-agent",
            "messages": messages,
            "tools": TOOLS,
            "tool_choice": "auto",
            "temperature": 0,
            "max_tokens": int(body.get("max_tokens") or 700),
            "metadata": {"agent": "refund-resolution", "turn": turn},
        }
        data, headers, rid = await call_gateway(payload)
        trace_ids.append(rid)
        model_used = data.get("model") or model_used
        usage = data.get("usage") or {}
        totals["tokens"] += int(usage.get("total_tokens") or 0)
        totals["cost_inr"] += float(headers.get("x-tomato-cost-inr") or 0)
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        tool_calls = msg.get("tool_calls") or []
        if not tool_calls:
            answer = msg.get("content")
            steps.append({"type": "answer", "text": answer, "trace_id": rid,
                          "provider": headers.get("x-tomato-provider"), "model": model_used,
                          "cache": headers.get("x-tomato-cache")})
            break
        messages.append({"role": "assistant", "content": msg.get("content"), "tool_calls": tool_calls,
                         **({"extra_content": msg["extra_content"]} if msg.get("extra_content") else {})})
        for tc in tool_calls:
            fn = tc.get("function") or {}
            name = fn.get("name")
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except Exception:
                args = {}
            if name == "get_order":
                result = await tool_get_order(args)
            elif name == "get_customer":
                result = await tool_get_customer(args)
            elif name in ("refund_policy", "check_refund_policy"):
                result = await tool_refund_policy(args)
            elif name in ("check_refund_eligibility", "refund_eligibility"):
                result = await tool_check_eligibility(args)
            elif name == "request_refund_approval":
                result = await tool_request_approval(args)
            elif name == "execute_refund":
                result = await tool_execute_refund(args, rid)
            elif name == "get_refund_status":
                result = await tool_refund_status(args)
            elif name == "issue_refund":
                result = await tool_issue_refund(args, rid)
            else:
                result = {"error": f"unknown tool {name}"}
            steps.append({"type": "tool", "tool": name, "args": args, "result": result, "trace_id": rid})
            messages.append({"role": "tool", "tool_call_id": tc.get("id"), "name": name,
                             "content": json.dumps(result, default=str)})

    return {
        "session_id": uuid.uuid4().hex[:12],
        "answer": answer or "I could not resolve this within the allowed steps; escalating to a human.",
        "prompt_version": prompt["version"],
        "model": model_used,
        "steps": steps,
        "trace_ids": trace_ids,
        "totals": {"tokens": totals["tokens"], "cost_inr": round(totals["cost_inr"], 6)},
    }


@app.get("/api/orders")
async def list_orders():
    rows = await db.fetch(
        """SELECT order_id, customer_name, amount_inr, status, refundable, delivered_at
           FROM orders ORDER BY order_id""")
    return {"orders": [{**dict(r), "amount_inr": float(r["amount_inr"]),
                        "delivered_at": r["delivered_at"].isoformat() if r["delivered_at"] else None}
                       for r in rows]}


@app.get("/api/refunds")
async def list_refunds():
    rows = await db.fetch("SELECT * FROM refund_actions ORDER BY created_at DESC LIMIT 50")
    return {"refunds": [{**dict(r), "amount_inr": float(r["amount_inr"]),
                         "refund_id": str(r["refund_id"]) if r.get("refund_id") else None,
                         "approval_id": str(r["approval_id"]) if r.get("approval_id") else None,
                         "created_at": r["created_at"].isoformat()} for r in rows]}


@app.get("/api/refunds/approvals")
async def list_approvals(state: str = "pending"):
    rows = await db.fetch(
        """SELECT approval_id, order_id, amount_inr, reason, state, requested_by, decided_by,
                  decided_at, note, created_at
           FROM refund_approvals WHERE ($1 = 'all' OR state = $1) ORDER BY created_at DESC LIMIT 50""", state)
    return {"approvals": [{**dict(r), "approval_id": str(r["approval_id"]),
                           "amount_inr": float(r["amount_inr"]),
                           "created_at": r["created_at"].isoformat(),
                           "decided_at": r["decided_at"].isoformat() if r["decided_at"] else None}
                          for r in rows]}


@app.post("/api/refunds/approvals/{approval_id}/decide")
async def decide_approval(approval_id: str, request: Request):
    """The human gate. Only this endpoint can move an approval to approved or rejected."""
    body = await request.json()
    decision = str(body.get("decision") or "").lower()
    if decision not in ("approved", "rejected"):
        raise HTTPException(400, "decision must be 'approved' or 'rejected'")
    row = await db.fetchrow(
        """UPDATE refund_approvals
           SET state=$2, decided_by=$3, decided_at=now(), note=$4
           WHERE approval_id::text=$1 AND state='pending'
           RETURNING approval_id, order_id, amount_inr, state""",
        approval_id, decision, str(body.get("decided_by") or "human"), str(body.get("note") or ""))
    if not row:
        raise HTTPException(409, "approval not found or already decided")
    return {"approval_id": str(row["approval_id"]), "order_id": row["order_id"],
            "amount_inr": float(row["amount_inr"]), "state": row["state"]}


@app.get("/healthz")
async def healthz():
    return {"status": "ok", "service": "agent", "gateway": GATEWAY_URL, "prompt": PROMPT_SLUG}


@app.get("/", response_class=HTMLResponse)
async def index():
    return HTMLResponse(UI.read_text())


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=settings.agent_port, log_level="info")
