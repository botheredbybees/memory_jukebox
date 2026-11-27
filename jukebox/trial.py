"""Blind trial of candidate generate models on the tagging prompt.

The same prompt goes to every model for each song. The report shows each model's
tags under shuffled anonymous labels; the key to the labels goes to a separate
JSON file. Nothing is written to the database.
"""

import json
import os
import random
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path

from jukebox.favourites import favourite_song_ids
from jukebox.llm import GenerateClient, ModelUnavailable, UnusableReply
from jukebox.tagger import build_prompt, load_song, lyrics_text, parse_tags, tier_for

EXCERPT_CHARS = 300
HOW_TO_JUDGE = (
    "Would I have to redo this? Do the imagery words describe things one could see? "
    "Do the themes fit the feeling of the lyrics? Anything invented?"
)


@dataclass
class Cell:
    model_index: int
    status: str  # "ok" | "unavailable" | "unusable"
    imagery: list[str] = field(default_factory=list)
    themes: list[str] = field(default_factory=list)
    seconds: float = 0.0


@dataclass
class SongResult:
    song_id: int
    title: str
    artist: str
    year: int | None
    tier: int
    excerpt: str  # at most EXCERPT_CHARS characters; empty when the song has no lyrics
    cells: list[Cell]  # one per model, in model order


@dataclass
class TrialResult:
    seed: int
    models: list[tuple[str, str]]  # (host, model)
    songs: list[SongResult]


def _inline(text: str) -> str:
    """One line of plain text: whitespace (including newlines) collapsed."""
    return " ".join(str(text).split())


def _excerpt(song: dict) -> str:
    text = _inline(" / ".join(lyrics_text(song).splitlines()))
    return text if len(text) <= EXCERPT_CHARS else text[:EXCERPT_CHARS - 1] + "…"


def _ask(client, model_index: int, prompt: str) -> Cell:
    started = time.monotonic()
    try:
        imagery, themes = parse_tags(client.generate_json(prompt))
        status = "ok" if (imagery or themes) else "unusable"
    except UnusableReply:  # before ModelUnavailable, of which it is a subclass
        imagery, themes, status = [], [], "unusable"
    except ModelUnavailable:
        imagery, themes, status = [], [], "unavailable"
    return Cell(model_index, status, imagery, themes, time.monotonic() - started)


def run_trial(conn: sqlite3.Connection, song_ids: list[int], models: list[tuple[str, str]],
              *, make_client=GenerateClient, seed: int = 0) -> TrialResult:
    """Run every model on every song. A model failing on a song never stops the trial."""
    clients = [make_client(host, model) for host, model in models]
    songs = []
    for song_id in song_ids:
        song = load_song(conn, song_id)
        tier = tier_for(song)
        prompt = build_prompt(song, tier)
        songs.append(SongResult(
            song_id=song_id,
            title=song.get("title") or "",
            artist=song.get("artist") or "",
            year=song.get("release_year"),
            tier=tier,
            excerpt=_excerpt(song) if tier == 1 else "",
            cells=[_ask(client, i, prompt) for i, client in enumerate(clients)],
        ))
    return TrialResult(seed=seed, models=list(models), songs=songs)


def label_order(seed: int, song_id: int, model_count: int) -> list[int]:
    """Model indexes in label order: element 0 is the model shown as A, and so on."""
    order = list(range(model_count))
    random.Random(seed + song_id).shuffle(order)
    return order


def _label(position: int) -> str:
    return chr(ord("A") + position)


