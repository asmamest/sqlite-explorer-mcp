"""JSON/CSV export with spreadsheet-injection protection."""
import csv
import io
import json
from typing import Any, Dict, List

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _sanitize_csv_cell(value: Any) -> str:
    if value is None:
        return ""
    s = str(value)
    if s.startswith(_FORMULA_PREFIXES):
        return "'" + s  # neutralise formula on open
    return s


def to_json(rows: List[Dict[str, Any]]) -> str:
    return json.dumps(rows, default=str, ensure_ascii=False)


def to_csv(rows: List[Dict[str, Any]]) -> str:
    if not rows:
        return ""
    columns = list(rows[0].keys())
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=columns, extrasaction="ignore")
    w.writeheader()
    for row in rows:
        w.writerow({k: _sanitize_csv_cell(row.get(k)) for k in columns})
    return buf.getvalue()