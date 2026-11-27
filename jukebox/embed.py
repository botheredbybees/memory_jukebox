"""Embed songs from their tags, so they can be matched to photo vectors."""

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone

from jukebox.llm import EmbedClient, ModelUnavailable, UnusableReply, validate_vector
from jukebox.store import SongTags, tags_for, vector_to_blob
from jukebox.tagger import UNUSABLE_STREAK_LIMIT, load_song


class DimensionMismatch(ValueError):
    """A new vector has a different length from the vectors already stored."""


@dataclass
class EmbedStats:
    embedded: int = 0
    unusable: int = 0  # songs whose reply was unusable; they stay without a vector and are retried next run
    stopped_unavailable: bool = False  # the model server could not be reached
    stopped_unusable: bool = False  # UNUSABLE_STREAK_LIMIT unusable replies in a row
    last_error: str | None = None


def song_text(song: dict, tags: SongTags) -> str:
    """Imagery words, then theme words, then genre. Never lyrics, to keep it small."""
    words = list(tags.imagery) + list(tags.themes)
    genre = (song.get("genre") or "").strip()
    if genre:
        words.append(genre)
    return ", ".join(words)


def embed_song(conn: sqlite3.Connection, song_id: int, client: EmbedClient) -> None:
    """Embed one song's tag text and store (or replace) its song_vectors row."""
    song = load_song(conn, song_id)
    tags = tags_for(conn, song_id)
    if not tags.imagery and not tags.themes:
        raise ValueError(f"song {song_id} has no tags to embed")
    try:
        # The client validates too; this guards any other client object.
        vector = validate_vector(client.embed(song_text(song, tags)))
    except UnusableReply as exc:
        raise UnusableReply(f"song {song_id}: {exc}") from exc
    others = {
        r[0] for r in conn.execute(
            "SELECT DISTINCT dim FROM song_vectors WHERE song_id != ?", (song_id,)
        )
    }
    if others and others != {len(vector)}:
        raise DimensionMismatch(
            f"song {song_id}: new vector has {len(vector)} dimensions but stored vectors "
            f"have {sorted(others)}; the embed model changed, so clear song_vectors first"
        )
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO song_vectors (song_id, model, dim, vector, tier, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (song_id, client.model, len(vector), vector_to_blob(vector), tags.tier, now),
        )


def embed_pending(conn: sqlite3.Connection, client: EmbedClient, *,
                  limit: int | None = None) -> EmbedStats:
    """Embed songs that have tags and no vector yet.

    A real outage (ModelUnavailable) stops the run at once; a later run resumes.
    One unusable reply skips that song only; UNUSABLE_STREAK_LIMIT in a row stops
    the run, which points at a wrongly configured model rather than a bad song.
    """
    stats = EmbedStats()
    song_ids = [
        r[0] for r in conn.execute(
            "SELECT DISTINCT t.song_id FROM song_tags t "
            "WHERE NOT EXISTS (SELECT 1 FROM song_vectors v WHERE v.song_id = t.song_id) "
            "ORDER BY t.song_id"
        )
    ]
    streak = 0
    for song_id in song_ids:
        if limit is not None and stats.embedded >= limit:
            break
        try:
            embed_song(conn, song_id, client)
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
        stats.embedded += 1
    return stats
