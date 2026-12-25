#!/usr/bin/env python3
"""Live provider verification: lists models and makes one real chat call per catalog model.
Exit code 1 if any configured provider has a model that fails. Usage: PYTHONPATH=packages/shared python scripts/verify_providers.py"""
import asyncio, sys, httpx
from tomato.config import settings

async def main() -> int:
    bad = 0
    async with httpx.AsyncClient(timeout=40) as c:
        for p in settings.providers():
            if p.adapter != "openai_compat" and p.name not in ("gemini", "pollinations", "openai", "groq"):
                continue
            import os
            key = os.getenv(p.api_key_env or "")
            h = {"Authorization": f"Bearer {key}"} if key else {}
            listed = None
            try:
                r = await c.get(f"{p.base_url}/models", headers=h)
                if r.status_code == 200:
                    listed = {m.get("id", "").removeprefix("models/") for m in r.json().get("data", [])}
            except Exception:
                pass
            for m in p.models:
                note = "" if listed is None or m.model in listed else " NOT-LISTED"
                try:
                    r = await c.post(f"{p.base_url}/chat/completions", headers=h, json={
                        "model": m.model, "max_tokens": 64, "messages": [{"role": "user", "content": "Reply with the word OK"}]})
                    ok = r.status_code == 200
                except Exception as e:
                    ok, r = False, None
                    print(f"FAIL {p.name}/{m.model}: {type(e).__name__}")
                if r is not None:
                    print(f"{'OK  ' if ok else 'FAIL'} {p.name}/{m.model} http={r.status_code}{note}")
                bad += (not ok)
    return 1 if bad else 0

sys.exit(asyncio.run(main()))
