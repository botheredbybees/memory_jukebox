"""Tests for the photo source. Connections are fakes: no real database is ever
contacted, and every row, path and DSN here is invented."""

import datetime as dt
import sys
import types

import pytest

from jukebox.llm import UnusableReply
from jukebox.photos import (
    FakePhotoSource,
    PgPhotoSource,
    PhotoHit,
    PhotoSource,
    PhotoSourceUnavailable,
    _connect,
)

FORBIDDEN_PREFIXES = ("INSERT", "UPDATE", "DELETE", "CREATE", "DROP", "ALTER")
DSN = "host=secret-marker dbname=secret-marker password=secret-marker"
DRIVER_TEXT = "secret-marker driver complaint"


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.closed = False
        self.close_error = None

    def execute(self, sql, params=None):
        if self.conn.fail_on and self.conn.fail_on in sql:
            raise RuntimeError(DRIVER_TEXT)
        self.conn.statements.append((sql, params))

    def fetchall(self):
        return list(self.conn.rows)

    def close(self):
        self.closed = True
        if self.close_error:
            raise self.close_error


class FakeConnection:
    def __init__(self, rows=(), fail_on=None):
        self.rows = rows
        self.fail_on = fail_on
        self.statements = []
        self.autocommit = False
        self.closed = False
        self.cursors = []
        self.cursor_close_error = None
        self.close_error = None

    def cursor(self):
        cur = FakeCursor(self)
        cur.close_error = self.cursor_close_error
        self.cursors.append(cur)
        return cur

    def close(self):
        self.closed = True
        if self.close_error:
            raise self.close_error


def make_source(rows=(), fail_on=None):
    conn = FakeConnection(rows, fail_on)
    calls = []

    def connect(dsn):
        calls.append(dsn)
        return conn

    return PgPhotoSource(DSN, connect=connect), conn, calls


# (id, rel_path, event_date, content, keywords, similarity)
ROW_A = (11, "2019/beach/img_001.jpg", dt.datetime(2019, 1, 5, 10, 30, tzinfo=dt.timezone.utc),
         "Two kites over a pale beach.", ["kite", "beach"], 0.91)
ROW_B = (7, "2018/hills/img_002.jpg", "2018-03-01T08:00:00+00:00",
         "A fence at dawn.", None, 0.83)
ROW_C = (3, None, None, "A blurred corridor.", {"not": "a list"}, 0.5)


# ---- FakePhotoSource ----

def hit(pid, sim):
    return PhotoHit(pid, f"{pid}.jpg", None, f"photo {pid}", [], sim)


def test_fake_source_returns_at_most_k():
    src = FakePhotoSource([hit("a", 0.1), hit("b", 0.9), hit("c", 0.5)])
    assert len(src.nearest([1.0], 2)) == 2
    assert len(src.nearest([1.0], 10)) == 3


def test_fake_source_sorts_best_first_and_ignores_vector():
    src = FakePhotoSource([hit("a", 0.1), hit("b", 0.9), hit("c", 0.5)])
    assert [h.photo_id for h in src.nearest([0.3, 0.4], 2)] == ["b", "c"]
    assert [h.photo_id for h in src.nearest([9.0], 3)] == ["b", "c", "a"]


def test_fake_source_satisfies_protocol():
    src: PhotoSource = FakePhotoSource([])
    assert src.nearest([1.0], 3) == []


# ---- PgPhotoSource: statements ----

def test_pg_source_sets_read_only_session():
    src, conn, calls = make_source([ROW_A])
    src.nearest([0.5, 0.25], 3)
    assert calls == [DSN]
    assert conn.autocommit is True  # set before the SETs, so they stick
    assert conn.statements[0][0].strip().lower() == "set default_transaction_read_only = on"


def test_pg_source_statement_order_and_hnsw_settings():
    src, conn, _ = make_source([ROW_A])
    src.nearest([0.5, 0.25], 3)
    sqls = [s.strip().lower() for s, _ in conn.statements]
    assert sqls[0] == "set default_transaction_read_only = on"
    assert sqls[1] == "set hnsw.iterative_scan = relaxed_order"
    assert sqls[2] == "set hnsw.ef_search = 200"
    assert len(sqls) == 4
    assert sqls[3].startswith("select")


