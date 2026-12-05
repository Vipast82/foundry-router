"""Bytes on the wire while a non-streaming request is still being worked on (v0.181.278).

A client that asks for the whole reply at once (`stream: false`: AnythingLLM's @agent mode,
SDK scripts) gets nothing until the reply is done. A long tool turn (a media job wait, a
research loop) then runs into the client's or a proxy's header / idle timeout, and the
work is lost although it finished.

`hold_open` runs the request. A reply ready within `first_wait` seconds goes out exactly as
before, with its own status code. A slower one gets status 200 and its headers at once, a
single space every `every` seconds (whitespace before a JSON document is valid JSON, so a
client's parser reads the reply as usual), then the JSON body. An error that happens after
that point can no longer change the status code; it arrives as the usual error object in the
body.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Awaitable, Callable

from fastapi.responses import JSONResponse, Response, StreamingResponse

log = logging.getLogger(__name__)


def seconds(svc) -> float:
    """agent_brain.buffered_keepalive_seconds (0 = off)."""
    try:
        return max(0.0, float(getattr(svc.config_store.config.agent_brain,
                                      "buffered_keepalive_seconds", 20) or 0))
    except Exception:                                            # noqa: BLE001
        return 0.0


async def _body_of(resp: Response) -> bytes:
    if isinstance(resp, StreamingResponse):
        parts = []
        async for chunk in resp.body_iterator:
            parts.append(chunk if isinstance(chunk, bytes) else str(chunk).encode())
        return b"".join(parts)
    return bytes(resp.body or b"")


async def hold_open(make: Callable[[], Awaitable[Response]], every: float,
                    media_type: str = "application/json") -> Response:
    """The response `make` produces, kept alive with spaces when it takes longer than
    `every` seconds. every <= 0: just the response."""
    if every <= 0:
        return await make()
    task = asyncio.ensure_future(make())
    try:
        return await asyncio.wait_for(asyncio.shield(task), every)
    except asyncio.TimeoutError:
        pass

    async def body():
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=every)
                if done:
                    break
                yield b" "
            try:
                resp = task.result()
            except Exception as e:                               # noqa: BLE001
                log.exception("a held-open request failed")
                yield json.dumps({"error": {"message": f"Foundry: {type(e).__name__}: {e}",
                                            "type": "server_error", "code": "internal_error"}}
                                 ).encode()
                return
            yield await _body_of(resp)
        finally:
            if not task.done():
                task.cancel()                # the client went away: stop the work it started

    return StreamingResponse(body(), media_type=media_type, status_code=200)


def json_or(resp) -> Response:
    """A dict becomes a JSONResponse; a Response passes."""
    return resp if isinstance(resp, Response) else JSONResponse(resp)
