"""Album review text from Jellyfin album.nfo files, loaded into the store."""

import sqlite3
from pathlib import Path

import music_ingest


def parse_review(nfo_path: Path) -> str | None:
    """Return the <review> text of an album.nfo, else its <outline>, stripped.

    Returns None when the file cannot be read or parsed, the root is not
    <album>, or both elements are empty. Never writes to the file.
    """
    root = music_ingest.parse_xml_forgiving(nfo_path)
    if root is None or root.tag != "album":
        return None
    text = music_ingest.elem_text(root, "review") or music_ingest.elem_text(root, "outline")
    if text is None:
        return None
    return text.replace("\r\n", "\n").strip() or None


def load_album_reviews(conn: sqlite3.Connection, *, limit: int | None = None) -> int:
    """Add one album_reviews row per album folder that has a readable review.

    Albums that already have a row are not read again, so a re-run adds none.
    Files that cannot be read or have no review text are skipped. Each row is
    committed as it is added, so an interrupted run loses little. `limit`
    caps the number of nfo files looked at. Returns the rows added.
    """
    sql = (
        "SELECT DISTINCT album_folder, album_nfo_path FROM songs "
        "WHERE album_nfo_path IS NOT NULL AND album_folder IS NOT NULL "
        "AND album_folder NOT IN (SELECT album_folder FROM album_reviews) "
        "ORDER BY album_folder, album_nfo_path"
    )
    params: tuple = ()
    if limit is not None:
        sql += " LIMIT ?"
        params = (limit,)
    added = 0
    for album_folder, nfo_path in conn.execute(sql, params).fetchall():
        review = parse_review(Path(nfo_path))
        if review is None:
            continue
        cur = conn.execute(
            "INSERT OR IGNORE INTO album_reviews (album_folder, review) VALUES (?, ?)",
            (album_folder, review),
        )
        conn.commit()
        added += cur.rowcount
    return added