def test_pg_source_issues_only_set_and_one_select():
    src, conn, _ = make_source([ROW_A, ROW_B])
    src.nearest([0.5, 0.25], 3)
    sqls = [s for s, _ in conn.statements]
    kinds = [s.lstrip().upper().split()[0] for s in sqls]
    assert kinds == ["SET", "SET", "SET", "SELECT"]
    for sql in sqls:
        assert not sql.lstrip().upper().startswith(FORBIDDEN_PREFIXES), sql


def test_pg_source_binds_vector_twice_and_limit_never_interpolates():
    src, conn, _ = make_source([ROW_A])
    src.nearest([0.5, 1, -2.25], 7)
    sql, params = conn.statements[-1]
    assert params == ("[0.5,1.0,-2.25]", "[0.5,1.0,-2.25]", 7)
    assert sql.count("%s::vector") == 2
    assert "LIMIT %s" in sql
    assert "0.5" not in sql and "2.25" not in sql
    assert "<=>" in sql
    assert "ORDER BY" in sql


def test_pg_source_set_statements_have_no_params():
    src, conn, _ = make_source([ROW_A])
    src.nearest([0.5], 1)
    assert all(p is None for _, p in conn.statements[:3])


# ---- PgPhotoSource: row mapping ----

def test_pg_source_maps_rows_in_order():
    src, _, _ = make_source([ROW_A, ROW_B, ROW_C])
    hits = src.nearest([0.5], 3)
    assert [h.photo_id for h in hits] == ["11", "7", "3"]
    a, b, c = hits
    assert a == PhotoHit("11", "2019/beach/img_001.jpg", "2019-01-05T10:30:00+00:00",
                         "Two kites over a pale beach.", ["kite", "beach"], 0.91)
    assert b.taken_at == "2018-03-01T08:00:00+00:00"  # already a string
    assert b.tags == []  # null keywords
    assert c.rel_path == ""  # null rel_path is kept, the page can still show the text
    assert c.taken_at is None
    assert c.tags == []  # non-array keywords
    assert all(isinstance(h.similarity, float) for h in hits)


def test_pg_source_stringifies_tags():
    row = (1, "p.jpg", None, "d", ["a", 2], 0.4)
    src, _, _ = make_source([row])
    assert src.nearest([0.5], 1)[0].tags == ["a", "2"]


# ---- PgPhotoSource: validation ----

@pytest.mark.parametrize("k", [0, -1, True, 2.0, "5", None])
def test_pg_source_rejects_bad_k(k):
    src, _, calls = make_source([ROW_A])
    with pytest.raises(ValueError):
        src.nearest([0.5], k)
    assert calls == []


@pytest.mark.parametrize("vector", [[], None, [float("nan")], ["x"], [True], "abc"])
def test_pg_source_bad_vector_makes_no_connection(vector):
    src, _, calls = make_source([ROW_A])
    with pytest.raises(UnusableReply):
        src.nearest(vector, 3)
    assert calls == []


# ---- PgPhotoSource: failures ----

def assert_clean_unavailable(exc_info, name):
    msg = str(exc_info.value)
    assert msg == f"photo database unavailable ({name})"
    assert "secret-marker" not in msg
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__ is True


def test_connection_error_becomes_unavailable_without_leaking():
    def connect(dsn):
        raise ConnectionError(f"could not connect using {dsn}")

    src = PgPhotoSource(DSN, connect=connect)
    with pytest.raises(PhotoSourceUnavailable) as ei:
        src.nearest([0.5], 3)
    assert_clean_unavailable(ei, "ConnectionError")


