"""Read-only access to the photo database (Postgres with the pgvector extension).

`inspect_photo_db` discovers the table layout from the Postgres catalog, and
`PgPhotoSource` finds the photos nearest to a song's embedding. Nothing here
writes to the photo database: the only statements ever issued are three
session SETs and one SELECT.
"""

from dataclasses import dataclass
from typing import Callable, Protocol

from jukebox.llm import validate_vector

# The first statement on every connection. Every later statement is a SELECT.
READ_ONLY_SQL = "SET default_transaction_read_only = on"

# Every pgvector column in a user table. pgvector keeps the declared dimension
# in atttypmod (-1 when the column was declared without one). reltuples is the
# planner's estimate, -1 when the table has never been analyzed.
VECTOR_COLUMNS_SQL = """
SELECT n.nspname, c.relname, a.attname, a.atttypmod, c.reltuples::bigint
FROM pg_attribute a
JOIN pg_class c ON c.oid = a.attrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_type t ON t.oid = a.atttypid
WHERE t.typname = 'vector'
  AND a.attnum > 0
  AND NOT a.attisdropped
  AND c.relkind IN ('r', 'p', 'm')
  AND n.nspname NOT IN ('pg_catalog', 'information_schema')
ORDER BY n.nspname, c.relname, a.attnum
"""

# The operator class of each index over a vector column; it names the distance
# metric (vector_cosine_ops, vector_l2_ops, vector_ip_ops).
INDEX_OPCLASSES_SQL = """
SELECT c.relname, i.relname, oc.opcname
FROM pg_index x
JOIN pg_class c ON c.oid = x.indrelid
JOIN pg_class i ON i.oid = x.indexrelid
JOIN pg_opclass oc ON oc.oid = ANY (x.indclass::oid[])
JOIN pg_type t ON t.oid = oc.opcintype
WHERE t.typname = 'vector'
ORDER BY c.relname, i.relname
"""


def _connect(dsn: str):
    import psycopg2  # imported here so the package works without the driver

    # The timeout stops an unreachable database from blocking a caller (for
    # example a web request) until the operating system gives up.
    return psycopg2.connect(dsn, connect_timeout=10)


def inspect_photo_db(dsn: str, *, connect: Callable | None = None) -> dict:
    """Discover the pgvector columns and vector indexes in the photo database.

    Returns {"vector_columns": [{"schema", "table", "column", "dim", "approx_rows"}],
             "index_opclasses": [{"table", "index", "opclass"}]}.
    `dim` is None when the column has no declared dimension; `approx_rows` is
    0 when Postgres has no estimate yet. `connect(dsn)` is injectable for tests.
    """
    conn = (connect or _connect)(dsn)
    try:
        # Autocommit, so the SET applies to every statement that follows
        # (a SET inside an open transaction would not make that one read-only).
        conn.autocommit = True
        cur = conn.cursor()
        try:
            cur.execute(READ_ONLY_SQL)
            cur.execute(VECTOR_COLUMNS_SQL)
            column_rows = cur.fetchall()
            cur.execute(INDEX_OPCLASSES_SQL)
            index_rows = cur.fetchall()
        finally:
            cur.close()
    finally:
        conn.close()
    return {
        "vector_columns": [
            {
                "schema": schema,
                "table": table,
                "column": column,
                "dim": typmod if typmod > 0 else None,
                "approx_rows": max(int(rows), 0),
            }
            for schema, table, column, typmod, rows in column_rows
        ],
        "index_opclasses": [
            {"table": table, "index": index, "opclass": opclass}
            for table, index, opclass in index_rows
        ],
    }


@dataclass
class PhotoHit:
    """One photo found for a song."""

    photo_id: str
    rel_path: str  # "" when the photo database has no path for it
    taken_at: str | None  # ISO-8601, or None
    description: str
    tags: list[str]
    similarity: float  # 1 - cosine distance; higher is closer


class PhotoSource(Protocol):
    def nearest(self, vector: list[float], k: int) -> list[PhotoHit]:
        """Up to k hits closest to `vector`, best first. A hit is one chunk of a photo, so a
        photo with long text can appear twice; the matcher keeps its best hit."""
        ...


class PhotoSourceUnavailable(Exception):
    """The photo database could not be read. The message never carries the DSN,
    host, query text or driver message."""


