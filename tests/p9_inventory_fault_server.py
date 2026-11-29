"""Fault-only loopback proxy: real upstream replies, one delayed inventory system."""

import asyncio
import logging
import os

import httpx
from fastapi import FastAPI, Request, Response

app = FastAPI()


@app.get("/healthz")
def health():
    return {"status": "ok"}


@app.post("/v1/inventory/page")
async def page(request: Request):
    raw = await request.body()
    payload = await request.json()
    logging.getLogger("uvicorn.error").info(
        "inventory proxy received system=%s", payload.get("system")
    )
    if payload.get("system") == "ticket":
        await asyncio.sleep(6)
    async with httpx.AsyncClient(timeout=15, trust_env=False) as client:
        upstream = await client.post(
            os.environ["P9_INVENTORY_UPSTREAM"] + "/v1/inventory/page",
            content=raw,
            headers={
                key: value
                for key, value in request.headers.items()
                if key.lower() not in {"host", "content-length"}
            },
        )
    return Response(
        upstream.content, status_code=upstream.status_code, media_type="application/json"
    )
