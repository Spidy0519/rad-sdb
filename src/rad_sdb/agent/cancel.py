"""Thread-safe registry for cancelling in-flight read-only SQL queries."""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Callable
from dataclasses import dataclass, field


@dataclass
class ActiveQueryHandle:
    query_id: str
    cancelled: threading.Event = field(default_factory=threading.Event)
    cancel_callback: Callable[[], None] | None = None

    def cancel(self) -> None:
        self.cancelled.set()
        cb = self.cancel_callback
        if cb is not None:
            with contextlib.suppress(Exception):
                cb()


class QueryCancellationRegistry:
    """Tracks active read-only queries by ``query_id`` for safe cooperative/driver cancellation."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._handles: dict[str, ActiveQueryHandle] = {}

    def register(self, query_id: str) -> ActiveQueryHandle:
        handle = ActiveQueryHandle(query_id=query_id)
        with self._lock:
            self._handles[query_id] = handle
        return handle

    def set_callback(self, query_id: str, cb: Callable[[], None]) -> None:
        with self._lock:
            handle = self._handles.get(query_id)
            if handle is not None:
                handle.cancel_callback = cb
                already_cancelled = handle.cancelled.is_set()
            else:
                already_cancelled = False
        if already_cancelled:
            with contextlib.suppress(Exception):
                cb()

    def cancel(self, query_id: str) -> bool:
        with self._lock:
            handle = self._handles.get(query_id)
        if handle is None:
            return False
        handle.cancel()
        return True

    def finish(self, query_id: str) -> None:
        with self._lock:
            self._handles.pop(query_id, None)

    def active_count(self) -> int:
        with self._lock:
            return len(self._handles)


GLOBAL_QUERY_REGISTRY = QueryCancellationRegistry()
