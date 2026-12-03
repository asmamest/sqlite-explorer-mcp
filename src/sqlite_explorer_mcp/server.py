"""SQLite Explorer MCP Server

Preserves the original public tools (read_query, list_tables,
describe_table) with identical signatures, and adds agent-oriented
tools (discover_schema_for_question, suggest_joins, validate_query,
export_query_results, get_query_history, get_enriched_schema).

Security model:
- All DB access via open_read_only() (URI mode=ro + authorizer +
  trusted_schema=OFF).
- Only single SELECT/WITH/EXPLAIN statements accepted.
- Write keywords anywhere in the (comment/literal-stripped) query
  are rejected — this blocks ``WITH x AS (DELETE ...) SELECT ...``.
- row_limit is enforced by wrapping the user query in a subquery with
  LIMIT n+1 internally, so inner LIMITs cannot bypass it.
"""
from __future__ import annotations

import csv
import io
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastmcp import FastMCP

from src.sqlite_explorer_mcp.history import QueryHistory
from src.sqlite_explorer_mcp.safety import (
    PermissionDeniedError,
    SQLiteExplorerError,
    TableNotFoundError,
    ValidationError,
    assert_read_only,
    assert_single_statement,
    open_read_only,
    quote_identifier,
    safe_execute,
)
from src.sqlite_explorer_mcp.schema import SchemaCache

# ---------------------------------------------------------------------------
# Server setup
# ---------------------------------------------------------------------------

mcp = FastMCP("SQLite Explorer", log_level="CRITICAL")

if "SQLITE_DB_PATH" not in os.environ:
    raise ValueError("SQLITE_DB_PATH environment variable must be set")
DB_PATH = Path(os.environ["SQLITE_DB_PATH"])

_schema_cache: Optional[SchemaCache] = None
_history: Optional[QueryHistory] = None


def _get_schema() -> SchemaCache:
    global _schema_cache
    if _schema_cache is None:
        _schema_cache = SchemaCache(DB_PATH)
    return _schema_cache


def _get_history() -> QueryHistory:
    global _history
    if _history is None:
        max_entries = int(os.environ.get("SQLITE_HISTORY_MAX", "100"))
        _history = QueryHistory(max_entries=max_entries)
    return _history



@mcp.tool()
def read_query(
    query: str,
    params: Optional[List[Any]] = None,
    fetch_all: bool = True,
    row_limit: int = 1000,
) -> List[Dict[str, Any]]:
    """Execute a read-only query on the database.

    Args:
        query: SELECT SQL query to execute.
        params: Optional positional parameters for the query.
        fetch_all: If True, returns up to ``row_limit`` rows. If False,
            returns at most one row.
        row_limit: Maximum rows (default 1000, must be positive).

    Returns:
        List of dictionaries containing the query results.
    """
    limit = 1 if not fetch_all else row_limit
    rows, truncated = safe_execute(DB_PATH, query, params, limit)
    _get_history().record(query, len(params or []), len(rows), truncated)
    return rows


@mcp.tool()
def list_tables() -> List[str]:
    """List all user tables in the database, sorted by name."""
    with open_read_only(DB_PATH) as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
        return [row["name"] for row in cur.fetchall()]


@mcp.tool()
def describe_table(table_name: str) -> List[Dict[str, Any]]:
    """Return ``PRAGMA table_info`` for ``table_name``.

    Args:
        table_name: Name of the table to describe.

    Returns:
        List of dicts with keys: cid, name, type, notnull, dflt_value, pk.
    """
    info = _get_schema().require_table(table_name)
    return [
        {
            "cid": idx,
            "name": c.name,
            "type": c.type,
            "notnull": 1 if c.notnull else 0,
            "dflt_value": c.dflt_value,
            "pk": c.pk,
            "description": c.description,
        }
        for idx, c in enumerate(info.columns)
    ]



