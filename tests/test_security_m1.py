import pytest


@pytest.mark.parametrize("query,params,expected", [
    ("SELECT * FROM customers WHERE id = ?", [1], True),
    ("SELECT * FROM customers WHERE id = ?", [], False),
    ("SELECT * FROM customers WHERE name = '?' AND id = ?", [1], True),
    ("SELECT * FROM customers WHERE id = ? -- ? is placeholder", [1], True),
    ("SELECT * FROM customers WHERE id = ?1", [1], True),
    ("SELECT * FROM customers WHERE id = ?", [1, 2], False),
])
def test_validate_query_parameter_binding(client, query, params, expected):
    result = client.validate_query(query, params)
    assert result["valid"] is expected
    if not expected:
        assert result["errors"]


def test_query_length_rejected(client):
    long_q = "SELECT * FROM customers WHERE name = '" + "a" * 20_000 + "'"
    with pytest.raises(client.ValidationError):
        client.read_query(long_q)


def test_csv_formula_injection_blocked(client):
    # Insert a row whose name begins with '=' via raw connection
    import sqlite3
    with sqlite3.connect(client.DB_PATH) as c:
        c.execute("INSERT INTO customers(name) VALUES ('=cmd|calc')")
        c.commit()
    res = client.export_query_results(
        "SELECT name FROM customers WHERE name LIKE '=%'", "csv"
    )
    assert res["content"].splitlines()[1].startswith("'=")


def test_history_redacts_literals(client):
    client.read_query("SELECT * FROM customers WHERE email = 'secret@x.com'")
    h = client.get_query_history(limit=5)
    entry = h["entries"][-1]
    assert "secret@x.com" not in entry["preview"]
    assert "fingerprint" in entry