"""Shared SQL safety primitives for SQLite Explorer MCP Server.

Centralises:
- read-only connection creation (URI mode=ro + PRAGMA trusted_schema=OFF)
- SQLite authorizer that denies any write / DDL / PRAGMA-mutating operation
- robust single-statement detection (quote- and comment-aware)
- identifier quoting
- shared "safe execute" helper used by both read_query and validate_query
"""
from __future__ import annotations

import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, List, Optional, Sequence, Tuple



import threading
import time
from sqlite3 import Connection

from .errors import ErrorCode, MAX_QUERY_LENGTH, ValidationError

# --- nouveaux réglages ---
QUERY_TIMEOUT_SECONDS = float(os.environ.get("SQLITE_QUERY_TIMEOUT", "30"))
_PROGRESS_INTERVAL = 10_000  # appelé tous les 10k opcodes VM

_SCHEMA_LOCK = threading.Lock()


def _install_timeout(conn: Connection, deadline: float) -> None:
    """Abort the running query once `deadline` (time.monotonic) passes.

    Uses SQLite's progress handler; raises sqlite3.OperationalError which
    we catch and convert to QueryTimeout.
    """
    def _progress() -> int:
        return 1 if time.monotonic() > deadline else 0

    conn.set_progress_handler(_progress, _PROGRESS_INTERVAL)


def _clear_timeout(conn: Connection) -> None:
    conn.set_progress_handler(None, 0)


def check_query_length(query: str) -> None:
    if len(query) > MAX_QUERY_LENGTH:
        raise ValidationError(
            f"Query exceeds {MAX_QUERY_LENGTH} characters "
            f"(got {len(query)}); split into smaller queries."
        )

class SQLiteExplorerError(Exception):
    """Base class for all structured errors raised by the MCP tools."""


class ValidationError(SQLiteExplorerError):
    """The caller supplied an invalid query or parameter."""


class PermissionDeniedError(SQLiteExplorerError):
    """The requested operation is not permitted (write attempt, etc.)."""


class TableNotFoundError(SQLiteExplorerError):
    """A referenced table does not exist."""


# ---------------------------------------------------------------------------
# Single-statement detection
# ---------------------------------------------------------------------------

