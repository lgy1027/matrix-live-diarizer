"""Lightweight in-process event bus for real-time job/meeting SSE updates."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import threading
from typing import Any, AsyncIterator


class EventBus:
    """Thread-safe async pub/sub with bounded per-subscriber queues."""

    def __init__(self, *, max_queue_size: int = 64) -> None:
        self._max_queue_size = max_queue_size
        self._lock = threading.Lock()
        self._subscribers: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]] = []

    def publish(self, event: dict[str, Any]) -> None:
        """Broadcast an event without blocking callers or worker threads."""
        with self._lock:
            targets = list(self._subscribers)
        for loop, queue in targets:
            if loop.is_closed():
                continue
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                self._enqueue(queue, event)
            else:
                try:
                    loop.call_soon_threadsafe(self._enqueue, queue, event)
                except RuntimeError:
                    pass

    @staticmethod
    def _enqueue(queue: asyncio.Queue[dict[str, Any]], event: dict[str, Any]) -> None:
        if queue.full():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            queue.put_nowait(event)
        except asyncio.QueueFull:
            pass

    @asynccontextmanager
    async def subscribe(self) -> AsyncIterator[asyncio.Queue[dict[str, Any]]]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=self._max_queue_size)
        entry = (loop, queue)
        with self._lock:
            self._subscribers.append(entry)
        try:
            yield queue
        finally:
            with self._lock:
                try:
                    self._subscribers.remove(entry)
                except ValueError:
                    pass