def _tokenize(text: str) -> List[str]:
    """Lowercase alphanumeric tokenizer with lightweight stemming.
    """
    import re

    tokens = re.findall(r"[A-Za-z0-9]+", text.lower())
    stop = {
        "the", "a", "an", "of", "to", "and", "or", "for", "in", "on",
        "with", "by", "is", "are", "what", "which", "how", "many",
        "show", "me", "list", "all", "from", "that", "this", "those",
        "these", "get", "find", "give", "return", "who", "when", "where",
        "was", "were", "be", "been", "being", "have", "has", "had", "do",
        "does", "did", "can", "could", "should", "would", "will", "shall",
        "may", "might", "must", "i", "you", "we", "they", "he", "she", "it",
    }
    stem = lambda t: t[:-1] if len(t) > 3 and t.endswith("s") else t
    return [stem(t) for t in tokens if t not in stop]


def _score_match(question_tokens: set, name: str, description: Optional[str]) -> int:
    """Score a table/column name plus optional description against tokens.
    """
    score = 0
    name_lower = name.lower()
    name_tokens = set(_tokenize(name)) | {name_lower}
    for tok in question_tokens:
        if tok == name_lower:
            score += 10
        elif tok in name_tokens:
            score += 10
        elif tok in name_lower:
            score += 3
    if description:
        desc_tokens = set(_tokenize(description))
        for tok in question_tokens:
            if tok in desc_tokens:
                score += 2
    return score


@mcp.tool()
def discover_schema_for_question(
    question: str, top_k: int = 8
) -> Dict[str, Any]:
    """Rank schema elements likely relevant to a natural-language question.

    This is a *heuristic* helper. It never claims certainty: every hit
    is labelled with ``match_type`` of ``"exact"`` or ``"heuristic"``.

    Args:
        question: The natural-language question the agent wants to answer.
        top_k: Maximum number of tables/columns to return (1–50).

    Returns:
        Dict with keys:
          - question: echoed question
          - tables: ranked list of {table, score, match_type, description}
          - columns: ranked list of
              {table, column, type, score, match_type, description}
          - note: human-readable disclaimer about heuristic ranking
    """
    top_k = max(1, min(int(top_k), 50))
    if not question or not question.strip():
        raise ValidationError("question must be a non-empty string")

    tokens = set(_tokenize(question))
    if not tokens:
        raise ValidationError("question contains no searchable tokens")

    tables = _get_schema().load()
    table_hits: List[Dict[str, Any]] = []
    column_hits: List[Dict[str, Any]] = []

    for tname, tinfo in tables.items():
        t_score = _score_match(tokens, tname, tinfo.description)
        if t_score > 0:
            table_hits.append(
                {
                    "table": tname,
                    "score": t_score,
                    "match_type": (
                        "exact" if tname.lower() in question.lower() else "heuristic"
                    ),
                    "description": tinfo.description,
                }
            )
        for col in tinfo.columns:
            c_score = _score_match(tokens, col.name, col.description)
            if c_score > 0:
                column_hits.append(
                    {
                        "table": tname,
                        "column": col.name,
                        "type": col.type,
                        "score": c_score,
                        "match_type": (
                            "exact"
                            if col.name.lower() in question.lower()
                            else "heuristic"
                        ),
                        "description": col.description,
                    }
                )

    table_hits.sort(key=lambda r: (-r["score"], r["table"]))
    column_hits.sort(key=lambda r: (-r["score"], r["table"], r["column"]))

    return {
        "question": question,
        "tables": table_hits[:top_k],
        "columns": column_hits[:top_k],
        "note": (
            "Scores are heuristic word-overlap measures; 'exact' means the "
            "name appeared verbatim in the question. Always verify against "
            "get_enriched_schema() before generating SQL."
        ),
    }


