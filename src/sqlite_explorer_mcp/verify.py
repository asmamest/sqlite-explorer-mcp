"""Verification complete du serveur SQLite Explorer MCP.

Ce script teste les 9 tools directement sur la DB configuree.
Il repond a la question : "est-ce que le serveur fait ce qu'il doit ?"

Usage:
    $env:SQLITE_DB_PATH = "$PWD\demo.db"
    python verify.py
"""
import json
import os
import sys
from pathlib import Path

# Force des chemins absolus pour eviter toute ambiguite
BASE = Path(__file__).parent.resolve()
DB = BASE / "demo.db"
DESC = BASE / "schema_descriptions.json"

os.environ["SQLITE_DB_PATH"] = str(DB)
if DESC.exists():
    os.environ["SQLITE_SCHEMA_DESCRIPTIONS"] = str(DESC)

print(f"DB path      : {DB}")
print(f"DB exists    : {DB.exists()}")
print(f"DB size      : {DB.stat().st_size} bytes" if DB.exists() else "")
print(f"Descriptions : {DESC} ({'OK' if DESC.exists() else 'absent'})")
print()

import sqlite_explorer as se

PASS = "\u2705"
FAIL = "\u274c"

def check(name, fn):
    try:
        result = fn()
        print(f"{PASS} {name}")
        return True, result
    except Exception as e:
        print(f"{FAIL} {name} -- {type(e).__name__}: {e}")
        return False, None

ok = []

# 1. La DB contient les bonnes tables
success, tables = check("list_tables", se.list_tables)
ok.append(success)
if success:
    expected = {"customers", "orders", "products", "order_items"}
    got = set(tables)
    if expected == got:
        print(f"   {PASS} tables attendues : {sorted(expected)}")
    else:
        print(f"   {FAIL} tables inattendues : {sorted(got)} (attendues : {sorted(expected)})")
        ok[-1] = False

# 2. describe_table fonctionne
success, desc = check("describe_table('orders')", lambda: se.describe_table("orders"))
ok.append(success)
if success:
    names = {c["name"] for c in desc}
    print(f"   colonnes : {sorted(names)}")

# 3. read_query fonctionne
success, rows = check(
    "read_query('SELECT * FROM customers')",
    lambda: se.read_query("SELECT * FROM customers")
)
ok.append(success)
if success:
    print(f"   {len(rows)} lignes : {[r['name'] for r in rows]}")

# 4. validate_query OK
success, v = check(
    "validate_query('SELECT * FROM customers')",
    lambda: se.validate_query("SELECT * FROM customers")
)
ok.append(success and v.get("valid") is True)

# 5. validate_query rejette une ecriture
success, v = check(
    "validate_query('DELETE FROM customers') -> invalide",
    lambda: se.validate_query("DELETE FROM customers")
)
ok.append(success and v.get("valid") is False)

# 6. read_query rejette une ecriture
def _should_raise():
    se.read_query("DELETE FROM customers")
    raise AssertionError("DELETE aurait du etre bloque")
try:
    _should_raise()
    print(f"{FAIL} read_query('DELETE') aurait du lever")
    ok.append(False)
except (se.ValidationError, se.PermissionDeniedError) as e:
    print(f"{PASS} read_query('DELETE') bloque -- {type(e).__name__}")
    ok.append(True)

# 7. discover_schema_for_question avec les vrais noms
success, d = check(
    "discover_schema_for_question('customers and orders')",
    lambda: se.discover_schema_for_question("customers and orders")
)
ok.append(success and len(d.get("tables", [])) >= 2)

# 8. suggest_joins trouve la FK declaree
success, j = check(
    "suggest_joins(['orders','customers'])",
    lambda: se.suggest_joins(["orders", "customers"])
)
declared = [x for x in j.get("joins", []) if x.get("relationship") == "declared"] if success else []
ok.append(success and len(declared) >= 1)
if declared:
    print(f"   {PASS} jointure declaree : {declared[0]['join_clause']}")

# 9. export CSV
success, e = check(
    "export_query_results('SELECT * FROM customers','csv')",
    lambda: se.export_query_results("SELECT * FROM customers", "csv")
)
ok.append(success and e.get("row_count") == 2)

# 10. export JSON
success, e = check(
    "export_query_results('SELECT * FROM customers','json')",
    lambda: se.export_query_results("SELECT * FROM customers", "json")
)
ok.append(success and e.get("row_count") == 2)

# 11. history
success, h = check("get_query_history(5)", lambda: se.get_query_history(5))
ok.append(success)

# 12. enriched schema
success, s = check("get_enriched_schema()", se.get_enriched_schema)
ok.append(success and "customers" in s.get("tables", {}))

# Resultat
print()
total = len(ok)
passed = sum(ok)
print(f"=== {passed}/{total} verifications reussies ===")
if passed == total:
    print(f"{PASS} Le serveur MCP est pleinement fonctionnel.")
    sys.exit(0)
else:
    print(f"{FAIL} Certaines verifications ont echoue.")
    sys.exit(1)