def _strip_strings_and_comments(sql: str) -> str:
    """Replace string literals and comments with spaces.

    This lets us scan for statement-terminating semicolons and for
    keywords without being fooled by their appearance inside literals
    or comments. Handles:
      - 'single quoted' strings with '' escapes
      - "double quoted" identifiers with "" escapes
      - -- line comments
      - /* block comments */ (not nested; sufficient for SQLite)
    """
    out = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            out.append(" ")
            i += 1
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
        elif ch == '"':
            out.append(" ")
            i += 1
            while i < n:
                if sql[i] == '"':
                    if i + 1 < n and sql[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
        elif ch == '-' and i + 1 < n and sql[i + 1] == '-':
            while i < n and sql[i] != '\n':
                i += 1
            out.append(" ")
        elif ch == '/' and i + 1 < n and sql[i + 1] == '*':
            i += 2
            while i + 1 < n and not (sql[i] == '*' and sql[i + 1] == '/'):
                i += 1
            i += 2
            out.append(" ")
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def assert_single_statement(query: str) -> str:
    """Return the query with a trailing semicolon removed; raise if it
    contains more than one statement.
    """
    stripped = query.strip()
    if not stripped:
        raise ValidationError("Empty query")
    if stripped.endswith(";"):
        stripped = stripped[:-1].rstrip()
    scrubbed = _strip_strings_and_comments(stripped)
    if ";" in scrubbed:
        raise ValidationError("Multiple SQL statements are not allowed")
    return stripped


_READ_ONLY_PREFIXES = ("select", "with", "explain")

_WRITE_KEYWORDS = re.compile(
    r"\b(insert|update|delete|drop|alter|create|replace|attach|detach|"
    r"pragma|vacuum|reindex|truncate|begin|commit|rollback)\b",
    re.IGNORECASE,
)


def assert_read_only(query: str) -> None:
    """Reject queries whose statement is not SELECT/WITH/EXPLAIN.

    Additionally scans the scrubbed query for write keywords that would
    reveal a hidden write inside a WITH clause (e.g.
    ``WITH x AS (DELETE FROM t RETURNING *) SELECT * FROM x``).
    """
    scrubbed = _strip_strings_and_comments(query).strip().lower()
    if not any(scrubbed.startswith(p) for p in _READ_ONLY_PREFIXES):
        raise ValidationError(
            "Only SELECT queries (including WITH clauses) are allowed for safety"
        )
    # A `WITH ... SELECT` is fine; a `WITH ... INSERT/UPDATE/DELETE` is not.
    if _WRITE_KEYWORDS.search(scrubbed):
        raise PermissionDeniedError(
            "Write keywords are not permitted inside read-only queries"
        )


# ---------------------------------------------------------------------------
# Identifier quoting
# ---------------------------------------------------------------------------

def quote_identifier(name: str) -> str:
    """Quote a SQLite identifier. Rejects embedded NUL and newlines."""
    if not isinstance(name, str) or not name:
        raise ValidationError("Identifier must be a non-empty string")
    if "\x00" in name or "\n" in name:
        raise ValidationError(f"Identifier contains illegal characters: {name!r}")
    # SQLite identifier quoting: wrap in double quotes and double any
    # embedded double quotes.
    return '"' + name.replace('"', '""') + '"'


# ---------------------------------------------------------------------------
# Connection + authorizer
# ---------------------------------------------------------------------------

_DENIED_ACTIONS = {
    sqlite3.SQLITE_INSERT,
    sqlite3.SQLITE_UPDATE,
    sqlite3.SQLITE_DELETE,
    sqlite3.SQLITE_ALTER_TABLE,
    sqlite3.SQLITE_CREATE_INDEX,
    sqlite3.SQLITE_CREATE_TABLE,
    sqlite3.SQLITE_CREATE_TRIGGER,
    sqlite3.SQLITE_CREATE_VIEW,
    sqlite3.SQLITE_CREATE_VTABLE,
    sqlite3.SQLITE_DROP_INDEX,
    sqlite3.SQLITE_DROP_TABLE,
    sqlite3.SQLITE_DROP_TRIGGER,
    sqlite3.SQLITE_DROP_VIEW,
    sqlite3.SQLITE_DROP_VTABLE,
    sqlite3.SQLITE_PRAGMA,
    sqlite3.SQLITE_ATTACH,
    sqlite3.SQLITE_DETACH,
    sqlite3.SQLITE_REINDEX,
}

# PRAGMAs that are safe to read (query-only) — the authorizer only sees
# them if the engine invokes the callback; PRAGMA without a value is a
# read. We allow query-only PRAGMAs and deny setter PRAGMAs.
_READ_ONLY_PRAGMAS = {
    "table_info",
    "table_xinfo",
    "foreign_key_list",
    "index_list",
    "index_info",
    "index_xinfo",
}

def _authorizer(action, arg1, arg2, dbname, source):  # noqa: D401
    """SQLite authorizer: deny everything that can mutate the DB.

    PRAGMA handling: only an allowlist of schema-introspection pragmas
    is permitted. These are always read-only — ``table_info``,
    ``foreign_key_list``, etc. take an identifier argument (``arg2``)
    but never mutate the database. All other pragmas (including
    ``user_version = 42``, ``journal_mode = wal``, ``writable_schema``)
    are denied.
    """
    if action == sqlite3.SQLITE_PRAGMA:
        # arg1 may occasionally include a trailing '=' for setter
        # pragmas on some SQLite builds — strip it defensively.
        pragma_name = (arg1 or "").lower().rstrip("=")
        if pragma_name in _READ_ONLY_PRAGMAS:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY
    if action in _DENIED_ACTIONS:
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


@contextmanager
def open_read_only(db_path: Path) -> Iterator[sqlite3.Connection]:
    """Open a strictly read-only connection to *db_path*.

    Uses URI ``mode=ro`` so even if our authorizer were bypassed the OS
    would refuse writes. Also installs an authorizer and disables
    ``trusted_schema`` (defence in depth against malicious triggers).
    """
    if not db_path.exists():
        raise FileNotFoundError(f"Database not found at: {db_path}")
    uri = f"file:{db_path.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.set_authorizer(_authorizer)
        yield conn
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Shared execution helper
# ---------------------------------------------------------------------------


def safe_execute(
    db_path: Path,
    query: str,
    params: Optional[Sequence[Any]] = None,
    row_limit: int = 1000,
    *,
    add_limit: bool = True,
    timeout_seconds: Optional[float] = None,
) -> Tuple[List[dict], bool]:
    """Execute a validated read-only query.

    Adds:
      - query length check
      - hard timeout via progress handler
      - thread-safe execution (no shared state)
    """
    check_query_length(query)
    if row_limit <= 0:
        raise ValidationError("row_limit must be a positive integer")

    stmt = assert_single_statement(query)
    assert_read_only(stmt)

    effective_limit = row_limit + 1 if add_limit else None
    if add_limit:
        stmt = f"SELECT * FROM ({stmt}) LIMIT {effective_limit}"

    deadline = time.monotonic() + (
        timeout_seconds if timeout_seconds is not None else QUERY_TIMEOUT_SECONDS
    )

    with open_read_only(db_path) as conn:
        _install_timeout(conn, deadline)
        cur = conn.cursor()
        try:
            cur.execute(stmt, list(params or []))
            rows = cur.fetchall()
        except sqlite3.OperationalError as e:
            if "interrupted" in str(e).lower():
                raise ValidationError(
                    f"Query exceeded timeout of {timeout_seconds or QUERY_TIMEOUT_SECONDS}s"
                ) from e
            raise ValidationError(f"SQLite error: {e}") from e
        except sqlite3.ProgrammingError as e:
            # Binding errors (wrong param count/type) surface here.
            raise ValidationError(f"Parameter binding error: {e}") from e
        finally:
            _clear_timeout(conn)

    truncated = False
    if effective_limit is not None and len(rows) >= effective_limit:
        rows = rows[:row_limit]
        truncated = True
    return [dict(r) for r in rows], truncated