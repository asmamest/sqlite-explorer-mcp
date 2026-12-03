"""Schema inspection, caching, and optional natural-language enrichment."""
from __future__ import annotations

from importlib.resources import path
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
import threading
from typing import Any, Dict, List, Optional

from src.sqlite_explorer_mcp.safety import TableNotFoundError, open_read_only, quote_identifier


@dataclass
class ColumnInfo:
    name: str
    type: str
    notnull: bool
    dflt_value: Optional[str]
    pk: int  # 0 = not PK, >0 = position in PK
    description: Optional[str] = None


@dataclass
class TableInfo:
    name: str
    columns: List[ColumnInfo] = field(default_factory=list)
    foreign_keys: List[Dict[str, Any]] = field(default_factory=list)
    description: Optional[str] = None


class SchemaCache:
    """Caches schema for one database file. Not thread-safe by design —
    the MCP server is single-request-at-a-time from the client's view."""

    def __init__(self, db_path: Path, descriptions_path: Optional[Path] = None):
        self.db_path = db_path
        self.descriptions_path = descriptions_path
        self._tables: Optional[Dict[str, TableInfo]] = None
        self._descriptions: Dict[str, str] = {}
        self._load_descriptions()
        self._lock = threading.Lock()

    # -- descriptions ---------------------------------------------------
    def _load_descriptions(self) -> None:
        # Prefer env var if explicitly configured; else the passed path.
        raw = os.environ.get("SQLITE_SCHEMA_DESCRIPTIONS")
        path = Path(raw) if raw else self.descriptions_path
        if not path:
            return
        if not path.exists():
            # Missing file is not an error — documented behaviour.
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as e:
            raise ValueError(
                f"Invalid schema descriptions file {path}: {e}"
            ) from e
        tables = data.get("tables") or {}
        if not isinstance(tables, dict):
            raise ValueError("Schema descriptions 'tables' must be an object")
        self._descriptions = {str(k): str(v) for k, v in tables.items()}

    def _describe_table(self, name: str) -> Optional[str]:
        return self._descriptions.get(name)

    def _describe_column(self, table: str, column: str) -> Optional[str]:
        return self._descriptions.get(f"{table}.{column}")

    # -- load / invalidate ---------------------------------------------
    def invalidate(self) -> None:
        self._tables = None

    def load(self) -> Dict[str, TableInfo]:
        with self._lock:
            if self._tables is not None:
                return self._tables
        if self._tables is not None:
            return self._tables
        tables: Dict[str, TableInfo] = {}
        with open_read_only(self.db_path) as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
            names = [r["name"] for r in cur.fetchall()]
            for name in names:
                info = TableInfo(name=name, description=self._describe_table(name))
                cur.execute(f"PRAGMA table_info({quote_identifier(name)})")
                for row in cur.fetchall():
                    info.columns.append(
                        ColumnInfo(
                            name=row["name"],
                            type=row["type"] or "",
                            notnull=bool(row["notnull"]),
                            dflt_value=row["dflt_value"],
                            pk=int(row["pk"]),
                            description=self._describe_column(name, row["name"]),
                        )
                    )
                cur.execute(f"PRAGMA foreign_key_list({quote_identifier(name)})")
                for row in cur.fetchall():
                    info.foreign_keys.append(
                        {
                            "id": row["id"],
                            "seq": row["seq"],
                            "table": row["table"],
                            "from": row["from"],
                            "to": row["to"],
                            "on_update": row["on_update"],
                            "on_delete": row["on_delete"],
                        }
                    )
                tables[name] = info
        self._tables = tables
        return tables

    def require_table(self, name: str) -> TableInfo:
        tables = self.load()
        if name not in tables:
            raise TableNotFoundError(f"Table '{name}' does not exist")
        return tables[name]