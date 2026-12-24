"""In-process fan-out of committed domain events to WebSocket subscribers.

Events are published only *after* their transaction commits, so subscribers
never see a state change that was rolled back. Each subscriber has a bounded
queue; a subscriber that falls behind is disconnected rather than allowed to
grow memory without bound (it can reconnect and re-read /v1/snapshot).
"""

from __future__ import annotations

import asyncio
from typing import Any

Event = dict[str, Any]


class Broadcaster:
    def __init__(self, queue_size: int = 256) -> None:
        self._subs: set[asyncio.Queue[Event | None]] = set()
        self._queue_size = queue_size

    def subscribe(self) -> asyncio.Queue[Event | None]:
        q: asyncio.Queue[Event | None] = asyncio.Queue(self._queue_size)
        self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[Event | None]) -> None:
        self._subs.discard(q)

    @property
    def subscribers(self) -> int:
        return len(self._subs)

    def publish(self, events: list[Event]) -> None:
        for q in list(self._subs):
            for e in events:
                try:
                    q.put_nowait(e)
                except asyncio.QueueFull:
                    self._subs.discard(q)
                    # Signal the consumer loop to close; make room if needed.
                    while not q.empty():
                        q.get_nowait()
                    q.put_nowait(None)
                    break
