"""Bounded query history. In-memory by default; optional persistence.

Timestamps are UTC ISO-8601 strings.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional


class QueryHistory:
    def __init__(self, max_entries: int = 100, persist_path: Optional[Path] = None):
        self._max = max(1, int(max_entries))
        self._entries: Deque[Dict[str, Any]] = deque(maxlen=self._max)
        self._lock = threading.Lock()
        self._persist_path = persist_path or (
            Path(os.environ["SQLITE_HISTORY_PATH"])
            if os.environ.get("SQLITE_HISTORY_PATH")
            else None
        )
        if self._persist_path:
            self._init_persist()

    def _init_persist(self) -> None:
        self._persist_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(str(self._persist_path)) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS query_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    query TEXT NOT NULL,
                    param_count INTEGER NOT NULL,
                    row_count INTEGER NOT NULL,
                    truncated INTEGER NOT NULL
                )
                """
            )
            conn.commit()

    def record(
        self,
        query: str,
        param_count: int,
        row_count: int,
        truncated: bool,
    ) -> None:
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "query": query,
            "param_count": param_count,
            "row_count": row_count,
            "truncated": bool(truncated),
        }
        with self._lock:
            self._entries.append(entry)
        if self._persist_path:
            try:
                with sqlite3.connect(str(self._persist_path)) as conn:
                    conn.execute(
                        "INSERT INTO query_history(ts, query, param_count, "
                        "row_count, truncated) VALUES (?, ?, ?, ?, ?)",
                        (
                            entry["timestamp"],
                            entry["query"],
                            param_count,
                            row_count,
                            1 if truncated else 0,
                        ),
                    )
                    # keep the persisted table bounded as well
                    conn.execute(
                        "DELETE FROM query_history WHERE id NOT IN "
                        "(SELECT id FROM query_history ORDER BY id DESC LIMIT ?)",
                        (self._max,),
                    )
                    conn.commit()
            except sqlite3.Error:
                # Persistence is best-effort; never fail the query.
                pass

    def recent(self, limit: int = 20) -> List[Dict[str, Any]]:
        limit = max(1, min(int(limit), self._max))
        with self._lock:
            items = list(self._entries)
        if self._persist_path:
            try:
                with sqlite3.connect(str(self._persist_path)) as conn:
                    conn.row_factory = sqlite3.Row
                    rows = conn.execute(
                        "SELECT ts, query, param_count, row_count, truncated "
                        "FROM query_history ORDER BY id DESC LIMIT ?",
                        (limit,),
                    ).fetchall()
                    return [
                        {
                            "timestamp": r["ts"],
                            "query": r["query"],
                            "param_count": r["param_count"],
                            "row_count": r["row_count"],
                            "truncated": bool(r["truncated"]),
                        }
                        for r in rows
                    ]
            except sqlite3.Error:
                pass
        return list(reversed(items[-limit:]))