def _report_text(result: TrialResult) -> str:
    lines = [
        "# Blind model trial", "",
        "Each song below has tags from several models, shown under anonymous labels. "
        "The labels are shuffled for every song, so a label does not stand for the same "
        "model twice. The key to the labels is in a separate file: do not open it until "
        "the judging is done.", "",
        "## How to judge", "", HOW_TO_JUDGE, "",
    ]
    for song in result.songs:
        lines += [f"## {song.song_id}. {_inline(song.title)}", ""]
        details = [f"Artist: {_inline(song.artist)}"]
        if song.year:
            details.append(f"Year: {song.year}")
        details.append(f"Tier: {song.tier}")
        lines += ["  \n".join(details), ""]
        if song.excerpt:
            lines += [f"> {song.excerpt}", ""]
        for position, model_index in enumerate(label_order(result.seed, song.song_id, len(result.models))):
            cell = song.cells[model_index]
            lines += [f"### {_label(position)}", ""]
            if cell.status == "ok":
                lines.append(f"- Imagery: {', '.join(_inline(t) for t in cell.imagery) or 'none'}")
                lines.append(f"- Themes: {', '.join(_inline(t) for t in cell.themes) or 'none'}")
            else:
                lines.append(f"- {cell.status}")
            lines.append("")
    return "\n".join(lines)


def _key_text(result: TrialResult) -> str:
    key = {
        "seed": result.seed,
        "models": [{"index": i, "host": h, "model": m} for i, (h, m) in enumerate(result.models)],
        "songs": {
            str(s.song_id): {
                _label(pos): idx
                for pos, idx in enumerate(label_order(result.seed, s.song_id, len(result.models)))
            }
            for s in result.songs
        },
        "seconds": {
            str(s.song_id): {str(c.model_index): round(c.seconds, 3) for c in s.cells}
            for s in result.songs
        },
    }
    return json.dumps(key, indent=2) + "\n"


def _write_private(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        os.fchmod(handle.fileno(), 0o600)  # also tightens a file that already existed
        handle.write(text)


def write_blind_report(result: TrialResult, report_path: Path, key_path: Path,
                       *, force: bool = False) -> None:
    """Write the report and the key, both private. Refuses to overwrite unless force."""
    report_path, key_path = Path(report_path), Path(key_path)
    if not force:
        for path in (report_path, key_path):
            if path.exists():
                raise FileExistsError(f"{path} already exists")
    for path in (report_path, key_path):
        path.parent.mkdir(parents=True, exist_ok=True)
    _write_private(report_path, _report_text(result))
    _write_private(key_path, _key_text(result))


def pick_random_songs(conn: sqlite3.Connection, count: int, seed: int,
                      exclude: list[int]) -> list[int]:
    """Up to `count` song ids with usable lyrics (tier 1), chosen with a seeded generator."""
    skip = set(exclude)
    candidates = [
        r[0] for r in conn.execute(
            "SELECT song_id FROM songs WHERE lyrics IS NOT NULL AND TRIM(lyrics) != '' "
            "ORDER BY song_id"
        )
        if r[0] not in skip and tier_for(load_song(conn, r[0])) == 1
    ]
    return sorted(random.Random(seed).sample(candidates, min(count, len(candidates))))


def _album_key(song: dict) -> tuple:
    """What counts as one album: its folder, else (album artist or artist, album), else the song."""
    folder = (song.get("album_folder") or "").strip()
    if folder:
        return (0, folder)
    album = (song.get("album") or "").strip()
    if album:
        artist = (song.get("album_artist") or song.get("artist") or "").strip()
        return (1, artist, album)
    return (2, song["song_id"])


def pick_favourite_songs(conn: sqlite3.Connection, count: int, seed: int,
                         exclude: list[int]) -> list[int]:
    """Up to `count` favourite songs with usable lyrics (tier 1), at most one per album.

    The song kept for an album is its lowest id, so the same seed gives the same picks. Only
    reads: the trial's connection is read-only.
    """
    if count <= 0:
        return []
    skip = set(exclude)
    groups: dict[tuple, int] = {}
    for song_id in favourite_song_ids(conn):  # ascending, so the first seen is the lowest
        if song_id in skip:
            continue
        try:
            song = load_song(conn, song_id)
        except KeyError:  # a favourite whose song has since gone
            continue
        if tier_for(song) != 1:
            continue
        groups.setdefault(_album_key(song), song_id)
    keys = sorted(groups)
    chosen = random.Random(seed).sample(keys, min(count, len(keys)))
    return sorted(groups[k] for k in chosen)
