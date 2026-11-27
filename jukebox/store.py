"""The jukebox's SQLite store: music_ingest's tables plus the jukebox's own."""

import sqlite3
from array import array
from dataclasses import dataclass
from pathlib import Path

import music_ingest

STORE_SCHEMA = """
CREATE TABLE IF NOT EXISTS song_tags (
    song_id    INTEGER NOT NULL,
    kind       TEXT NOT NULL CHECK (kind IN ('imagery', 'theme')),
    tag        TEXT NOT NULL,
    tier       INTEGER,
    model      TEXT,
    created_at TEXT,
    PRIMARY KEY (song_id, kind, tag)
);

CREATE TABLE IF NOT EXISTS song_vectors (
    song_id    INTEGER PRIMARY KEY,
    model      TEXT,
    dim        INTEGER,
    vector     BLOB,
    tier       INTEGER,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS listen_log (
    id       INTEGER PRIMARY KEY,
    at       TEXT,
    song_id  INTEGER,
    event    TEXT,
    photo_id TEXT
);

CREATE INDEX IF NOT EXISTS idx_listen_log_event_song ON listen_log (event, song_id);

CREATE TABLE IF NOT EXISTS album_reviews (
    album_folder TEXT PRIMARY KEY,
    review       TEXT
);

CREATE TABLE IF NOT EXISTS favourites (
    song_id INTEGER NOT NULL,
    source  TEXT NOT NULL,
    PRIMARY KEY (song_id, source)
);
"""


@dataclass
class SongTags:
    imagery: list[str]
    themes: list[str]
    tier: int | None


def open_store(path: Path) -> sqlite3.Connection:
    """Open the music index (creating it if needed) and add the jukebox tables."""
    conn = music_ingest.open_db(path)
    for stmt in STORE_SCHEMA.split(";"):
        if stmt.strip():
            conn.execute(stmt)
    conn.commit()
    return conn


def tags_for(conn: sqlite3.Connection, song_id: int) -> SongTags:
    imagery: list[str] = []
    themes: list[str] = []
    tier: int | None = None
    rows = conn.execute(
        "SELECT kind, tag, tier FROM song_tags WHERE song_id = ? ORDER BY kind, tag",
        (song_id,),
    )
    for kind, tag, row_tier in rows:
        (imagery if kind == "imagery" else themes).append(tag)
        if row_tier is not None and (tier is None or row_tier > tier):
            tier = row_tier
    return SongTags(imagery, themes, tier)


def vector_to_blob(v: list[float]) -> bytes:
    return array("f", v).tobytes()


def blob_to_vector(b: bytes) -> list[float]:
    a = array("f")
    a.frombytes(b)
    return a.tolist()
