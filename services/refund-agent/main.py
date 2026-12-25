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


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_order",
            "description": "Look up a Tomato order by its id (format TOM-1234).",
            "parameters": {
                "type": "object",
                "properties": {"order_id": {"type": "string", "description": "e.g. TOM-1001"}},
                "required": ["order_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "issue_refund",
            "description": "Issue a refund for an order after the policy check. Returns the decision.",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {"type": "string"},
                    "amount_inr": {"type": "number", "description": "Amount to refund in INR"},
                    "reason": {"type": "string"},
                },
                "required": ["order_id", "amount_inr", "reason"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "refund_policy",
            "description": "Return Tomato's refund policy text for a given order status.",
            "parameters": {
                "type": "object",
                "properties": {"status": {"type": "string"}},
                "required": ["status"],
            },
        },
    },
]


@asynccontextmanager
async def lifespan(app: FastAPI):
    await db.init_pool(min_size=1, max_size=5)
    global _client
    _client = httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=10.0))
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
async def tool_get_order(args: dict) -> dict:
    row = await db.fetchrow(
        """SELECT order_id, customer_name, amount_inr, status, items, ordered_at, delivered_at, refundable
           FROM orders WHERE order_id=$1""", str(args.get("order_id", "")).strip().upper())
    if not row:
        return {"error": "order not found"}
    delivered = row["delivered_at"]
    days = ((datetime.now(timezone.utc) - delivered.replace(tzinfo=timezone.utc)).days
            if delivered else None)
    d = dict(row)
    d["amount_inr"] = float(d["amount_inr"])
    d["ordered_at"] = d["ordered_at"].isoformat()
    d["delivered_at"] = delivered.isoformat() if delivered else None
    d["days_since_delivery"] = days
    return d


async def tool_refund_policy(args: dict) -> dict:
    status = str(args.get("status") or "").lower()
    rules = {
        "delivered": "Refund within 30 days of delivery if the item is refundable. After 30 days, deny.",
        "in_transit": "Cancel and refund in full; the courier return is handled by Tomato.",
        "cancelled": "Refund in full, including shipping.",
        "returned": "Refund after the warehouse confirms receipt.",
    }
    return {"status": status, "policy": rules.get(status, "No automatic refund: escalate to a human.")}


async def tool_issue_refund(args: dict, request_id: str | None) -> dict:
    order_id = str(args.get("order_id", "")).strip().upper()
    amount = float(args.get("amount_inr") or 0)
    reason = str(args.get("reason") or "")
    order = await db.fetchrow(
        "SELECT order_id, amount_inr, status, delivered_at, refundable FROM orders WHERE order_id=$1", order_id)
    if not order:
        return {"decision": "DENIED", "reason": "order not found"}
    if not order["refundable"]:
        decision = {"decision": "DENIED", "reason": "order is marked non-refundable"}
    elif amount <= 0 or amount > float(order["amount_inr"]):
        decision = {"decision": "DENIED", "reason": f"amount must be between 1 and {float(order['amount_inr'])}"}
    elif order["status"] == "delivered" and order["delivered_at"]:
        days = (datetime.now(timezone.utc) - order["delivered_at"].replace(tzinfo=timezone.utc)).days
        decision = ({"decision": "APPROVED", "reason": f"within {days} days of delivery", "amount_inr": amount}
                    if days <= 30 else
                    {"decision": "DENIED", "reason": f"{days} days since delivery exceeds the 30 day window"})
    else:
        decision = {"decision": "APPROVED", "reason": f"status {order['status']} is refundable", "amount_inr": amount}
    await db.execute(
        """INSERT INTO refund_actions (order_id, amount_inr, reason, decision, trace_id)
           VALUES ($1,$2,$3,$4,$5)""",
        order_id, amount, reason, decision["decision"], request_id)
    return decision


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
            elif name == "refund_policy":
                result = await tool_refund_policy(args)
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
                         "created_at": r["created_at"].isoformat()} for r in rows]}


@app.get("/healthz")
async def healthz():
    return {"status": "ok", "service": "agent", "gateway": GATEWAY_URL, "prompt": PROMPT_SLUG}


@app.get("/", response_class=HTMLResponse)
async def index():
    return HTMLResponse(UI.read_text())


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=settings.agent_port, log_level="info")