@mcp.tool()
def suggest_joins(table_names: List[str]) -> Dict[str, Any]:
    """Suggest JOIN conditions between the requested tables.

    Distinguishes:
      * ``declared`` — backed by a FOREIGN KEY constraint.
      * ``inferred`` — shared column name heuristic; NOT guaranteed.

    Args:
        table_names: Two or more table names to analyse. Must exist.

    Returns:
        Dict with keys:
          - tables: echoed list
          - joins: list of
              {source_table, source_column, target_table, target_column,
               relationship, confidence, join_clause}
            where relationship ∈ {"declared", "inferred"},
            confidence ∈ {"high", "medium", "low"}.
          - warnings: list of strings (e.g. missing FK metadata).
    """
    if not isinstance(table_names, list) or len(table_names) < 2:
        raise ValidationError("table_names must be a list of at least two tables")
    if len(set(table_names)) != len(table_names):
        raise ValidationError("table_names must not contain duplicates")

    cache = _get_schema()
    tables = {name: cache.require_table(name) for name in table_names}

    joins: List[Dict[str, Any]] = []
    warnings: List[str] = []
    seen_pairs: set = set()

    # --- declared FKs -------------------------------------------------
    for src_name, src in tables.items():
        for fk in src.foreign_keys:
            if fk["table"] not in tables:
                continue
            target_col = fk["to"] or _pk_name(tables[fk["table"]])
            if target_col is None:
                warnings.append(
                    f"FK on {src_name}.{fk['from']} targets "
                    f"{fk['table']} with no explicit column and no single "
                    f"primary key; skipping."
                )
                continue
            key = (src_name, fk["from"], fk["table"], target_col)
            if key in seen_pairs:
                continue
            seen_pairs.add(key)
            joins.append(
                {
                    "source_table": src_name,
                    "source_column": fk["from"],
                    "target_table": fk["table"],
                    "target_column": target_col,
                    "relationship": "declared",
                    "confidence": "high",
                    "join_clause": (
                        f"{quote_identifier(src_name)}."
                        f"{quote_identifier(fk['from'])} = "
                        f"{quote_identifier(fk['table'])}."
                        f"{quote_identifier(target_col)}"
                    ),
                }
            )

    # --- heuristic FK-shaped columns ---------------------------------
    # A column is "FK-shaped" if it is not the table's own PK and either
    # ends in `_id` or matches `<other_table_singular>_id`.
    declared = {(j["source_table"], j["source_column"]) for j in joins}
    declared |= {(j["target_table"], j["target_column"]) for j in joins}

    def _pk_col(tinfo) -> Optional[str]:
        pk_cols = [c for c in tinfo.columns if c.pk > 0]
        return pk_cols[0].name if len(pk_cols) == 1 else None

    for src_name, src in tables.items():
        src_pk = _pk_col(src)
        for col in src.columns:
            if col.pk > 0:
                continue
            if not (col.name.endswith("_id") or col.name.lower() == "id"):
                continue
            for tgt_name, tgt in tables.items():
                if tgt_name == src_name:
                    continue
                tgt_pk = _pk_col(tgt)
                # Candidate target columns: the target's PK, or a column
                # literally named `id`, or a matching `<singular>_id`.
                candidates = []
                if tgt_pk and tgt_pk == "id":
                    candidates.append(("id", "medium"))
                for tc in tgt.columns:
                    if tc.pk > 0 and tc.name == col.name:
                        candidates.append((tc.name, "medium"))
                    elif tc.name == "id" and col.name.endswith("_id"):
                        # e.g. orders.customer_id -> customers.id
                        prefix = col.name[: -len("_id")]
                        if tgt_name.rstrip("s") == prefix.rstrip("s"):
                            candidates.append((tc.name, "medium"))
                for tgt_col, conf in candidates:
                    if (src_name, col.name) in declared:
                        continue
                    key = (src_name, col.name, tgt_name, tgt_col)
                    if key in seen_pairs:
                        continue
                    seen_pairs.add(key)
                    joins.append(
                        {
                            "source_table": src_name,
                            "source_column": col.name,
                            "target_table": tgt_name,
                            "target_column": tgt_col,
                            "relationship": "inferred",
                            "confidence": conf,
                            "join_clause": (
                                f"{quote_identifier(src_name)}."
                                f"{quote_identifier(col.name)} = "
                                f"{quote_identifier(tgt_name)}."
                                f"{quote_identifier(tgt_col)}"
                            ),
                        }
                    )

    # --- shared-name heuristic (low confidence) ----------------------
    for i, a in enumerate(table_names):
        for b in table_names[i + 1 :]:
            a_cols = {c.name.lower(): c for c in tables[a].columns if not c.pk}
            for c in tables[b].columns:
                if c.pk:
                    continue
                lc = c.name.lower()
                if lc in a_cols and lc not in ("id", "created_at", "updated_at", "name"):
                    key = (a, a_cols[lc].name, b, c.name)
                    if key in seen_pairs:
                        continue
                    seen_pairs.add(key)
                    joins.append(
                        {
                            "source_table": a,
                            "source_column": a_cols[lc].name,
                            "target_table": b,
                            "target_column": c.name,
                            "relationship": "inferred",
                            "confidence": "low",
                            "join_clause": (
                                f"{quote_identifier(a)}."
                                f"{quote_identifier(a_cols[lc].name)} = "
                                f"{quote_identifier(b)}."
                                f"{quote_identifier(c.name)}"
                            ),
                        }
                    )

    return {
        "tables": table_names,
        "joins": joins,
        "warnings": warnings,
        "note": (
            "'declared' joins are backed by FOREIGN KEY constraints. "
            "'inferred' joins are name-based heuristics and MUST be "
            "verified before use in production SQL."
        ),
    }


