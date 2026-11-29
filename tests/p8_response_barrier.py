"""Delay one authentic HTTP response; never alter status, headers or body.

Only runnable against a verify_integration-owned database. The filesystem
barrier models a response authorized before scope revocation arriving afterward.
"""

import asyncio
import hashlib
import json
import os
from pathlib import Path

import uvicorn


async def serve(port, directory):
    assert "/caseflow_verify_" in os.environ["DATABASE_URL"]
    from apps.api.main import app

    root = Path(directory)
    claimed = False

    async def delayed(scope, receive, send):
        nonlocal claimed
        target_file = root / "target-path"
        match = (
            scope["type"] == "http"
            and scope["method"] == "GET"
            and (root / "armed").exists()
            and target_file.exists()
            and scope["path"] == target_file.read_text(encoding="utf-8")
            and not claimed
        )
        if not match:
            return await app(scope, receive, send)
        claimed = True
        messages = []

        async def capture(message):
            messages.append(message)

        await app(scope, receive, capture)
        body = b"".join(m.get("body", b"") for m in messages)
        metadata = {
            "status": next(m["status"] for m in messages if m["type"] == "http.response.start"),
            "body_sha256": hashlib.sha256(body).hexdigest(),
            "path": scope["path"],
        }
        (root / "captured.json").write_text(json.dumps(metadata), encoding="utf-8")
        async with asyncio.timeout(70):
            # Independent browser/pytest processes cannot share an asyncio.Event.
            while not (root / "release").exists():  # noqa: ASYNC110
                await asyncio.sleep(0.05)
        for message in messages:
            await send(message)
        (root / "sent.json").write_text(json.dumps(metadata), encoding="utf-8")

    await uvicorn.Server(
        uvicorn.Config(delayed, host="127.0.0.1", port=port, log_level="info")
    ).serve()
