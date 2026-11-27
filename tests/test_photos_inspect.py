"""Tests for the read-only photo database inspector. The connection is a fake:
no real database is ever contacted, and all rows here are invented."""

import pytest

from jukebox.__main__ import main
from jukebox.photos import inspect_photo_db

FORBIDDEN_PREFIXES = ("INSERT", "UPDATE", "DELETE", "CREATE", "DROP", "ALTER")

# Rows as the catalog queries return them (invented layout).
COLUMN_ROWS = [
    ("public", "pictures", "clip_vec", 512, 1200),
    ("public", "pictures", "text_vec", 768, 1180),
    ("archive", "scans", "vec", -1, -1),  # no declared dimension, never analyzed
]
INDEX_ROWS = [
    ("pictures", "pictures_clip_idx", "vector_cosine_ops"),
    ("pictures", "pictures_text_idx", "vector_l2_ops"),
]


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self._rows = []

    def execute(self, sql, params=None):
        self.conn.statements.append(sql)
        if "pg_attribute" in sql:
            self._rows = COLUMN_ROWS
        elif "pg_index" in sql:
            self._rows = INDEX_ROWS
        else:
            self._rows = []

    def fetchall(self):
        return list(self._rows)

    def close(self):
        pass


class FakeConnection:
    def __init__(self):
        self.statements = []
        self.autocommit = False
        self.closed = False

    def cursor(self):
        return FakeCursor(self)

    def close(self):
        self.closed = True


def run_inspect():
    conn = FakeConnection()
    seen = {}

    def connect(dsn):
        seen["dsn"] = dsn
        return conn

    result = inspect_photo_db("fake-dsn", connect=connect)
    return result, conn, seen


def test_inspect_uses_read_only_transaction():
    _, conn, seen = run_inspect()
    assert seen["dsn"] == "fake-dsn"
    assert conn.statements[0].strip().lower() == "set default_transaction_read_only = on"
    assert conn.autocommit is True  # so the SET applies to every later statement
    assert len(conn.statements) > 1
    for sql in conn.statements[1:]:
        assert sql.lstrip().upper().startswith("SELECT"), sql
    for sql in conn.statements:
        assert not sql.lstrip().upper().startswith(FORBIDDEN_PREFIXES), sql
    assert conn.closed


def test_inspect_returns_vector_columns_and_opclasses():
    result, _, _ = run_inspect()
    assert set(result) == {"vector_columns", "index_opclasses"}
    assert result["vector_columns"] == [
        {"schema": "public", "table": "pictures", "column": "clip_vec",
         "dim": 512, "approx_rows": 1200},
        {"schema": "public", "table": "pictures", "column": "text_vec",
         "dim": 768, "approx_rows": 1180},
        {"schema": "archive", "table": "scans", "column": "vec",
         "dim": None, "approx_rows": 0},
    ]
    assert result["index_opclasses"] == [
        {"table": "pictures", "index": "pictures_clip_idx", "opclass": "vector_cosine_ops"},
        {"table": "pictures", "index": "pictures_text_idx", "opclass": "vector_l2_ops"},
    ]


def test_inspect_closes_connection_when_a_query_fails():
    conn = FakeConnection()

    def boom(sql, params=None):
        raise RuntimeError("catalog unavailable")

    conn.cursor = lambda: type("C", (), {"execute": staticmethod(boom), "close": lambda s: None})()
    with pytest.raises(RuntimeError):
        inspect_photo_db("fake-dsn", connect=lambda dsn: conn)
    assert conn.closed


def test_cli_inspect_photos_without_dsn_exits_nonzero(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("JUKEBOX_DB", str(tmp_path / "music.db"))
    monkeypatch.delenv("JUKEBOX_PG_DSN", raising=False)
    code = main(["inspect-photos"])
    err = capsys.readouterr().err
    assert code != 0
    assert "JUKEBOX_PG_DSN" in err
    assert "Traceback" not in err
