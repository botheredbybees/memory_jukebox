"""Service layer: pick a song's photos, search songs, and keep the listening log.

Everything the web layer needs sits here, so it can stay thin. The only writes
are to the jukebox SQLite file: tags and vectors (through the tagger and the
embedder) and listen_log rows. This module never logs or prints.
"""

import random
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone

from jukebox.embed import DimensionMismatch, embed_song, song_text
from jukebox.llm import EmbedClient, GenerateClient, ModelUnavailable, UnusableReply, validate_vector
from jukebox.match import DEFAULT_K, Match, Weights, match_song
from jukebox.photos import PhotoSource, PhotoSourceUnavailable
from jukebox.store import blob_to_vector, tags_for
from jukebox.tagger import ensure_tags, load_song, lyrics_text

EVENTS = ("play", "star", "skip", "thumb_up", "thumb_down", "hide", "unhide")
MIN_LIMIT, MAX_LIMIT = 1, 100
MAX_FAVOURITES_LIMIT = 200
MAX_OFFSET = 2 ** 63 - 1  # SQLite integers are signed 64-bit

# Fixed wording: no URL, host or driver text ever reaches a page through a note.
EMBED_DOWN_NOTE = "The embedding service is unavailable, so no photos could be matched."
EMBED_MODEL_CHANGED_NOTE = (
    "The stored song embeddings were made with a different model. "
    "Run `python -m jukebox embed --reset --yes`, then `python -m jukebox embed`."
)
PHOTO_DOWN_NOTE = "The photo database is unavailable."
NO_MATCHES_NOTE = "No photos matched this song."
NO_MORE_NOTE = "No more photos for this song."
TAGS_APPROXIMATE_NOTE = "Tags are approximate because the language model was unavailable."


class UnknownSong(LookupError):
    """No song has this id. A stray KeyError or IndexError is a bug and is not this."""


@dataclass
class PickResult:
    song: dict  # song_id, title, artist, album, release_year
    tier: int | None  # the tags' tier; 3 for the transient fallback tags
    matches: list[Match]
    note: str | None  # why the list is empty or approximate; None when all is well


def record_event(conn: sqlite3.Connection, song_id: int, event: str,
                 photo_id: str | None = None) -> None:
    """Append one row to listen_log. ValueError for an unknown event or song."""
    if event not in EVENTS:
        raise ValueError(f"unknown event {event!r}")
    if conn.execute("SELECT 1 FROM songs WHERE song_id = ?", (song_id,)).fetchone() is None:
        raise ValueError(f"unknown song {song_id}")
    at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with conn:
        conn.execute(
            "INSERT INTO listen_log (at, song_id, event, photo_id) VALUES (?, ?, ?, ?)",
            (at, song_id, event, None if photo_id is None else str(photo_id)),
        )


def feedback_for_song(conn: sqlite3.Connection, song_id: int) -> tuple[set[str], set[str]]:
    """The photo ids to skip and to prefer when picking `song_id`, as (skip, prefer).

    Built from listen_log in one query, replayed in id order so the latest event wins:
    - skip: every photo whose latest hide/unhide (under any song) is `hide`, plus every
      photo whose latest thumb_up/thumb_down under this song is `thumb_down`.
    - prefer: every photo whose latest thumb_up/thumb_down under this song is `thumb_up`.
    A photo can be in both (liked, then hidden); skipping wins in the matcher.
    Rows without a photo id say nothing about a photo and are ignored.
    """
    rows = conn.execute(
        "SELECT event, photo_id FROM listen_log "
        "WHERE photo_id IS NOT NULL "
        "  AND (event IN ('hide', 'unhide') "
        "       OR (song_id = ? AND event IN ('thumb_up', 'thumb_down'))) "
        "ORDER BY id",
        (song_id,),
    )
    hidden: dict[str, bool] = {}  # photo id -> latest hide/unhide says hidden
    liked: dict[str, bool] = {}  # photo id -> latest thumb for this song is an up
    for event, photo_id in rows:
        if event in ("hide", "unhide"):
            hidden[photo_id] = event == "hide"
        else:
            liked[photo_id] = event == "thumb_up"
    skip = {pid for pid, is_hidden in hidden.items() if is_hidden}
    skip |= {pid for pid, is_liked in liked.items() if not is_liked}
    prefer = {pid for pid, is_liked in liked.items() if is_liked}
    return skip, prefer