def _pk_name(tinfo) -> Optional[str]:
    pk_cols = [c for c in tinfo.columns if c.pk > 0]
    return pk_cols[0].name if len(pk_cols) == 1 else None


@mcp.tool()
def validate_query(
    query: str, params: Optional[List[Any]] = None
) -> Dict[str, Any]:
    """Validate a SQL query without returning data.

    Runs the same safety gates as ``read_query`` and additionally calls
    ``EXPLAIN QUERY PLAN`` against the database so syntax / missing-table
    errors are surfaced before the agent commits to execution.

    Parameter binding is validated by SQLite's own parser, not by counting
    ``?`` characters — this correctly handles ``?`` inside string literals,
    inside comments, and numbered placeholders such as ``?1``.

    Args:
        query: The SQL query to validate.
        params: Optional positional parameters (values are never executed
            against user data; only the binding count/type is checked).

    Returns:
        Dict with keys:
          - valid: bool
          - errors: list of {code, message}
          - warnings: list of strings
          - plan: optional list of EXPLAIN QUERY PLAN rows
    """
    errors: List[Dict[str, str]] = []
    warnings: List[str] = []

    # --- 1. Structural gates (cheap, deterministic) --------------------
    try:
        check_query_length(query)
        stmt = assert_single_statement(query)
        assert_read_only(stmt)
    except SQLiteExplorerError as e:
        errors.append({"code": type(e).__name__, "message": str(e)})
        return {
            "valid": False,
            "errors": errors,
            "warnings": warnings,
            "plan": None,
        }

    # --- 2. SQLite-native validation via EXPLAIN QUERY PLAN ------------
    # Letting SQLite parse and bind the statement gives us:
    #   - correct placeholder counting (handles '?', -- ?, ?1, etc.)
    #   - correct syntax errors
    #   - correct missing-table / missing-column errors
    plan_rows: List[Dict[str, Any]] = []
    try:
        with open_read_only(DB_PATH) as conn:
            cur = conn.cursor()
            cur.execute(f"EXPLAIN QUERY PLAN {stmt}", list(params or []))
            plan_rows = [dict(r) for r in cur.fetchall()]
    except sqlite3.ProgrammingError as exc:
        # "Incorrect number of bindings supplied. The current statement
        # uses 1, and there are 0 supplied." → parameter binding issue.
        errors.append(
            {"code": "ParameterBindingError", "message": str(exc)}
        )
    except sqlite3.OperationalError as exc:
        msg = str(exc).lower()
        if "interrupted" in msg:
            errors.append({"code": "QueryTimeout", "message": str(exc)})
        elif "no such table" in msg:
            errors.append({"code": "TableNotFound", "message": str(exc)})
        elif "no such column" in msg:
            errors.append({"code": "ColumnNotFound", "message": str(exc)})
        else:
            errors.append({"code": "SQLiteError", "message": str(exc)})
    except sqlite3.DatabaseError as exc:
        # Catch-all for other database-level errors (corrupt file, etc.).
        errors.append({"code": "SQLiteError", "message": str(exc)})
    except SQLiteExplorerError as exc:
        errors.append({"code": type(exc).__name__, "message": str(exc)})

    return {
        "valid": not errors,
        "errors": errors,
        "warnings": warnings,
        "plan": plan_rows or None,
    }



