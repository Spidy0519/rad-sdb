"""Strictly isolated per-connection AI conversation memory (no cross-DB leakage, no raw rows)."""

from __future__ import annotations

import threading
from collections import deque
from datetime import UTC, datetime

from pydantic import BaseModel, Field


class ConversationTurn(BaseModel, frozen=True):
    """Compact metadata-only turn saved per (workspace_id, source_id, session_id)."""

    question: str
    normalized_question: str = ""
    sql: str = ""
    referenced_tables: tuple[str, ...] = ()
    summary: str = ""
    snapshot_id: str = ""
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class ConnectionMemoryStore:
    """Thread-safe conversation memory strictly keyed by ``(workspace_id, source_id, session_id)``.

    Switching databases automatically isolates prompt context so questions, tables,
    or SQL generated for Database A can NEVER leak into Database B.
    """

    def __init__(self, max_turns_per_session: int = 12) -> None:
        self._max_turns = max_turns_per_session
        self._store: dict[tuple[str, str, str], deque[ConversationTurn]] = {}
        self._lock = threading.Lock()

    def _key(self, workspace_id: str, source_id: str, session_id: str) -> tuple[str, str, str]:
        return (workspace_id, source_id, (session_id or "default").strip() or "default")

    def record_turn(
        self,
        *,
        workspace_id: str,
        source_id: str,
        session_id: str = "default",
        turn: ConversationTurn,
    ) -> None:
        k = self._key(workspace_id, source_id, session_id)
        with self._lock:
            buf = self._store.get(k)
            if buf is None:
                buf = deque(maxlen=self._max_turns)
                self._store[k] = buf
            buf.append(turn)

    def get_history(
        self,
        workspace_id: str,
        source_id: str,
        session_id: str = "default",
    ) -> list[ConversationTurn]:
        k = self._key(workspace_id, source_id, session_id)
        with self._lock:
            return list(self._store.get(k, ()))

    def recent_tables(
        self,
        workspace_id: str,
        source_id: str,
        session_id: str = "default",
        *,
        limit_turns: int = 3,
    ) -> list[str]:
        """Return tables referenced in recent turns of THIS source only (for follow-up retrieval)."""
        hist = self.get_history(workspace_id, source_id, session_id)[-limit_turns:]
        seen: set[str] = set()
        out: list[str] = []
        for turn in reversed(hist):
            for tbl in turn.referenced_tables:
                base = tbl.split(".")[-1].lower()
                if base and base not in seen:
                    seen.add(base)
                    out.append(base)
        return out

    def format_for_prompt(
        self,
        workspace_id: str,
        source_id: str,
        session_id: str = "default",
        *,
        active_snapshot_id: str = "",
        max_turns: int = 5,
        include_summary: bool = True,
    ) -> str:
        """Render concise follow-up context (metadata + SQL only — zero raw rows)."""
        hist = self.get_history(workspace_id, source_id, session_id)[-max_turns:]
        if not hist:
            return ""
        lines: list[str] = []
        for idx, t in enumerate(hist, start=1):
            snap_note = (
                " [older snapshot]"
                if active_snapshot_id and t.snapshot_id and t.snapshot_id != active_snapshot_id
                else ""
            )
            q_txt = t.normalized_question or t.question
            lines.append(f"{idx}. Q: {q_txt}{snap_note}")
            if t.sql:
                lines.append(f"   SQL: {t.sql[:240]}")
            if include_summary and t.summary:
                lines.append(f"   Summary: {t.summary[:160]}")
        return "\n".join(lines)

    def hydrate_session(
        self,
        *,
        workspace_id: str,
        source_id: str,
        session_id: str,
        turns: list[ConversationTurn],
    ) -> None:
        """Replace in-memory buffer for a thread with persisted DB turns (e.g. after restart)."""
        k = self._key(workspace_id, source_id, session_id)
        with self._lock:
            buf: deque[ConversationTurn] = deque(maxlen=self._max_turns)
            for t in turns[-self._max_turns :]:
                buf.append(t)
            self._store[k] = buf

    def clear_session(
        self,
        workspace_id: str,
        source_id: str,
        session_id: str = "default",
    ) -> int:
        k = self._key(workspace_id, source_id, session_id)
        with self._lock:
            buf = self._store.pop(k, None)
            return len(buf) if buf else 0

    def clear_source(self, workspace_id: str, source_id: str) -> int:
        with self._lock:
            keys = [k for k in self._store if k[0] == workspace_id and k[1] == source_id]
            removed = 0
            for k in keys:
                removed += len(self._store.pop(k, ()))
            return removed