def _like_pattern(text: str) -> str:
    """A LIKE pattern matching `text` literally, anywhere (use with ESCAPE '\\')."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _song_dicts(conn: sqlite3.Connection, rows: list) -> list[dict]:
    """Song dicts for rows of (song_id, title, artist, album, release_year, favourite).

    Shared by search_songs and list_favourites, so both give the page the same shape.
    Lyrics are read only for these rows (the page), never for every match.
    """
    if not rows:
        return []
    marks = ", ".join("?" * len(rows))
    lyrics = dict(conn.execute(
        f"SELECT song_id, lyrics FROM songs WHERE song_id IN ({marks})",
        [row[0] for row in rows],
    ))
    return [
        {
            "song_id": song_id, "title": title, "artist": artist, "album": album,
            "release_year": year,
            "has_lyrics": bool(lyrics_text({"lyrics": lyrics[song_id]})),
            "favourite": bool(favourite),
        }
        for song_id, title, artist, album, year, favourite in rows
    ]


def search_songs(conn: sqlite3.Connection, q: str, limit: int = 20) -> list[dict]:
    """Songs whose title, artist or album contains `q` (case-insensitive, literal).

    Starred songs come first, most recently starred first, then favourites, then
    artist and title.
    """
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ValueError("limit must be an integer")
    limit = max(MIN_LIMIT, min(MAX_LIMIT, limit))
    q = q.strip()
    if not q:
        return []
    # No lyrics here: only the (at most `limit`) songs returned need them. The star
    # and favourite lookups are derived tables, computed once, not a subquery per
    # row; the favourite one is DISTINCT so a song in two sources is one row.
    rows = conn.execute(
        "SELECT s.song_id, s.title, s.artist, s.album, s.release_year, "
        "       fv.song_id IS NOT NULL "
        "FROM songs s "
        "LEFT JOIN (SELECT song_id, MAX(id) AS last_star FROM listen_log "
        "           WHERE event = 'star' GROUP BY song_id) st ON st.song_id = s.song_id "
        "LEFT JOIN (SELECT DISTINCT song_id FROM favourites) fv ON fv.song_id = s.song_id "
        "WHERE s.title LIKE :pat ESCAPE '\\' OR s.artist LIKE :pat ESCAPE '\\' "
        "   OR s.album LIKE :pat ESCAPE '\\' "
        "ORDER BY st.last_star IS NULL, st.last_star DESC, fv.song_id IS NULL, "
        "         s.artist COLLATE NOCASE, s.title COLLATE NOCASE, s.song_id "
        "LIMIT :lim",
        {"pat": _like_pattern(q), "lim": limit},
    ).fetchall()
    return _song_dicts(conn, rows)


def list_favourites(conn: sqlite3.Connection, *, q: str = "", limit: int = 50,
                    offset: int = 0) -> dict:
    """One page of favourite songs, `{"songs": [...], "total": n}`.

    `q` (optional) keeps songs whose title, artist or album contains it, literally.
    Order: artist, album, track position, title, then song_id, so pages are stable.
    `total` counts every matching favourite song (a song in two sources counts once).
    `limit` is clamped to 1..200. `offset` must be a non-negative int; a value past
    SQLite's integer range is capped, so it gives an empty page, not an error.
    """
    for value in (limit, offset):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("limit and offset must be integers")
    if offset < 0:
        raise ValueError("offset must not be negative")
    limit = max(MIN_LIMIT, min(MAX_FAVOURITES_LIMIT, limit))
    offset = min(offset, MAX_OFFSET)
    q = q.strip()
    where, params = "", {}
    if q:
        where = ("WHERE s.title LIKE :pat ESCAPE '\\' OR s.artist LIKE :pat ESCAPE '\\' "
                 "   OR s.album LIKE :pat ESCAPE '\\' ")
        params["pat"] = _like_pattern(q)
    source = ("FROM songs s JOIN (SELECT DISTINCT song_id FROM favourites) fv "
              "ON fv.song_id = s.song_id ")
    total = conn.execute("SELECT COUNT(*) " + source + where, params).fetchone()[0]
    rows = conn.execute(
        "SELECT s.song_id, s.title, s.artist, s.album, s.release_year, 1 " + source + where +
        "ORDER BY s.artist COLLATE NOCASE, s.album COLLATE NOCASE, s.track_position, "
        "         s.title COLLATE NOCASE, s.song_id "
        "LIMIT :lim OFFSET :off",
        {**params, "lim": limit, "off": offset},
    ).fetchall()
    return {"songs": _song_dicts(conn, rows), "total": total}


def _stored_vector(conn: sqlite3.Connection, song_id: int, model: str) -> list[float] | None:
    """The stored vector, None if there is no row or it came from another model.

    A row made by a different embedding model counts as missing, so the caller
    replaces it: vectors from two models, even of one size, are not comparable.
    UnusableReply if the row is unreadable.
    """
    row = conn.execute(
        "SELECT vector, model FROM song_vectors WHERE song_id = ?", (song_id,)
    ).fetchone()
    if row is None or row[1] != model:
        return None
    try:
        return validate_vector(blob_to_vector(row[0]))
    except (TypeError, ValueError) as exc:  # a NULL or truncated blob
        raise UnusableReply(f"song {song_id}: stored vector is unreadable") from exc


def _song_vector(conn, song_id, song, tags, emb: EmbedClient, transient: bool) -> list[float]:
    if transient:  # fallback tags are never stored, so neither is their vector
        return validate_vector(emb.embed(song_text(song, tags)))
    vector = _stored_vector(conn, song_id, emb.model)
    if vector is None:
        embed_song(conn, song_id, emb)
        vector = _stored_vector(conn, song_id, emb.model)
    return vector


def pick_song(conn: sqlite3.Connection, song_id: int, *, gen: GenerateClient,
              emb: EmbedClient, source: PhotoSource, weights: Weights = Weights(),
              k: int = DEFAULT_K, rng: random.Random | None = None,
              exclude: Iterable[str] = ()) -> PickResult:
    """Tag and embed the song if needed, then match it to photos.

    Photos the viewer hid or thumbed down are never returned, and photos they
    thumbed up for this song rank first (see feedback_for_song). `exclude` adds
    photo ids to skip, for example those already shown; when it was given and
    nothing is left, the note is NO_MORE_NOTE.

    Outages never raise: they come back as an empty match list and a note.
    Unknown songs raise UnknownSong; any other error is a bug and propagates.
    """
    if isinstance(exclude, (str, bytes)):  # a bare string would be split into letters
        raise ValueError("exclude must be a collection of photo ids")
    try:
        song = load_song(conn, song_id)
    except KeyError:
        raise UnknownSong(f"unknown song {song_id}") from None
    summary = {key: song[key] for key in ("song_id", "title", "artist", "album", "release_year")}

    tags = ensure_tags(conn, song_id, gen)
    stored = tags_for(conn, song_id)
    transient = not (stored.imagery or stored.themes)
    tier = tags.tier

    try:
        vector = _song_vector(conn, song_id, song, tags, emb, transient)
    except ModelUnavailable:  # includes UnusableReply
        return PickResult(summary, tier, [], EMBED_DOWN_NOTE)
    except DimensionMismatch:  # only embed_song raises it; the transient path stores nothing
        return PickResult(summary, tier, [], EMBED_MODEL_CHANGED_NOTE)
    skip, prefer = feedback_for_song(conn, song_id)
    excluded = set(exclude)
    skip |= excluded
    try:
        matches = match_song(vector, tags, song["release_year"], source,
                             album=song["album"], weights=weights, k=k, rng=rng,
                             skip=frozenset(skip), prefer=frozenset(prefer))
    except PhotoSourceUnavailable:
        return PickResult(summary, tier, [], PHOTO_DOWN_NOTE)
    if not matches:
        return PickResult(summary, tier, [], NO_MORE_NOTE if excluded else NO_MATCHES_NOTE)
    return PickResult(summary, tier, matches, TAGS_APPROXIMATE_NOTE if transient else None)