def test_missing_driver_becomes_unavailable(monkeypatch):
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *a, **kw):
        if name == "psycopg2":
            raise ModuleNotFoundError("No module named 'psycopg2'")
        return real_import(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(PhotoSourceUnavailable) as ei:
        PgPhotoSource(DSN).nearest([0.5], 3)
    assert_clean_unavailable(ei, "ModuleNotFoundError")


@pytest.mark.parametrize("fail_on", ["SET default_transaction", "SET hnsw.ef_search", "SELECT"])
def test_driver_error_becomes_unavailable_and_closes(fail_on):
    src, conn, _ = make_source([ROW_A], fail_on=fail_on)
    with pytest.raises(PhotoSourceUnavailable) as ei:
        src.nearest([0.5], 3)
    assert_clean_unavailable(ei, "RuntimeError")
    assert conn.closed
    assert all(c.closed for c in conn.cursors)


@pytest.mark.parametrize("bad_row", [
    (1, "p.jpg", None, "d", [], "not-a-number"),
    (1, "p.jpg"),  # too short
])
def test_malformed_row_becomes_unavailable_and_closes(bad_row):
    src, conn, _ = make_source([bad_row])
    with pytest.raises(PhotoSourceUnavailable) as ei:
        src.nearest([0.5], 3)
    assert str(ei.value).startswith("photo database unavailable (")
    assert "secret-marker" not in str(ei.value)
    assert conn.closed
    assert all(c.closed for c in conn.cursors)


def test_connection_and_cursor_closed_on_success():
    src, conn, _ = make_source([ROW_A])
    src.nearest([0.5], 3)
    assert conn.closed
    assert len(conn.cursors) == 1 and conn.cursors[0].closed


def test_each_call_opens_a_fresh_connection():
    src, _, calls = make_source([ROW_A])
    src.nearest([0.5], 1)
    src.nearest([0.5], 1)
    assert len(calls) == 2


def test_keyboard_interrupt_is_not_swallowed():
    def connect(dsn):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        PgPhotoSource(DSN, connect=connect).nearest([0.5], 3)


# ---- ordering under relaxed_order ----

def test_rows_out_of_order_are_returned_best_first_with_stable_ties():
    rows = [
        (1, "a.jpg", None, "a", [], 0.60),
        (2, "b.jpg", None, "b", [], 0.90),
        (3, "c.jpg", None, "c", [], 0.60),  # ties with row 1, came later
        (4, "d.jpg", None, "d", [], 0.95),
        (5, "e.jpg", None, "e", [], 0.90),  # ties with row 2, came later
    ]
    src, _, _ = make_source(rows)
    assert [h.photo_id for h in src.nearest([0.5], 5)] == ["4", "2", "5", "1", "3"]


# ---- close errors ----

def test_cursor_close_error_on_success_still_returns_hits():
    src, conn, _ = make_source([ROW_A, ROW_B])
    conn.cursor_close_error = OSError("cursor close failed")
    assert [h.photo_id for h in src.nearest([0.5], 3)] == ["11", "7"]
    assert conn.closed  # the connection close was still attempted


def test_connection_close_error_on_success_still_returns_hits():
    src, conn, _ = make_source([ROW_A, ROW_B])
    conn.close_error = OSError("connection close failed")
    assert [h.photo_id for h in src.nearest([0.5], 3)] == ["11", "7"]
    assert conn.closed


def test_close_error_does_not_mask_the_original_failure():
    src, conn, _ = make_source([ROW_A], fail_on="SELECT")
    conn.cursor_close_error = OSError("cursor close failed")
    conn.close_error = OSError("connection close failed")
    with pytest.raises(PhotoSourceUnavailable) as ei:
        src.nearest([0.5], 3)
    assert str(ei.value) == "photo database unavailable (RuntimeError)"
    assert conn.closed and all(c.closed for c in conn.cursors)


def test_both_closes_are_attempted_when_the_first_raises():
    src, conn, _ = make_source([ROW_A])
    conn.cursor_close_error = OSError("cursor close failed")
    src.nearest([0.5], 3)
    assert conn.cursors[0].closed and conn.closed


# ---- connect timeout ----

def test_connect_passes_a_timeout_and_keeps_dsn_first(monkeypatch):
    seen = {}

    def fake_connect(*args, **kwargs):
        seen["args"], seen["kwargs"] = args, kwargs
        return "conn"

    monkeypatch.setitem(sys.modules, "psycopg2", types.SimpleNamespace(connect=fake_connect))
    assert _connect(DSN) == "conn"
    assert seen["args"] == (DSN,)
    assert seen["kwargs"] == {"connect_timeout": 10}
