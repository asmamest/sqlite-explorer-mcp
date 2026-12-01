import os
import sqlite3
import tempfile
from pathlib import Path

import pytest


@pytest.fixture()
def sample_db(tmp_path: Path) -> Path:
    db = tmp_path / "sample.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE customers (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            email TEXT UNIQUE
        );
        CREATE TABLE orders (
            id INTEGER PRIMARY KEY,
            customer_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            total_cents INTEGER NOT NULL,
            FOREIGN KEY (customer_id) REFERENCES customers(id)
        );
        CREATE TABLE products (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            price_cents INTEGER NOT NULL
        );
        CREATE TABLE order_items (
            order_id INTEGER NOT NULL,
            product_id INTEGER NOT NULL,
            qty INTEGER NOT NULL,
            PRIMARY KEY (order_id, product_id),
            FOREIGN KEY (order_id) REFERENCES orders(id),
            FOREIGN KEY (product_id) REFERENCES products(id)
        );
        INSERT INTO customers(name, email) VALUES
            ('Alice', 'alice@example.com'),
            ('Bob',   'bob@example.com');
        INSERT INTO orders(customer_id, status, total_cents) VALUES
            (1, 'paid', 1999),
            (2, 'pending', 500);
        INSERT INTO products(name, price_cents) VALUES
            ('Widget', 1999),
            ('Gadget', 500);
        """
    )
    conn.commit()
    conn.close()
    return db


@pytest.fixture()
def client(sample_db: Path, monkeypatch):
    """Import the MCP module fresh against the sample DB."""
    monkeypatch.setenv("SQLITE_DB_PATH", str(sample_db))
    # Ensure clean module-level caches per test.
    import importlib
    import sys

    for mod in ("sqlite_explorer", "schema", "history", "safety"):
        sys.modules.pop(mod, None)
    import sqlite_explorer as se

    importlib.reload(se)
    return se