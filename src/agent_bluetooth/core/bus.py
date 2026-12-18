"""Tiny in-process pub/sub. Handlers never block each other."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from .events import E, Event
from .tasks import Tasks

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Generator

log = logging.getLogger(__name__)
Handler = Callable[[Event], Awaitable[None]]
# Runs synchronously on an event's data before anyone sees it (e.g. caller name).
Enricher = Callable[[str, dict[str, object]], None]
# Telemetry, not news: signal/battery/volume tick all day. Still on the bus and
# in `watch`; only the log line drops to DEBUG.
QUIET_EVENTS = frozenset({E.PHONE_STATUS})


class EventBus:
    def __init__(self, instance: str = "default", history: int = 200, backlog: int = 500) -> None:
        self.instance = instance
        self.backlog = backlog
        self._handlers: list[Handler] = []
        self._enrichers: list[Enricher] = []
        self._queues: set[asyncio.Queue[Event | None]] = set()
        self._closed = False
        self.history: deque[Event] = deque(maxlen=history)
        self.tasks = Tasks(f"{instance}:bus")  # handler dispatch; App.run closes it last

    def subscribe(self, handler: Handler) -> None:
        self._handlers.append(handler)

    def enrich(self, fn: Enricher) -> None:
        """Fill in event data in place before it is logged, stored or delivered."""
        self._enrichers.append(fn)

    def publish(self, type_: str, **data: object) -> Event:
        for fn in self._enrichers:
            try:
                fn(type_, data)
            except Exception:
                log.exception("enricher %s failed on %s", fn, type_)
        event = Event(type_, data, instance=self.instance)
        self.history.append(event)
        log.log(
            logging.DEBUG if type_ in QUIET_EVENTS else logging.INFO, "event %s %s", type_, data
        )
        for handler in self._handlers:
            self.tasks.spawn(self._safe(handler, event), name=f"bus:{type_}")
        for queue in self._queues:
            if queue.full():  # a stalled client loses its oldest events, not our memory
                queue.get_nowait()
            queue.put_nowait(event)
        return event

    def close(self) -> None:
        """Wake every active SSE stream so HTTP shutdown finishes immediately."""
        self._closed = True
        for queue in list(self._queues):
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(None)

    @contextlib.contextmanager
    def queue(self) -> Generator[asyncio.Queue[Event | None]]:
        """Register an SSE queue synchronously (before sending HTTP headers) so
        a client can never miss an event published right after connecting."""
        q: asyncio.Queue[Event | None] = asyncio.Queue(self.backlog)
        if self._closed:
            q.put_nowait(None)
        else:
            self._queues.add(q)
        try:
            yield q
        finally:
            self._queues.discard(q)

    async def stream(self) -> AsyncIterator[Event]:
        """Live feed for SSE clients."""
        with self.queue() as q:
            while (event := await q.get()) is not None:
                yield event

    @staticmethod
    async def _safe(handler: Handler, event: Event) -> None:
        try:
            await handler(event)
        except Exception:
            log.exception("handler %s failed on %s", handler, event.type)