@mcp.tool()
def export_query_results(
    query: str,
    output_format: str = "json",
    params: Optional[List[Any]] = None,
    row_limit: int = 1000,
) -> Dict[str, Any]:
    """Run a read-only query and return serialised results inline.

    The serialised payload is returned in the response — nothing is
    written to the server filesystem.

    Args:
        query: SELECT/WITH SQL query.
        output_format: ``"json"`` or ``"csv"`` (case-insensitive).
        params: Optional positional parameters.
        row_limit: Maximum rows to return (default 1000).

    Returns:
        Dict with keys:
          - format
          - content: serialised string
          - row_count
          - truncated
          - columns: column names (in order)
    """
    fmt = (output_format or "").lower()
    if fmt not in ("json", "csv"):
        raise ValidationError(
            f"output_format must be 'json' or 'csv', got {output_format!r}"
        )
    rows, truncated = safe_execute(DB_PATH, query, params, row_limit)
    _get_history().record(query, len(params or []), len(rows), truncated)

    columns: List[str] = list(rows[0].keys()) if rows else []
    if fmt == "json":
        content = json.dumps(rows, default=str, ensure_ascii=False)
    else:
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=columns, extrasaction="ignore")
        if columns:
            writer.writeheader()
        writer.writerows(rows)
        content = buf.getvalue()

    return {
        "format": fmt,
        "content": content,
        "row_count": len(rows),
        "truncated": truncated,
        "columns": columns,
    }


@mcp.tool()
def get_query_history(limit: int = 20) -> Dict[str, Any]:
    """Return recent successful read queries.

    Sensitive parameter *values* are never stored — only the count of
    parameters is kept. History is in-memory by default (cleared on
    server restart) and bounded; set ``SQLITE_HISTORY_PATH`` to a file
    path and ``SQLITE_HISTORY_MAX`` to enable bounded persistence.

    Args:
        limit: Number of entries to return (1–max configured).

    Returns:
        Dict with keys ``entries`` and ``storage`` ("memory" | "file").
    """
    if limit < 1:
        raise ValidationError("limit must be a positive integer")
    entries = _get_history().recent(limit)
    return {
        "entries": entries,
        "storage": "file" if os.environ.get("SQLITE_HISTORY_PATH") else "memory",
        "note": (
            "In-memory history is cleared when the MCP server restarts. "
            "Parameter values are never stored."
        ),
    }


@mcp.tool()
def get_enriched_schema() -> Dict[str, Any]:
    """Return the full schema with optional natural-language descriptions.

    Descriptions are loaded from ``SQLITE_SCHEMA_DESCRIPTIONS`` (a JSON
    file path) using this shape::

        {"tables": {
           "customers": "Stores customer information",
           "orders.customer_id": "Identifier of the customer who placed the order"
        }}

    If no descriptions file is configured, the tool still works —
    every ``description`` field is simply ``None``.

    Returns:
        Dict with keys:
          - tables: {table_name: {description, columns: [...]}}
          - descriptions_configured: bool
    """
    cache = _get_schema()
    tables = cache.load()
    payload: Dict[str, Any] = {}
    for tname, tinfo in tables.items():
        payload[tname] = {
            "description": tinfo.description,
            "columns": [
                {
                    "name": c.name,
                    "type": c.type,
                    "notnull": c.notnull,
                    "dflt_value": c.dflt_value,
                    "pk": c.pk,
                    "description": c.description,
                }
                for c in tinfo.columns
            ],
            "foreign_keys": tinfo.foreign_keys,
        }
    return {
        "tables": payload,
        "descriptions_configured": bool(os.environ.get("SQLITE_SCHEMA_DESCRIPTIONS")),
    }


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def main() -> None:
    """CLI entry point for `sqlite-explorer-mcp` command."""
    mcp.run()
    
if __name__ == "__main__":
    mcp.run()