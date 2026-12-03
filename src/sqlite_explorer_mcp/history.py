"""Query history with SQL literal redaction.

Design goals
------------
1. Never persist sensitive values. Bound parameter *values* are never
   seen by this module. Inline SQL literals (``'secret@x.com'``, ``1234``)
   are redacted *before* anything is stored.
2. Keep a stable fingerprint. Two queries that differ only by literals
   map to the same fingerprint, which is useful for deduplication and
   for detecting hot query shapes.
3. Be safe under concurrent access. All reads/writes go through a lock.
4. Be bounded. In-memory history is a ``deque(maxlen=N)``; optional
   on-disk history prunes itself to the same bound.
5. Never fail the caller. Persistence errors are swallowed; the query
   result has already been produced.
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
import threading
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional

# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------

# Matches single-quoted SQL string literals, including '' escapes.
_STRING_LITERAL_RE = re.compile(r"'(?:''|[^'])*'")

# Matches bare integers / decimals NOT attached to identifiers
# (``a.123`` or ``x123`` are not matched).
_NUMBER_LITERAL_RE = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?")


def redact_query(query: str) -> str:
    """Replace string and numeric literals with ``?``.

    This is a best-effort textual redaction used **only** for storage and
    display. It is not an SQL parser; it must not be used to make security
    decisions. SQLite's own parser (via ``EXPLAIN QUERY PLAN``) is the
    authority for binding validation.
    """
    if not query:
        return ""
    # Order matters: strings first, so numbers inside strings are consumed.
    redacted = _STRING_LITERAL_RE.sub("?", query)
    redacted = _NUMBER_LITERAL_RE.sub("?", redacted)
    return redacted


def fingerprint(query: str) -> str:
    """Stable 16-char fingerprint of the redacted query."""
    normalized = " ".join(redact_query(query).split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# History store
# ---------------------------------------------------------------------------

class QueryHistory:
    """Bounded, thread-safe query history.

    Parameters
    ----------
    max_entries:
        Maximum number of entries kept (in memory and, if enabled,
        on disk). Must be >= 1.
    persist_path:
        Optional path to a SQLite file used for persistence. If ``None``
        (default), history is in-memory only and lost when the server
        process exits.
    """

    def __init__(
        self,
        max_entries: int = 100,
        persist_path: Optional[Path] = None,
    ) -> None:
        self._max = max(1, int(max_entries))
        self._entries: Deque[Dict[str, Any]] = deque(maxlen=self._max)
        self._lock = threading.Lock()
        self._persist_path = Path(persist_path) if persist_path else None
        if self._persist_path:
            self._init_persist()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def record(
        self,
        query: str,
        param_count: int,
        row_count: int,
        truncated: bool,
    ) -> None:
        """Record one successful read query.

        Only redacted SQL is stored; parameter *values* are never accepted
        by this method by design (only their count).
        """
        entry: Dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "fingerprint": fingerprint(query),
            "preview": redact_query(query)[:500],
            "param_count": int(param_count),
            "row_count": int(row_count),
            "truncated": bool(truncated),
        }
        with self._lock:
            self._entries.append(entry)
        if self._persist_path:
            self._persist_entry(entry)

    def recent(self, limit: int = 20) -> List[Dict[str, Any]]:
        """Return the most recent *limit* entries, oldest-first."""
        limit = max(1, min(int(limit), self._max))
        with self._lock:
            snapshot = list(self._entries)
        if self._persist_path:
            persisted = self._read_persisted(limit)
            if persisted:
                return persisted
        return snapshot[-limit:]

    # ------------------------------------------------------------------
    # Persistence helpers
    # ------------------------------------------------------------------

    def _init_persist(self) -> None:
        assert self._persist_path is not None
        self._persist_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with sqlite3.connect(str(self._persist_path)) as conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS query_history (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts TEXT NOT NULL,
                        fingerprint TEXT NOT NULL,
                        preview TEXT NOT NULL,
                        param_count INTEGER NOT NULL,
                        row_count INTEGER NOT NULL,
                        truncated INTEGER NOT NULL
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_qh_ts "
                    "ON query_history(ts)"
                )
                conn.commit()
        except sqlite3.Error:
            # Persistence is best-effort; fall back to memory-only.
            self._persist_path = None

    def _persist_entry(self, entry: Dict[str, Any]) -> None:
        assert self._persist_path is not None
        try:
            with sqlite3.connect(str(self._persist_path)) as conn:
                conn.execute(
                    "INSERT INTO query_history "
                    "(ts, fingerprint, preview, param_count, row_count, truncated) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        entry["timestamp"],
                        entry["fingerprint"],
                        entry["preview"],
                        entry["param_count"],
                        entry["row_count"],
                        1 if entry["truncated"] else 0,
                    ),
                )
                conn.execute(
                    "DELETE FROM query_history WHERE id NOT IN "
                    "(SELECT id FROM query_history ORDER BY id DESC LIMIT ?)",
                    (self._max,),
                )
                conn.commit()
        except sqlite3.Error:
            pass

    def _read_persisted(self, limit: int) -> List[Dict[str, Any]]:
        assert self._persist_path is not None
        try:
            with sqlite3.connect(str(self._persist_path)) as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    "SELECT ts, fingerprint, preview, param_count, "
                    "row_count, truncated FROM query_history "
                    "ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
                return [
                    {
                        "timestamp": r["ts"],
                        "fingerprint": r["fingerprint"],
                        "preview": r["preview"],
                        "param_count": r["param_count"],
                        "row_count": r["row_count"],
                        "truncated": bool(r["truncated"]),
                    }
                    for r in reversed(rows)
                ]
        except sqlite3.Error:
            return []