"""Tag songs with imagery and theme words using the generate model."""

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone

import music_ingest
from jukebox.favourites import favourite_song_ids
from jukebox.llm import GenerateClient, ModelUnavailable, UnusableReply
from jukebox.store import SongTags, tags_for

MAX_TAGS = 8
MAX_TAG_LENGTH = 40
LYRICS_EXCERPT_CHARS = 1200
TEXT_EXCERPT_CHARS = 1200
PRIME_YEARS = (1971, 1991)
UNUSABLE_STREAK_LIMIT = 10  # consecutive unusable replies that stop a batch


@dataclass
class BatchStats:
    processed: int = 0
    skipped: int = 0  # songs passed over because they already have tags
    unusable: int = 0  # songs whose reply was unusable; they stay untagged and are retried next run
    stopped_unavailable: bool = False  # the model server could not be reached
    stopped_unusable: bool = False  # UNUSABLE_STREAK_LIMIT unusable replies in a row
    last_error: str | None = None


def load_song(conn: sqlite3.Connection, song_id: int) -> dict:
    """The songs row plus the artist's biography and the album review."""
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT s.*, a.biography AS biography, r.review AS album_review "
            "FROM songs s "
            "LEFT JOIN artists a ON a.artist_id = s.artist_id "
            "LEFT JOIN album_reviews r ON r.album_folder = s.album_folder "
            "WHERE s.song_id = ?",
            (song_id,),
        ).fetchone()
    finally:
        conn.row_factory = None
    if row is None:
        raise KeyError(f"no song with id {song_id}")
    return dict(row)


def lyrics_text(song: dict) -> str:
    """Lyrics with LRC timestamps and metadata tags removed (plain text passes through)."""
    return music_ingest.clean_lrc_text(song.get("lyrics") or "")


def _present(value) -> bool:
    return bool(value and str(value).strip())


def tier_for(song: dict) -> int:
    if lyrics_text(song):
        return 1
    if _present(song.get("biography")) or _present(song.get("album_review")):
        return 2
    return 3


def build_prompt(song: dict, tier: int) -> str:
    lines = [
        "You describe songs so they can be matched to photographs.",
        "Reply with JSON only, in this form: "
        '{"imagery": ["..."], "themes": ["..."]}',
        f"imagery: concrete picture words (things you could see in a photo). "
        f"themes: feelings and moods. At most {MAX_TAGS} of each, single words or short phrases.",
        "",
        f"Title: {song.get('title') or ''}",
        f"Artist: {song.get('artist') or ''}",
        f"Album: {song.get('album') or ''}",
        f"Year: {song.get('release_year') or ''}",
        f"Genre: {song.get('genre') or ''}",
    ]
    if tier == 1:
        lines += ["", "Lyrics:", lyrics_text(song)[:LYRICS_EXCERPT_CHARS]]
    elif tier == 2:
        if _present(song.get("biography")):
            lines += ["", "About the artist:", song["biography"].strip()[:TEXT_EXCERPT_CHARS]]
        if _present(song.get("album_review")):
            lines += ["", "About the album:", song["album_review"].strip()[:TEXT_EXCERPT_CHARS]]
    return "\n".join(lines)


def _clean_list(value) -> list[str]:
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        if not isinstance(item, str):
            continue
        tag = item.strip().lower()
        if tag and len(tag) < MAX_TAG_LENGTH and tag not in out:
            out.append(tag)
    return out[:MAX_TAGS]


def parse_tags(reply: dict) -> tuple[list[str], list[str]]:
    return _clean_list(reply.get("imagery")), _clean_list(reply.get("themes"))


def tag_song(conn: sqlite3.Connection, song_id: int, client: GenerateClient) -> int:
    """Ask the model for tags and store them. Returns the tier used."""
    song = load_song(conn, song_id)
    tier = tier_for(song)
    imagery, themes = parse_tags(client.generate_json(build_prompt(song, tier)))
    if not imagery and not themes:
        raise UnusableReply(f"song {song_id}: model returned no usable tags")
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rows = [(song_id, "imagery", t, tier, client.model, now) for t in imagery]
    rows += [(song_id, "theme", t, tier, client.model, now) for t in themes]
    with conn:  # one transaction per song
        conn.execute("DELETE FROM song_tags WHERE song_id = ?", (song_id,))
        conn.executemany("INSERT INTO song_tags VALUES (?, ?, ?, ?, ?, ?)", rows)
    return tier


def fallback_tags(song: dict) -> tuple[list[str], list[str]]:
    """Words from the genre table and the release decade. Never empty."""
    genre = (song.get("genre") or "").lower()
    imagery: list[str] = []
    for keywords, words in music_ingest.GENRE_THEMES:
        if any(k in genre for k in keywords):
            imagery += [w for w in words if w not in imagery]
    themes: list[str] = []
    year = song.get("release_year")
    if isinstance(year, int) and year > 0:
        themes.append(f"{year // 10 * 10}s")
    themes.append("nostalgia")
    return (imagery[:MAX_TAGS] or ["road"]), themes


def ensure_tags(conn: sqlite3.Connection, song_id: int, client: GenerateClient) -> SongTags:
    """Stored tags if any; else tag now; if the model is down, fallback tags (not stored)."""
    stored = tags_for(conn, song_id)
    if stored.imagery or stored.themes:
        return stored
    try:
        tag_song(conn, song_id, client)
    except ModelUnavailable:
        imagery, themes = fallback_tags(load_song(conn, song_id))
        return SongTags(imagery, themes, 3)
    return tags_for(conn, song_id)


def run_batch(conn: sqlite3.Connection, client: GenerateClient, *,
              limit: int | None = None, favourites_only: bool = False) -> BatchStats:
    """Tag tier 1 songs that have no tags yet, most significant first.

    With favourites_only, tag the favourite songs instead, in every tier: lyrics
    first, then notes, then bare title and artist, each tier in song_id order.

    A real outage (ModelUnavailable) stops the batch at once; a later run resumes.
    One unusable reply skips that song only; UNUSABLE_STREAK_LIMIT in a row stops
    the batch, which points at a wrongly configured model rather than a bad song.
    """
    stats = BatchStats()
    if favourites_only:
        known = {r[0] for r in conn.execute("SELECT song_id FROM songs")}
        song_ids = [
            sid for _, sid in sorted(
                (tier_for(load_song(conn, sid)), sid)
                for sid in favourite_song_ids(conn) if sid in known  # ignore orphaned rows
            )
        ]
    else:
        lo, hi = PRIME_YEARS
        song_ids = [
            r[0] for r in conn.execute(
                "SELECT song_id FROM songs ORDER BY significance_score DESC, "
                "CASE WHEN release_year BETWEEN ? AND ? THEN 0 ELSE 1 END, song_id",
                (lo, hi),
            )
        ]
    streak = 0
    for song_id in song_ids:
        if limit is not None and stats.processed >= limit:
            break
        if conn.execute("SELECT 1 FROM song_tags WHERE song_id = ?", (song_id,)).fetchone():
            stats.skipped += 1
            continue
        if not favourites_only and tier_for(load_song(conn, song_id)) != 1:
            continue
        try:
            tag_song(conn, song_id, client)
        except UnusableReply as exc:
            stats.unusable += 1
            stats.last_error = f"{type(exc).__name__}: {exc}"
            streak += 1
            if streak >= UNUSABLE_STREAK_LIMIT:
                stats.stopped_unusable = True
                break
            continue
        except ModelUnavailable as exc:
            stats.stopped_unavailable = True
            stats.last_error = f"{type(exc).__name__}: {exc}"
            break
        streak = 0
        stats.processed += 1
    return stats
