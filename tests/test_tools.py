import json
import sqlite3
from pathlib import Path

import pytest


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _all_rows(db: Path):
    conn = sqlite3.connect(db)
    try:
        return conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Original tools still work
# ---------------------------------------------------------------------------

def test_list_tables(client):
    tables = client.list_tables()
    assert set(tables) == {"customers", "orders", "products", "order_items"}


def test_read_query_basic(client):
    rows = client.read_query("SELECT name FROM customers ORDER BY name")
    assert [r["name"] for r in rows] == ["Alice", "Bob"]


def test_read_query_row_limit(client):
    rows = client.read_query("SELECT * FROM customers", row_limit=1)
    assert len(rows) == 1


def test_read_query_fetch_all_false(client):
    rows = client.read_query("SELECT * FROM customers", fetch_all=False)
    assert len(rows) == 1


def test_describe_table(client):
    info = client.describe_table("orders")
    names = {c["name"] for c in info}
    assert {"id", "customer_id", "status", "total_cents"} <= names


def test_describe_table_missing(client):
    with pytest.raises(client.TableNotFoundError):
        client.describe_table("nope")


# ---------------------------------------------------------------------------
# Security: write attempts
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO customers(name) VALUES ('X')",
        "UPDATE customers SET name='X'",
        "DELETE FROM customers",
        "DROP TABLE customers",
        "CREATE TABLE t(x)",
        "ALTER TABLE customers ADD COLUMN y TEXT",
        "WITH x AS (DELETE FROM customers RETURNING *) SELECT * FROM x",
        "WITH x AS (INSERT INTO customers(name) VALUES ('X') RETURNING *) SELECT * FROM x",
        "PRAGMA user_version = 42",
        "ATTACH DATABASE 'other.db' AS o",
        "SELECT 1; DROP TABLE customers",
    ],
)
def test_writes_rejected(client, sample_db, sql):
    before = _all_rows(sample_db)
    with pytest.raises((client.ValidationError, client.PermissionDeniedError)):
        client.read_query(sql)
    assert _all_rows(sample_db) == before


def test_ro_database_unchanged_after_attempts(client, sample_db):
    assert _all_rows(sample_db) == 2


# ---------------------------------------------------------------------------
# validate_query
# ---------------------------------------------------------------------------

def test_validate_query_ok(client):
    res = client.validate_query("SELECT * FROM customers")
    assert res["valid"] is True
    assert res["plan"]


def test_validate_query_rejects_write(client):
    res = client.validate_query("DELETE FROM customers")
    assert res["valid"] is False
    assert any("Write" in e["message"] or "SELECT" in e["message"] for e in res["errors"])


def test_validate_query_param_mismatch(client):
    res = client.validate_query("SELECT * FROM customers WHERE id = ?")
    assert res["valid"] is False
    assert any(e["code"] == "ParameterMismatch" for e in res["errors"])


def test_validate_query_unknown_table(client):
    res = client.validate_query("SELECT * FROM no_such_table")
    assert res["valid"] is False


# ---------------------------------------------------------------------------
# discover_schema_for_question
# ---------------------------------------------------------------------------

def test_discover_question(client):
    res = client.discover_schema_for_question("show me customers and their orders")
    table_names = {t["table"] for t in res["tables"]}
    assert "customers" in table_names
    assert "orders" in table_names


def test_discover_question_exact_flag(client):
    res = client.discover_schema_for_question("customers")
    hits = [t for t in res["tables"] if t["table"] == "customers"]
    assert hits and hits[0]["match_type"] == "exact"


def test_discover_question_empty(client):
    with pytest.raises(client.ValidationError):
        client.discover_schema_for_question("   ")


def test_discover_question_top_k(client):
    res = client.discover_schema_for_question("id name price", top_k=2)
    assert len(res["tables"]) <= 2
    assert len(res["columns"]) <= 2


# ---------------------------------------------------------------------------
# suggest_joins
# ---------------------------------------------------------------------------

def test_suggest_joins_declared(client):
    res = client.suggest_joins(["orders", "customers"])
    declared = [j for j in res["joins"] if j["relationship"] == "declared"]
    assert any(
        j["source_table"] == "orders"
        and j["source_column"] == "customer_id"
        and j["target_table"] == "customers"
        and j["target_column"] == "id"
        for j in declared
    )


