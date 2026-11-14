"""Server-sent events helper (switch progress, log tails)."""

from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncIterator

from fastapi.responses import StreamingResponse


def sse_event(data: Any, event: str | None = None) -> str:
    out = f"event: {event}\n" if event else ""
    return out + "data: " + (data if isinstance(data, str) else json.dumps(data)) + "\n\n"


def sse(gen: AsyncIterator[str]) -> StreamingResponse:
    return StreamingResponse(gen, media_type="text/event-stream",
                             headers={"cache-control": "no-cache", "x-accel-buffering": "no"})


async def queue_stream(q: asyncio.Queue, ping_s: float = 15.0, stop=None) -> AsyncIterator[Any]:
    while True:
        try:
            item = await asyncio.wait_for(q.get(), ping_s)
        except asyncio.TimeoutError:
            yield None  # ping
            continue
        yield item
        if stop and stop(item):
            return
