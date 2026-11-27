"""Album review text from Jellyfin album.nfo files, loaded into the store."""

import sqlite3
from dataclasses import dataclass
from pathlib import Path

import music_ingest


@dataclass
class AlbumStats:
    """What happened to each nfo file a load looked at."""

    attempted: int = 0
    added: int = 0
    missing_file: int = 0
    unreadable: int = 0
    unparseable_or_wrong_root: int = 0
    no_review_text: int = 0


def _read_review(nfo_path: Path) -> tuple[str | None, str]:
    """Return (review text, outcome). Outcome is "ok", "unparseable" or "no_text"."""
    root = music_ingest.parse_xml_forgiving(nfo_path)
    if root is None or root.tag != "album":
        return None, "unparseable"
    text = music_ingest.elem_text(root, "review") or music_ingest.elem_text(root, "outline")
    text = text.replace("\r\n", "\n").strip() if text else ""
    if not text:
        return None, "no_text"
    return text, "ok"


def parse_review(nfo_path: Path) -> str | None:
    """Return the <review> text of an album.nfo, else its <outline>, stripped.

    Returns None when the file cannot be read or parsed, the root is not
    <album>, or both elements are empty. Never writes to the file.
    """
    return _read_review(nfo_path)[0]


def load_album_reviews(
    conn: sqlite3.Connection,
    *,
    limit: int | None = None,
    stats: AlbumStats | None = None,
) -> int:
    """Add one album_reviews row per album folder that has a readable review.

    Albums that already have a row are not read again, so a re-run adds none.
    Files that cannot be read or have no review text are skipped. Each row is
    committed as it is added, so an interrupted run loses little. `limit`
    caps the number of nfo files looked at. Returns the rows added; when
    `stats` is given it is filled in with the count of each outcome.
    """
    if stats is None:
        stats = AlbumStats()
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
        stats.attempted += 1
        path = Path(nfo_path)
        try:
            if not path.is_file():
                stats.missing_file += 1
                continue
            review, outcome = _read_review(path)
        except OSError:
            # Permissions, I/O errors: not a missing path, and never fatal.
            stats.unreadable += 1
            continue
        if review is None:
            if outcome == "unparseable":
                stats.unparseable_or_wrong_root += 1
            else:
                stats.no_review_text += 1
            continue
        cur = conn.execute(
            "INSERT OR IGNORE INTO album_reviews (album_folder, review) VALUES (?, ?)",
            (album_folder, review),
        )
        conn.commit()
        added += cur.rowcount
        stats.added += cur.rowcount
    return added