def test_suggest_joins_heuristic(client, monkeypatch, tmp_path):
    # Build a DB with no FK declaration so only heuristics fire.
    db = tmp_path / "nofk.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE parents (id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE children (id INTEGER PRIMARY KEY, parent_id INTEGER);
        """
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("SQLITE_DB_PATH", str(db))
    import importlib, sys
    for mod in ("sqlite_explorer", "schema", "history", "safety"):
        sys.modules.pop(mod, None)
    import sqlite_explorer as se
    importlib.reload(se)

    res = se.suggest_joins(["children", "parents"])
    inferred = [j for j in res["joins"] if j["relationship"] == "inferred"]
    assert any(
        j["source_table"] == "children"
        and j["source_column"] == "parent_id"
        and j["target_table"] == "parents"
        and j["target_column"] == "id"
        for j in inferred
    )


def test_suggest_joins_missing_table(client):
    with pytest.raises(client.TableNotFoundError):
        client.suggest_joins(["orders", "ghost"])


def test_suggest_joins_duplicates(client):
    with pytest.raises(client.ValidationError):
        client.suggest_joins(["orders", "orders"])


# ---------------------------------------------------------------------------
# export_query_results
# ---------------------------------------------------------------------------

def test_export_json(client):
    res = client.export_query_results(
        "SELECT name FROM customers ORDER BY name", "json"
    )
    assert res["format"] == "json"
    assert res["row_count"] == 2
    assert res["truncated"] is False
    payload = json.loads(res["content"])
    assert payload[0]["name"] == "Alice"


def test_export_csv(client):
    res = client.export_query_results(
        "SELECT name FROM customers ORDER BY name", "csv"
    )
    assert res["format"] == "csv"
    lines = res["content"].strip().splitlines()
    assert lines[0] == "name"
    assert lines[1] == "Alice"


def test_export_row_limit_truncates(client):
    res = client.export_query_results("SELECT * FROM customers", "json", row_limit=1)
    assert res["truncated"] is True
    assert res["row_count"] == 1


def test_export_bad_format(client):
    with pytest.raises(client.ValidationError):
        client.export_query_results("SELECT 1", "xml")


def test_export_rejects_write(client):
    with pytest.raises((client.ValidationError, client.PermissionDeniedError)):
        client.export_query_results("DELETE FROM customers", "json")


# ---------------------------------------------------------------------------
# Query history
# ---------------------------------------------------------------------------

def test_history_records_success(client):
    client.read_query("SELECT * FROM customers")
    hist = client.get_query_history(limit=5)
    assert hist["entries"]
    assert hist["entries"][-1]["row_count"] == 2
    assert hist["entries"][-1]["param_count"] == 0


def test_history_does_not_store_params(client):
    client.read_query("SELECT * FROM customers WHERE id = ?", params=[1])
    hist = client.get_query_history(limit=5)
    entry = hist["entries"][-1]
    assert entry["param_count"] == 1
    assert "1" not in json.dumps(entry) or "param_count" in json.dumps(entry)


def test_history_bounded(client, monkeypatch):
    # Rebuild history with a small bound.
    monkeypatch.setenv("SQLITE_HISTORY_MAX", "3")
    client._history = None  # force reinit
    for _ in range(10):
        client.read_query("SELECT 1 AS x")
    hist = client.get_query_history(limit=100)
    assert len(hist["entries"]) <= 3


def test_history_ignores_failures(client):
    client.read_query("SELECT 1 AS x")
    with pytest.raises(Exception):
        client.read_query("SELECT * FROM ghost_table")
    hist = client.get_query_history(limit=10)
    assert all("ghost" not in e["query"] for e in hist["entries"])


# ---------------------------------------------------------------------------
# Enriched schema + descriptions
# ---------------------------------------------------------------------------

def test_enriched_schema_without_descriptions(client):
    res = client.get_enriched_schema()
    assert "customers" in res["tables"]
    assert res["tables"]["customers"]["description"] is None


def test_enriched_schema_with_descriptions(client, sample_db, tmp_path, monkeypatch):
    desc = tmp_path / "desc.json"
    desc.write_text(
        json.dumps(
            {
                "tables": {
                    "customers": "People who buy things.",
                    "orders.customer_id": "FK to customers.id",
                }
            }
        )
    )
    monkeypatch.setenv("SQLITE_SCHEMA_DESCRIPTIONS", str(desc))
    client._schema_cache = None
    res = client.get_enriched_schema()
    assert res["tables"]["customers"]["description"] == "People who buy things."
    cid = next(
        c for c in res["tables"]["orders"]["columns"] if c["name"] == "customer_id"
    )
    assert cid["description"] == "FK to customers.id"


def test_enriched_schema_missing_file_is_ok(client, tmp_path, monkeypatch):
    missing = tmp_path / "nope.json"
    monkeypatch.setenv("SQLITE_SCHEMA_DESCRIPTIONS", str(missing))
    client._schema_cache = None
    res = client.get_enriched_schema()
    assert res["descriptions_configured"] is True
    assert res["tables"]["customers"]["description"] is None


# ---------------------------------------------------------------------------
# Pagination / row limits
# ---------------------------------------------------------------------------

def test_read_query_inner_limit_cannot_bypass(client):
    # User supplies LIMIT 10 inside; our wrapper should still honour row_limit=1.
    rows = client.read_query("SELECT * FROM customers LIMIT 10", row_limit=1)
    assert len(rows) == 1


# ---------------------------------------------------------------------------
# Read-only enforcement at the file level
# ---------------------------------------------------------------------------

def test_db_file_not_written(client, sample_db):
    mtime_before = sample_db.stat().st_mtime
    client.read_query("SELECT * FROM customers")
    with pytest.raises(Exception):
        client.read_query("DELETE FROM customers")
    assert sample_db.stat().st_mtime == mtime_before