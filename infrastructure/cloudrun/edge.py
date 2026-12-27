"""Tiny edge router for the single-container deployment.

Cloud Run gives one port, so route by path and keep the public contract intact:
  /v1/*        -> gateway (8080)
  /api/*       -> control (8081)
  /agent*      -> agent   (8083)
  /            -> control admin console
"""
from __future__ import annotations

import os

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import Response, StreamingResponse

app = FastAPI()
GATEWAY = os.getenv("GATEWAY_URL", "http://127.0.0.1:8080")
CONTROL = os.getenv("CONTROL_URL", "http://127.0.0.1:8081")
AGENT = os.getenv("AGENT_URL", "http://127.0.0.1:8083")
HOP = {"connection", "keep-alive", "transfer-encoding", "upgrade", "host", "content-length"}


def target(path: str) -> str:
    if path.startswith("/v1/"):
        return GATEWAY
    if path.startswith("/agent"):
        return AGENT
    return CONTROL


@app.api_route("/{path:path}", methods=["GET", "POST", "PATCH", "PUT", "DELETE", "OPTIONS"])
async def proxy(path: str, request: Request):
    full = "/" + path
    # The agent is mounted under /agent, so strip the prefix before forwarding: the service
    # itself serves /, /chat, /api/orders and /healthz, not /agent/healthz.
    upstream_path = path[6:] if full == "/agent" or full.startswith("/agent/") else path
    url = target(full) + "/" + upstream_path
    headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP}
    body = await request.body()
    client = httpx.AsyncClient(timeout=None)
    upstream = await client.send(
        client.build_request(request.method, url, headers=headers, content=body,
                             params=request.query_params),
        stream=True,
    )
    passthrough = {k: v for k, v in upstream.headers.items() if k.lower() not in HOP}
    if "text/event-stream" in upstream.headers.get("content-type", ""):
        async def gen():
            try:
                async for chunk in upstream.aiter_raw():
                    yield chunk
            finally:
                await upstream.aclose()
                await client.aclose()
        return StreamingResponse(gen(), status_code=upstream.status_code,
                                 media_type="text/event-stream", headers=passthrough)
    payload = await upstream.aread()
    await upstream.aclose()
    await client.aclose()
    return Response(payload, status_code=upstream.status_code, headers=passthrough)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8080")), log_level="warning")
