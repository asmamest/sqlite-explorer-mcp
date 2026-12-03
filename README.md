# SQLite Explorer MCP Server — Agent-Oriented Edition

An MCP (Model Context Protocol) server that gives AI agents **safe, read-only** access to SQLite databases, with built-in tools for natural-language schema discovery, JOIN suggestion, query validation, result export, and bounded query history.

Built on [FastMCP](https://github.com/jlowin/fastmcp). 

---

## Table of Contents

- [Features](#features)
- [Security Model](#security-model)
- [System Requirements](#system-requirements)
- [Installation](#installation)
- [Environment Variables](#environment-variables)
- [MCP Tools](#mcp-tools)
- [Quick Start](#quick-start)
- [Configuration Examples](#configuration-examples)
  - [Claude Desktop](#claude-desktop)
  - [Cline (VS Code)](#cline-vs-code)
- [Project Structure](#project-structure)
- [Example MCP Interactions](#example-mcp-interactions)
- [Testing](#testing)
- [Known Limitations](#known-limitations)
- [License](#license)

---

## Features

### Core tools 

| Tool | Purpose |
|---|---|
| `read_query(query, params=None, fetch_all=True, row_limit=1000)` | Execute a read-only SELECT/WITH query. |
| `list_tables()` | List user tables (sorted). |
| `describe_table(table_name)` | Return `PRAGMA table_info` for one table. |

### Agent-oriented tools (new)

| Tool | Purpose |
|---|---|
| `discover_schema_for_question(question, top_k=8)` | Rank tables/columns likely relevant to a natural-language question. Distinguishes `exact` vs `heuristic` matches. |
| `suggest_joins(table_names)` | Suggest JOIN conditions between tables, separating **declared FKs** (`relationship: "declared"`, `confidence: "high"`) from **name-based inferences** (`relationship: "inferred"`, `confidence: "low"` or `"medium"`). |
| `validate_query(query, params=None)` | Validate SQL syntax, read-only safety, parameter count, and run `EXPLAIN QUERY PLAN`. Returns `{valid, errors, warnings, plan}`. |
| `export_query_results(query, output_format="json", params=None, row_limit=1000)` | Serialise results inline as JSON or CSV. Nothing is written to disk. Reports `truncated`. |
| `get_query_history(limit=20)` | Recent successful read queries. **Parameter values are never stored** — only the parameter count. |
| `get_enriched_schema()` | Full schema with optional natural-language descriptions from a JSON file. |

---

## Security Model

Read-only enforcement is layered:

1. **URI `mode=ro`** — the OS refuses writes even if the process is compromised.
2. **SQLite authorizer callback** — denies `INSERT/UPDATE/DELETE/DDL/ATTACH` and any `PRAGMA` outside an allowlist of introspection pragmas (`table_info`, `foreign_key_list`, `index_list`, `index_info`, `table_xinfo`, `index_xinfo`).
3. **`PRAGMA trusted_schema = OFF`** — prevents malicious triggers from firing on `WITH` queries.
4. **Single-statement gate** — comment- and string-aware scan for `;`. Multiple statements rejected.
5. **Read-only gate** — statement must start with `SELECT`, `WITH`, or `EXPLAIN`; any write keyword anywhere in the (comment-stripped) query is rejected. This blocks `WITH x AS (DELETE …) SELECT * FROM x`.
6. **Row-limit gate** — the user query is wrapped in `SELECT * FROM (…) LIMIT n+1`. Inner `LIMIT` clauses cannot bypass the cap.
7. **Identifier quoting** — all dynamic identifiers pass through `quote_identifier()`.
8. **Parameter binding** — `params` are bound by the SQLite driver. History stores only the parameter **count**, never values.
9. **No filesystem writes** — `export_query_results` returns strings inline.

---

## System Requirements

- **Python** ≥ 3.8
- **SQLite** ≥ 3.31 (for `trusted_schema=OFF`) — older versions silently ignore the pragma; the authorizer still blocks writes.
- **PowerShell** (Windows) or **Bash** (Linux/macOS) — see the companion `EXECUTION_GUIDE_POWERSHELL.md` for Windows-specific commands.

---

## Installation

### 1. Clone and install

```bash
git clone <your-repo-url> sqlite-explorer-fastmcp-server
cd sqlite-explorer-fastmcp-server

python -m venv .venv
# Linux/macOS:
source .venv/bin/activate
# Windows PowerShell:
# .\.venv\Scripts\Activate.ps1

pip install --upgrade pip
pip install -r requirements.txt
```

# 2. Create a demo database

```bash
# Linux/macOS
sqlite3 demo.db < make_demo_db.sql

# Windows PowerShell
sqlite3 demo.db ".read make_demo_db.sql"
```

The demo DB contains four tables: `customers`, `orders`, `products`, `order_items`, with a declared FK `orders.customer_id → customers.id`.

## 3. Verify the installation

```bash
# Linux/macOS
SQLITE_DB_PATH="$PWD/demo.db" python verify.py

# Windows PowerShell
$env:SQLITE_DB_PATH = "$PWD\demo.db"
python verify.py
```

Expected: `=== 12/12 verifications reussies ===`.

## 4. Run the test suite

```bash
pytest -v
```

Expected: `44 passed`.

---

## Environment Variables

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `SQLITE_DB_PATH` | ✅ | — | Path to the SQLite database file. |
| `SQLITE_SCHEMA_DESCRIPTIONS` | ❌ | unset | Path to a JSON file of natural-language descriptions. Missing file is tolerated (descriptions are just null). |
| `SQLITE_HISTORY_MAX` | ❌ | 100 | Maximum number of query-history entries kept. |
| `SQLITE_HISTORY_PATH` | ❌ | unset | If set, persist history to this SQLite file. Otherwise history is in-memory only and cleared on server restart. |

---

## MCP Tools

### `read_query(query, params=None, fetch_all=True, row_limit=1000)`

Executes a read-only query. `fetch_all=False` returns at most one row. `row_limit` is enforced by an outer wrapper; inner `LIMIT` clauses cannot bypass it.

Returns: `List[Dict[str, Any]]`.

### `list_tables()`

Returns: `List[str]` — sorted user table names (excludes `sqlite_*` internals).

### `describe_table(table_name)`

Returns: `List[Dict[str, Any]]` — one dict per column with keys `cid`, `name`, `type`, `notnull`, `dflt_value`, `pk`, `description`.

### `discover_schema_for_question(question, top_k=8)`

Heuristic word-overlap ranking. Not semantic, not embedding-based. Exact token matches score higher than substring matches; description-token matches add a small bonus. Every hit carries `match_type: "exact" | "heuristic"`.

Returns: `{question, tables, columns, note}`.

### `suggest_joins(table_names)`

Walks declared FOREIGN KEY constraints first, then infers FK-shaped columns (`*_id`, `<table>_id`), then shared non-PK column names.

Returns: `{tables, joins, warnings, note}` where each join is:

```json
{
  "source_table": "orders",
  "source_column": "customer_id",
  "target_table": "customers",
  "target_column": "id",
  "relationship": "declared",
  "confidence": "high",
  "join_clause": "\"orders\".\"customer_id\" = \"customers\".\"id\""
}
```

`relationship ∈ {"declared", "inferred"}`. `confidence ∈ {"high", "medium", "low"}`. Never treat an inferred join as guaranteed.

### `validate_query(query, params=None)`

Runs the same gates as `read_query` and additionally `EXPLAIN QUERY PLAN`. Does not fetch rows.

Returns: `{valid: bool, errors: [{code, message}], warnings: [], plan: [...] | null}`.

### `export_query_results(query, output_format="json", params=None, row_limit=1000)`

Runs a read-only query and returns the serialised payload inline.

Returns: `{format, content, row_count, truncated, columns}`.

### `get_query_history(limit=20)`

Returns: `{entries: [{timestamp, query, param_count, row_count, truncated}], storage: "memory"|"file", note}`.

Parameter values are never stored — only the count.

### `get_enriched_schema()`

Returns: `{tables: {name: {description, columns: [...], foreign_keys: [...]}}, descriptions_configured: bool}`.

---

## Quick Start

```bash
# Start the server directly (stdio — waits for an MCP client)
export SQLITE_DB_PATH="$PWD/demo.db"          # bash
# $env:SQLITE_DB_PATH = "$PWD\demo.db"        # PowerShell
python sqlite_explorer.py
```

⚠️ Do not run `python sqlite_explorer.py` interactively. It speaks JSON-RPC over stdin/stdout — use an MCP client (Claude Desktop, Cline, or `examples/client_demo.py`).

```bash
# Minimal MCP client
python examples/client_demo.py
```

---

## Configuration Examples

### Claude Desktop

```bash
fastmcp install sqlite_explorer.py --name "SQLite Explorer" -e SQLITE_DB_PATH="$PWD/demo.db" -e SQLITE_SCHEMA_DESCRIPTIONS="$PWD/schema_descriptions.json"
```

Or manually, in `%APPDATA%\Claude\claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "sqlite-explorer": {
      "command": "C:\\Users\\<you>\\Desktop\\Sqlite-explorer-fastmcp-server\\venv\\Scripts\\python.exe",
      "args": ["sqlite_explorer.py"],
      "cwd": "C:\\Users\\<you>\\Desktop\\Sqlite-explorer-fastmcp-server",
      "env": {
        "SQLITE_DB_PATH": "C:\\Users\\<you>\\Desktop\\Sqlite-explorer-fastmcp-server\\demo.db",
        "SQLITE_SCHEMA_DESCRIPTIONS": "C:\\Users\\<you>\\Desktop\\Sqlite-explorer-fastmcp-server\\schema_descriptions.json"
      }
    }
  }
}
```

Always use absolute paths and double backslashes in JSON. Restart Claude Desktop after editing.

### Cline (VS Code)

Edit `cline_mcp_settings.json` (Cline sidebar → ✎ "Edit MCP Settings"):

```json
{
  "mcpServers": {
    "sqlite-explorer": {
      "command": "C:\\Users\\<you>\\Desktop\\Sqlite-explorer-fastmcp-server\\venv\\Scripts\\python.exe",
      "args": ["sqlite_explorer.py"],
      "cwd": "C:\\Users\\<you>\\Desktop\\Sqlite-explorer-fastmcp-server",
      "env": {
        "SQLITE_DB_PATH": "C:\\Users\\<you>\\Desktop\\Sqlite-explorer-fastmcp-server\\demo.db"
      }
    }
  }
}
```

### Schema descriptions file

`schema_descriptions.example.json` shows the expected shape:

```json
{
  "tables": {
    "customers": "Stores customer information, one row per person.",
    "orders": "Contains customer purchases, one row per order.",
    "orders.customer_id": "Identifier of the customer who placed the order.",
    "products.price_cents": "Unit price in cents."
  }
}
```

Point `SQLITE_SCHEMA_DESCRIPTIONS` at a copy of this file to enable enrichment. Missing file is tolerated — the tool still works with `description: null`.

💡 Tip (Windows): `Set-Content -Encoding UTF8` on PowerShell 5.1 writes a BOM. The server reads descriptions with `utf-8-sig`, so BOMs are fine. To strip them anyway:

```powershell
$json = Get-Content schema_descriptions.json -Raw
[System.IO.File]::WriteAllText("$PWD\schema_descriptions.json", $json, [System.Text.UTF8Encoding]::new($false))
```

---

## Project Structure

```
sqlite-explorer-fastmcp-server/
├── sqlite_explorer.py          # MCP server: all @mcp.tool() entry points
├── safety.py                   # Connection, authorizer, single-statement, identifiers
├── schema.py                   # SchemaCache + optional descriptions loader
├── history.py                  # Bounded query history (in-memory or file)
├── verify.py                   # 12-point functional verification script
├── make_demo_db.sql            # Demo schema + seed data
├── schema_descriptions.example.json
├── requirements.txt
├── pytest.ini
├── README.md
├── examples/
│   └── client_demo.py          # Minimal MCP stdio client
└── tests/
    ├── conftest.py             # Temporary DB fixture + module reload
    └── test_tools.py           # 44 tests (security, joins, exports, history, …)
```

---

## Example MCP Interactions

### 1. Discover the schema for a question

```
User → discover_schema_for_question("show me customers and their orders")
Server →
{
  "question": "show me customers and their orders",
  "tables": [
    {"table": "customers", "score": 10, "match_type": "exact", "description": "Stores customer information…"},
    {"table": "orders",    "score": 10, "match_type": "exact", "description": "Contains customer purchases…"}
  ],
  "columns": [
    {"table": "orders", "column": "customer_id", "type": "INTEGER", "score": 10, "match_type": "exact", "description": "Identifier of the customer…"}
  ],
  "note": "Scores are heuristic word-overlap measures…"
}
```

### 2. Suggest joins

```
User → suggest_joins(["orders", "customers"])
Server →
{
  "tables": ["orders", "customers"],
  "joins": [{
    "source_table": "orders", "source_column": "customer_id",
    "target_table": "customers", "target_column": "id",
    "relationship": "declared", "confidence": "high",
    "join_clause": "\"orders\".\"customer_id\" = \"customers\".\"id\""
  }],
  "warnings": [],
  "note": "'declared' joins are backed by FOREIGN KEY constraints…"
}
```

### 3. Validate before executing

```
User → validate_query("SELECT * FROM customers WHERE id = ?", params=[1])
Server →
{
  "valid": true,
  "errors": [],
  "warnings": [],
  "plan": [{"id": 2, "parent": 0, "detail": "SEARCH customers USING INTEGER PRIMARY KEY (rowid=?)"}]
}
```

### 4. Reject a write

```
User → read_query("WITH x AS (DELETE FROM customers RETURNING *) SELECT * FROM x")
Server → PermissionDeniedError: Write keywords are not permitted inside read-only queries
```

### 5. Export results inline

```
User → export_query_results("SELECT name FROM customers ORDER BY name", "csv")
Server →
{
  "format": "csv",
  "content": "name\r\nAlice\r\nBob\r\n",
  "row_count": 2,
  "truncated": false,
  "columns": ["name"]
}
```

### 6. Inspect history

```
User → get_query_history(limit=3)
Server →
{
  "entries": [
    {"timestamp": "2026-12-03T12:00:00+00:00", "query": "SELECT name FROM customers ORDER BY name", "param_count": 0, "row_count": 2, "truncated": false}
  ],
  "storage": "memory",
  "note": "In-memory history is cleared when the MCP server restarts. Parameter values are never stored."
}
```

---

## Testing

```bash
# Full suite
pytest -v

# Security tests only
pytest -v -k "write or ro or readonly or security"

# HTML report
pip install pytest-html
pytest -v --html=report.html --self-contained-html
```

The suite uses temporary SQLite databases created by `tests/conftest.py`. No real database is touched. Tests cover:

- Schema discovery (exact and heuristic)
- Declared FK detection and heuristic JOIN inference
- SQL validation (write rejection, parameter mismatch, unknown tables)
- All write vectors: `INSERT`, `UPDATE`, `DELETE`, `DROP`, `CREATE`, `ALTER`, `ATTACH`, `PRAGMA =`, `WITH … DELETE`, `SELECT 1; DROP TABLE`
- Read-only enforcement (DB mtime unchanged, row count unchanged)
- JSON and CSV exports, row-limit truncation
- Query history bounds and parameter non-storage
- Missing / invalid `SQLITE_SCHEMA_DESCRIPTIONS`
- Invalid table and column names
- Inner `LIMIT` cannot bypass `row_limit`

Run `python verify.py` for a 12-point end-to-end check against a real DB.

---

## Known Limitations

- **Natural-language discovery is lexical, not semantic.** `discover_schema_for_question` matches tokens, not meaning. Use the real column/table names in your question, or add descriptions in the same language as your questions. No LLM, no embeddings, by design.
- **Inferred joins are guesses.** Only `relationship: "declared"` joins are backed by FKs. `confidence: "low"/"medium"` inferences must be verified before production use.
- **History is per-process.** In-memory by default and cleared on restart. Multi-worker deployments do not share history unless `SQLITE_HISTORY_PATH` points to a shared file.
- **`trusted_schema=OFF` requires SQLite ≥ 3.31.** Older builds silently ignore it; the authorizer still blocks writes.
- **`SQLITE_DB_PATH` must be set at import time.** The tools are registered against the env-var-configured DB. This preserves compatibility with `fastmcp install`.
- **`validate_query` runs `EXPLAIN QUERY PLAN`.** Can be slow on very large schemas with complex queries.
- **No write access, ever.** This server is intentionally read-only.

---

## License

See `LICENSE` if present. Otherwise, treat this as an internal tool.

Built with ❤️ — Asma MESTAYSSER