# Photos are rows of documents with source_type = 'photo'; their embeddings
# live in document_chunks (usually one chunk per photo, two when its text is over
# 2000 characters, so the query returns one hit per chunk and match_song keeps the best
# hit per photo_id). The HNSW index there uses cosine ops, so `<=>` is the distance and
# similarity = 1 - distance. The vector is a bound parameter (a pgvector text literal),
# never part of the SQL.
NEAREST_SQL = """
SELECT d.id,
       d.metadata->>'rel_path',
       d.event_date,
       d.content,
       d.metadata->'keywords',
       1 - (c.embedding <=> %s::vector) AS similarity
FROM memoir.document_chunks c
JOIN memoir.documents d ON d.id = c.document_id
WHERE d.source_type = 'photo'
ORDER BY c.embedding <=> %s::vector
LIMIT %s
"""

# Photo chunks are about a fifth of the shared HNSW index, so a filtered
# nearest-neighbour query returns too few rows with the defaults. These two
# session settings fix that; they change nothing in the database.
HNSW_SETTINGS_SQL = (
    "SET hnsw.iterative_scan = relaxed_order",
    "SET hnsw.ef_search = 200",
)


def _close_quietly(resource) -> None:
    """Close a cursor or connection. A failing close must not replace the real
    error, or throw away rows already fetched; the resource is being discarded anyway."""
    try:
        resource.close()
    except Exception:
        pass


def _vector_literal(vector: list[float]) -> str:
    return "[" + ",".join(repr(float(x)) for x in vector) + "]"


def _to_hit(row) -> PhotoHit:
    photo_id, rel_path, event_date, content, keywords, similarity = row
    if hasattr(event_date, "isoformat"):
        taken_at = event_date.isoformat()
    else:
        taken_at = None if event_date is None else str(event_date)
    return PhotoHit(
        photo_id=str(photo_id),
        # A photo with no path is still returned: the page can show its description.
        rel_path="" if rel_path is None else str(rel_path),
        taken_at=taken_at,
        description="" if content is None else str(content),
        tags=[str(t) for t in keywords] if isinstance(keywords, list) else [],
        similarity=float(similarity),
    )


class PgPhotoSource:
    """PhotoSource backed by the photo database. Opens a fresh connection per call."""

    def __init__(self, dsn: str, *, connect: Callable | None = None):
        self._dsn = dsn
        self._connect = connect or _connect

    def nearest(self, vector: list[float], k: int) -> list[PhotoHit]:
        if isinstance(k, bool) or not isinstance(k, int) or k < 1:
            raise ValueError("k must be a positive integer")
        literal = _vector_literal(validate_vector(vector))
        try:
            conn = self._connect(self._dsn)
            try:
                # Autocommit, so the SETs apply to the SELECT that follows.
                conn.autocommit = True
                cur = conn.cursor()
                try:
                    cur.execute(READ_ONLY_SQL)
                    for sql in HNSW_SETTINGS_SQL:
                        cur.execute(sql)
                    cur.execute(NEAREST_SQL, (literal, literal, k))
                    rows = cur.fetchall()
                    hits = [_to_hit(row) for row in rows]
                    # relaxed_order lets the index return rows slightly out of
                    # order, and the planner adds no re-sort, so sort here
                    # (stable: ties keep database order).
                    return sorted(hits, key=lambda h: h.similarity, reverse=True)
                finally:
                    _close_quietly(cur)
            finally:
                _close_quietly(conn)
        except Exception as exc:
            # Only the exception class name: driver messages can echo the DSN.
            # `from None` also keeps the original out of any logged traceback.
            raise PhotoSourceUnavailable(
                f"photo database unavailable ({type(exc).__name__})"
            ) from None


class FakePhotoSource:
    """Supported test double for PhotoSource, for tests and development.

    Ignores the query vector and returns up to k of its hits, best similarity first.
    """

    def __init__(self, hits: list[PhotoHit]):
        self._hits = list(hits)

    def nearest(self, vector: list[float], k: int) -> list[PhotoHit]:
        return sorted(self._hits, key=lambda h: h.similarity, reverse=True)[:k]


def format_inspection(result: dict) -> str:
    """Plain text for `python -m jukebox inspect-photos`."""
    lines = ["Vector columns:"]
    for c in result["vector_columns"]:
        dim = c["dim"] if c["dim"] is not None else "unknown"
        lines.append(
            f"  {c['schema']}.{c['table']}.{c['column']}  dim={dim}  ~{c['approx_rows']} rows"
        )
    if not result["vector_columns"]:
        lines.append("  (none found)")
    lines.append("Vector indexes:")
    for i in result["index_opclasses"]:
        lines.append(f"  {i['table']}  {i['index']}  {i['opclass']}")
    if not result["index_opclasses"]:
        lines.append("  (none found)")
    return "\n".join(lines)
