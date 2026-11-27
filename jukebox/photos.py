"""Read-only access to the photo database (Postgres with the pgvector extension).

The table layout is not known in advance, so `inspect_photo_db` discovers it
from the Postgres catalog. Nothing here writes to the photo database.
"""

from typing import Callable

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

    return psycopg2.connect(dsn)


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
