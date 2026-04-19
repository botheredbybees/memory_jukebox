#!/usr/bin/env python3
"""
Music metadata ingest for the Memory Jukebox project.

Writes to a standalone music_index.db (independent of the photo archive's
ingest_index.db — the two are joined later by the jukebox matcher via
SQLite ATTACH DATABASE).

Reads from three disk sources:

  1. Jellyfin album.nfo files  — one per album, with inline <track> listings
  2. Jellyfin artist.nfo files — per artist, with <biography> and MB artist ID
  3. LRC lyric files           — plain text lyrics alongside audio files
  4. MediaMonkey SQLite DB     — play counts, ratings, dates, custom fields

Then optionally enriches with themes for jukebox photo-matching:

  5. Genre-to-theme mapping       — fast, coarse, built-in dictionary
  6. MusicBrainz API tag lookup   — artist-level tags (much faster than per-track)
  7. Local LLM theme generation   — via Ollama, grounded in bio + lyrics

Subcommands are independent and resumable.

Usage:
    python music_ingest.py init         --music-db D:\\music_archive\\music_index.db
    python music_ingest.py jellyfin     --music-db D:\\...\\music_index.db --nfo-root D:\\music
    python music_ingest.py lyrics       --music-db D:\\...\\music_index.db --music-root D:\\music
    python music_ingest.py mediamonkey  --music-db D:\\...\\music_index.db --mm-db "%APPDATA%\\MediaMonkey5\\MM5.DB"
    python music_ingest.py themes-genre       --music-db D:\\...\\music_index.db
    python music_ingest.py themes-musicbrainz --music-db D:\\...\\music_index.db
    python music_ingest.py themes-llm         --music-db D:\\...\\music_index.db --model llama3.1:8b
    python music_ingest.py report       --music-db D:\\...\\music_index.db
"""

import argparse
import json
import math
import re
import sqlite3
import sys
import time
import unicodedata
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from pathlib import Path

try:
    import requests
    REQUESTS_AVAILABLE = True
except ImportError:
    REQUESTS_AVAILABLE = False

try:
    import ollama
    OLLAMA_AVAILABLE = True
except ImportError:
    OLLAMA_AVAILABLE = False

try:
    from tqdm import tqdm
except ImportError:
    def tqdm(iterable, **kwargs):
        return iterable


# ─── schema ────────────────────────────────────────────────────────────────────

SCHEMA = """
CREATE TABLE IF NOT EXISTS artists (
    artist_id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name                 TEXT NOT NULL UNIQUE,
    biography            TEXT,
    musicbrainz_artist_id TEXT,
    genre                TEXT,
    nfo_path             TEXT,
    ingested_at          TEXT
);
CREATE INDEX IF NOT EXISTS idx_artists_mbid ON artists(musicbrainz_artist_id);

CREATE TABLE IF NOT EXISTS songs (
    song_id              INTEGER PRIMARY KEY AUTOINCREMENT,
    title                TEXT NOT NULL,
    artist               TEXT NOT NULL,
    artist_id            INTEGER REFERENCES artists(artist_id),
    album                TEXT,
    album_artist         TEXT,
    track_position       INTEGER,
    release_year         INTEGER,
    premiered            TEXT,
    genre                TEXT,
    duration_sec         REAL,
    audio_path           TEXT UNIQUE,
    album_folder         TEXT,
    album_nfo_path       TEXT,
    musicbrainz_track_id TEXT,
    musicbrainz_album_id TEXT,

    lyrics               TEXT,
    lyrics_path          TEXT,

    play_count           INTEGER DEFAULT 0,
    rating               INTEGER,
    date_added           TEXT,
    last_played          TEXT,
    bpm                  INTEGER,
    mm_custom1           TEXT,
    mm_custom2           TEXT,

    era_start            INTEGER,
    era_end              INTEGER,
    significance_score   REAL DEFAULT 0,

    source               TEXT,
    ingested_at          TEXT,
    updated_at           TEXT
);
CREATE INDEX IF NOT EXISTS idx_songs_year         ON songs(release_year);
CREATE INDEX IF NOT EXISTS idx_songs_significance ON songs(significance_score DESC);
CREATE INDEX IF NOT EXISTS idx_songs_normkey      ON songs(artist, title);
CREATE INDEX IF NOT EXISTS idx_songs_folder       ON songs(album_folder);

CREATE TABLE IF NOT EXISTS song_themes (
    song_id     INTEGER REFERENCES songs(song_id) ON DELETE CASCADE,
    theme       TEXT NOT NULL,
    weight      REAL DEFAULT 1.0,
    source      TEXT NOT NULL,
    PRIMARY KEY (song_id, theme, source)
);
CREATE INDEX IF NOT EXISTS idx_themes_theme ON song_themes(theme);

CREATE TABLE IF NOT EXISTS music_ingest_log (
    run_at   TEXT,
    phase    TEXT,
    stats    TEXT
);
"""


# ─── helpers ───────────────────────────────────────────────────────────────────

AUDIO_EXTS = (".mp3", ".flac", ".m4a", ".ogg", ".opus", ".wma", ".wav", ".ape", ".aac")


def open_db(music_db: Path) -> sqlite3.Connection:
    """
    Open (or create) the standalone music_index.db. The schema is applied
    idempotently on every open, so the explicit `init` subcommand is really
    just a no-op convenience — any subcommand creates the schema if missing.
    """
    music_db = Path(music_db)
    music_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(music_db, timeout=60)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    for stmt in SCHEMA.split(";"):
        if stmt.strip():
            conn.execute(stmt)
    conn.commit()
    return conn


def normalise(s: str | None) -> str:
    if not s:
        return ""
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    s = s.lower()
    s = re.sub(r"^the\s+", "", s)
    s = re.sub(r"\(feat\.?.*?\)", "", s)
    s = re.sub(r"\[.*?\]", "", s)
    # NB: do NOT strip (Remix) / (Radio Edit) etc — those are distinct tracks
    s = re.sub(r"[^\w\s]", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def ole_to_iso(ole_date) -> str | None:
    if ole_date is None:
        return None
    try:
        val = float(ole_date)
        if val <= 0:
            return None
        dt = datetime(1899, 12, 30) + timedelta(days=val)
        return dt.isoformat(timespec="seconds")
    except (ValueError, OverflowError, TypeError):
        return None


def parse_duration_mmss(s: str | None) -> float | None:
    if not s:
        return None
    s = s.strip()
    if ":" in s:
        parts = s.split(":")
        try:
            if len(parts) == 2:
                return int(parts[0]) * 60 + int(parts[1])
            if len(parts) == 3:
                return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
        except ValueError:
            return None
    try:
        v = float(s)
        return v * 60 if 0 < v < 60 else v
    except ValueError:
        return None


def compute_significance(rating: int | None, play_count: int) -> float:
    pc = max(0, play_count or 0)
    multiplier = (rating / 5.0) if rating is not None else 0.5
    return round(math.log(pc + 1) * multiplier, 3)


def parse_xml_forgiving(path: Path) -> ET.Element | None:
    try:
        text = path.read_bytes().decode("utf-8", errors="replace").lstrip("\ufeff")
        return ET.fromstring(text)
    except Exception:
        return None


def elem_text(root: ET.Element, name: str) -> str | None:
    el = root.find(name)
    return el.text.strip() if (el is not None and el.text and el.text.strip()) else None


def extract_year(s: str | None) -> int | None:
    if not s:
        return None
    m = re.search(r"\b(19|20)\d{2}\b", s)
    return int(m.group()) if m else None


def log_run(conn: sqlite3.Connection, phase: str, stats: dict) -> None:
    conn.execute(
        "INSERT INTO music_ingest_log VALUES (?, ?, ?)",
        (datetime.now().isoformat(timespec="seconds"), phase, json.dumps(stats)),
    )
    conn.commit()


def normalise_path_for_match(p: str | None) -> str:
    if not p:
        return ""
    return p.replace("\\", "/").lower()


# ─── init ──────────────────────────────────────────────────────────────────────

def cmd_init(args) -> None:
    conn = open_db(args.music_db)
    conn.close()
    print(f"Music schema created/verified in {args.music_db}.")


# ─── phase 1: Jellyfin NFO ────────────────────────────────────────────────────

def parse_artist_nfo(path: Path) -> dict | None:
    root = parse_xml_forgiving(path)
    if root is None or root.tag.lower() != "artist":
        return None
    bio = elem_text(root, "biography")
    if bio:
        bio = re.sub(r"\r\n", "\n", bio).strip()
    return {
        "name":        elem_text(root, "title") or elem_text(root, "name"),
        "biography":   bio,
        "mbid_artist": elem_text(root, "musicbrainzartistid"),
        "genre":       elem_text(root, "genre"),
        "nfo_path":    str(path),
    }


def parse_album_nfo(path: Path) -> dict | None:
    root = parse_xml_forgiving(path)
    if root is None or root.tag.lower() != "album":
        return None

    artist_elems = [a.text.strip() for a in root.findall("artist") if a.text and a.text.strip()]
    album_artist = elem_text(root, "albumartist") or (artist_elems[0] if artist_elems else None)

    genres = [g.text.strip() for g in root.findall("genre") if g.text]
    genre = "; ".join(genres) if genres else None

    year = None
    for field in ("year", "premiered", "releasedate"):
        year = extract_year(elem_text(root, field))
        if year:
            break

    tracks = []
    for t in root.findall("track"):
        pos = elem_text(t, "position")
        try:
            pos_int = int(pos) if pos else None
        except ValueError:
            pos_int = None
        tracks.append({
            "position":     pos_int,
            "title":        elem_text(t, "title"),
            "duration_sec": parse_duration_mmss(elem_text(t, "duration")),
        })

    return {
        "title":         elem_text(root, "title"),
        "album_artist":  album_artist,
        "track_artists": artist_elems,
        "year":          year,
        "premiered":     elem_text(root, "premiered") or elem_text(root, "releasedate"),
        "genre":         genre,
        "mbid_album":    elem_text(root, "musicbrainzalbumid") or elem_text(root, "musicbrainzreleasegroupid"),
        "tracks":        tracks,
        "nfo_path":      str(path),
        "folder":        str(path.parent),
    }


def match_audio_to_track(folder: Path, track: dict) -> Path | None:
    """Find audio file in folder matching a track via position prefix or title substring."""
    if not folder.is_dir():
        return None
    audio_files = [p for p in folder.iterdir() if p.suffix.lower() in AUDIO_EXTS]
    if not audio_files:
        return None

    pos = track.get("position")
    title_norm = normalise(track.get("title") or "")

    # Try position-prefixed matches first
    if pos is not None:
        pos_patterns = [f"{pos:02d}", f"{pos}"]
        for audio in audio_files:
            stem = audio.stem
            for pat in pos_patterns:
                # Stem like "07 Wanted" or "07 - Wanted" or "7-Wanted" etc
                if re.match(rf"^{pat}[\s._-]", stem) or stem == pat:
                    if title_norm and title_norm[:15] in normalise(stem):
                        return audio
                    if not title_norm:
                        return audio

    # Title substring fallback
    if title_norm:
        for audio in audio_files:
            if title_norm[:20] in normalise(audio.stem):
                return audio

    # Positional index into sorted audio files
    if pos is not None and 1 <= pos <= len(audio_files):
        return sorted(audio_files)[pos - 1]

    return None


def upsert_artist(conn: sqlite3.Connection, meta: dict) -> int | None:
    if not meta.get("name"):
        return None
    now = datetime.now().isoformat(timespec="seconds")
    existing = conn.execute(
        "SELECT artist_id FROM artists WHERE name = ?", (meta["name"],)
    ).fetchone()
    if existing:
        aid = existing[0]
        conn.execute("""
            UPDATE artists SET biography=COALESCE(?, biography),
                               musicbrainz_artist_id=COALESCE(?, musicbrainz_artist_id),
                               genre=COALESCE(?, genre),
                               nfo_path=COALESCE(?, nfo_path)
            WHERE artist_id=?
        """, (meta.get("biography"), meta.get("mbid_artist"),
              meta.get("genre"), meta.get("nfo_path"), aid))
        return aid
    cur = conn.execute("""
        INSERT INTO artists (name, biography, musicbrainz_artist_id, genre, nfo_path, ingested_at)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (meta["name"], meta.get("biography"), meta.get("mbid_artist"),
          meta.get("genre"), meta.get("nfo_path"), now))
    return cur.lastrowid


def cmd_jellyfin(args) -> None:
    conn = open_db(args.music_db)

    nfo_root = Path(args.nfo_root)
    if not nfo_root.exists():
        print(f"Error: nfo-root '{nfo_root}' does not exist.", file=sys.stderr)
        sys.exit(1)

    print(f"Scanning {nfo_root} for NFO files...")
    all_nfos = list(nfo_root.rglob("*.nfo"))
    artist_nfos = [p for p in all_nfos if p.name.lower() == "artist.nfo"]
    album_nfos  = [p for p in all_nfos if p.name.lower() == "album.nfo"]
    other_nfos  = [p for p in all_nfos if p.name.lower() not in ("artist.nfo", "album.nfo")]
    print(f"  Album NFOs:  {len(album_nfos):,}")
    print(f"  Artist NFOs: {len(artist_nfos):,}")
    print(f"  Other NFOs:  {len(other_nfos):,} (ignored)")

    stats = {"artists": 0, "albums_parsed": 0, "tracks_found": 0,
             "tracks_inserted": 0, "tracks_updated": 0,
             "audio_matched": 0, "audio_missing": 0, "errors": 0}

    print("\nIngesting artist NFOs...")
    for p in tqdm(artist_nfos, unit="artist", dynamic_ncols=True):
        try:
            meta = parse_artist_nfo(p)
            if meta:
                upsert_artist(conn, meta)
                stats["artists"] += 1
        except Exception as exc:
            stats["errors"] += 1
            if args.verbose:
                print(f"  artist error {p}: {exc}", file=sys.stderr)
    conn.commit()

    print("\nIngesting album NFOs and matching audio files...")
    for p in tqdm(album_nfos, unit="album", dynamic_ncols=True):
        try:
            album = parse_album_nfo(p)
            if not album:
                stats["errors"] += 1
                continue
            stats["albums_parsed"] += 1

            artist_name = album["album_artist"]
            artist_id = upsert_artist(conn, {"name": artist_name}) if artist_name else None

            album_folder = Path(album["folder"])

            for track in album["tracks"]:
                stats["tracks_found"] += 1
                if not track["title"]:
                    continue

                audio = match_audio_to_track(album_folder, track)
                audio_path_str = str(audio) if audio else None
                if audio:
                    stats["audio_matched"] += 1
                else:
                    stats["audio_missing"] += 1

                now = datetime.now().isoformat(timespec="seconds")
                era_start = (album["year"] - 2) if album["year"] else None
                era_end   = (album["year"] + 2) if album["year"] else None

                existing = None
                if audio_path_str:
                    existing = conn.execute(
                        "SELECT song_id, source FROM songs WHERE audio_path = ?",
                        (audio_path_str,)
                    ).fetchone()
                else:
                    existing = conn.execute("""
                        SELECT song_id, source FROM songs
                        WHERE album_folder = ? AND track_position = ? AND title = ?
                    """, (str(album_folder), track["position"], track["title"])).fetchone()

                if existing:
                    song_id, existing_source = existing
                    new_source = "both" if existing_source == "mediamonkey" else existing_source
                    conn.execute("""
                        UPDATE songs
                        SET title=?, artist=?, artist_id=?, album=?, album_artist=?,
                            track_position=?, release_year=?, premiered=?, genre=?,
                            duration_sec=?, album_folder=?, album_nfo_path=?,
                            musicbrainz_album_id=?, era_start=?, era_end=?,
                            source=?, updated_at=?
                        WHERE song_id=?
                    """, (track["title"], artist_name or "(unknown)", artist_id,
                          album["title"], album["album_artist"],
                          track["position"], album["year"], album["premiered"], album["genre"],
                          track["duration_sec"], str(album_folder), str(p),
                          album["mbid_album"], era_start, era_end,
                          new_source, now, song_id))
                    stats["tracks_updated"] += 1
                else:
                    try:
                        conn.execute("""
                            INSERT INTO songs (
                                title, artist, artist_id, album, album_artist,
                                track_position, release_year, premiered, genre,
                                duration_sec, audio_path, album_folder, album_nfo_path,
                                musicbrainz_album_id,
                                era_start, era_end, source, ingested_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """, (track["title"], artist_name or "(unknown)", artist_id,
                              album["title"], album["album_artist"],
                              track["position"], album["year"], album["premiered"], album["genre"],
                              track["duration_sec"], audio_path_str,
                              str(album_folder), str(p),
                              album["mbid_album"],
                              era_start, era_end, "jellyfin", now, now))
                        stats["tracks_inserted"] += 1
                    except sqlite3.IntegrityError:
                        stats["errors"] += 1
        except Exception as exc:
            stats["errors"] += 1
            if args.verbose:
                print(f"  album error {p}: {exc}", file=sys.stderr)

    conn.commit()
    log_run(conn, "jellyfin", stats)
    conn.close()

    print(f"\nJellyfin ingest complete.")
    print(f"  Artists ingested:     {stats['artists']:>6,}")
    print(f"  Albums parsed:        {stats['albums_parsed']:>6,}")
    print(f"  Tracks found in NFO:  {stats['tracks_found']:>6,}")
    print(f"  Tracks inserted:      {stats['tracks_inserted']:>6,}")
    print(f"  Tracks updated:       {stats['tracks_updated']:>6,}")
    print(f"  Audio files matched:  {stats['audio_matched']:>6,}")
    print(f"  Audio files missing:  {stats['audio_missing']:>6,}  (track in NFO but no audio in folder)")
    print(f"  Errors:               {stats['errors']:>6,}")


# ─── phase 2: LRC lyrics ──────────────────────────────────────────────────────

LRC_TIMESTAMP = re.compile(r"\[\d{1,2}:\d{2}(?:\.\d{1,3})?\]")
LRC_METADATA  = re.compile(r"\[(ar|ti|al|by|length|offset|re|ve):[^\]]*\]", re.IGNORECASE)


def clean_lrc_text(text: str) -> str:
    lines = []
    for line in text.splitlines():
        line = LRC_METADATA.sub("", line)
        line = LRC_TIMESTAMP.sub("", line)
        line = line.strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


def cmd_lyrics(args) -> None:
    conn = open_db(args.music_db)

    music_root = Path(args.music_root)
    if not music_root.exists():
        print(f"Error: music-root '{music_root}' does not exist.", file=sys.stderr)
        sys.exit(1)

    print(f"Scanning {music_root} for LRC files...")
    lrc_files = list(music_root.rglob("*.lrc"))
    print(f"Found {len(lrc_files):,} LRC files.")

    stats = {"lrcs": len(lrc_files), "matched": 0, "unmatched": 0, "errors": 0}

    for lrc in tqdm(lrc_files, unit="lrc", dynamic_ncols=True):
        try:
            # Primary: same stem, any audio extension
            audio_candidates = [lrc.with_suffix(ext) for ext in AUDIO_EXTS
                                if lrc.with_suffix(ext).exists()]
            # Secondary: normalised-stem match in same folder
            if not audio_candidates:
                folder_audio = [p for p in lrc.parent.iterdir()
                                if p.suffix.lower() in AUDIO_EXTS]
                norm_lrc_stem = normalise(lrc.stem)
                for a in folder_audio:
                    if normalise(a.stem) == norm_lrc_stem:
                        audio_candidates = [a]
                        break

            if not audio_candidates:
                stats["unmatched"] += 1
                continue

            audio_path = str(audio_candidates[0])
            text = lrc.read_text(encoding="utf-8", errors="replace").lstrip("\ufeff")
            cleaned = clean_lrc_text(text)
            if not cleaned:
                stats["errors"] += 1
                continue

            result = conn.execute(
                "UPDATE songs SET lyrics = ?, lyrics_path = ? WHERE audio_path = ?",
                (cleaned, str(lrc), audio_path),
            )
            if result.rowcount > 0:
                stats["matched"] += 1
            else:
                stats["unmatched"] += 1

        except Exception:
            stats["errors"] += 1

    conn.commit()
    log_run(conn, "lyrics", stats)
    conn.close()

    print(f"\nLyrics ingest complete.")
    print(f"  LRC files found:       {stats['lrcs']:>6,}")
    print(f"  Matched to songs:      {stats['matched']:>6,}")
    print(f"  Unmatched:             {stats['unmatched']:>6,}")
    print(f"  Errors:                {stats['errors']:>6,}")


# ─── phase 3: MediaMonkey merge ───────────────────────────────────────────────
#
# MediaMonkey's schema has changed subtly between versions. MM4 used `Genres.Genre`;
# MM5 uses `Genres.GenreName` (and may add other columns). Rather than hardcode a
# specific column set, we probe the schema at runtime and build the query to match.

# Column candidates per field — first one that exists on the relevant table wins.
# Each tuple is (field_alias, table, [candidate_column_names])
MM_COLUMNS = {
    "Songs": [
        ("title",           "SongTitle"),
        ("year",            "Year"),
        ("length_ms",       "SongLength"),
        ("path",            "SongPath"),
        ("rating_0_100",    "Rating"),
        ("play_count",      "PlayCounter"),
        ("date_added_ole",  "DateAdded"),
        ("last_played_ole", "LastTimePlayed"),
        ("bpm",             "BPM"),
        ("custom1",         "Custom1"),
        ("custom2",         "Custom2"),
        ("id_artist",       "IDArtist"),
        ("id_album",        "IDAlbum"),
        ("id_genre",        "IDGenre"),
    ],
    "Artists": [
        ("artist_name", ["Artist", "ArtistName", "Name"]),
        ("id",          "ID"),
    ],
    "Albums": [
        ("album_name",       ["Album", "AlbumName", "Name"]),
        ("id",               "ID"),
        ("id_album_artist",  ["IDAlbumArtist", "IDArtist"]),
    ],
    "Genres": [
        ("genre_name", ["Genre", "GenreName", "Name"]),
        ("id",         "ID"),
    ],
}


def mm_table_columns(mm: sqlite3.Connection, table: str) -> set[str]:
    """Return set of column names in the given MediaMonkey table."""
    try:
        cols = mm.execute(f"PRAGMA table_info({table})").fetchall()
        return {row[1] for row in cols}  # row[1] is the column name
    except sqlite3.OperationalError:
        return set()


def mm_first_existing(available: set[str], candidates) -> str | None:
    """Given a set of actual columns and one-or-more candidate names, return the first match."""
    if isinstance(candidates, str):
        candidates = [candidates]
    for c in candidates:
        if c in available:
            return c
    return None


def mm_build_query(mm: sqlite3.Connection) -> tuple[str, dict[str, str | None]]:
    """
    Inspect the MediaMonkey schema and build a SELECT that uses whatever columns
    are actually present. Returns (sql, resolved) where `resolved` is a dict of
    field_alias -> actual column name (or None if missing).
    """
    # Check top-level table existence first
    tables = {row[0] for row in mm.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}

    required_tables = {"Songs", "Artists", "Albums", "Genres"}
    missing = required_tables - tables
    if "Songs" in missing:
        raise RuntimeError("MediaMonkey DB has no 'Songs' table — is this the right file?")

    # Probe columns for each table we care about
    songs_cols   = mm_table_columns(mm, "Songs")
    artists_cols = mm_table_columns(mm, "Artists")  if "Artists" in tables else set()
    albums_cols  = mm_table_columns(mm, "Albums")   if "Albums"  in tables else set()
    genres_cols  = mm_table_columns(mm, "Genres")   if "Genres"  in tables else set()

    # Resolve each alias to an actual column or None
    resolved: dict[str, str | None] = {}
    for alias, candidates in MM_COLUMNS["Songs"]:
        resolved[f"songs.{alias}"] = mm_first_existing(songs_cols, candidates)
    for alias, candidates in MM_COLUMNS["Artists"]:
        resolved[f"artists.{alias}"] = mm_first_existing(artists_cols, candidates)
    for alias, candidates in MM_COLUMNS["Albums"]:
        resolved[f"albums.{alias}"] = mm_first_existing(albums_cols, candidates)
    for alias, candidates in MM_COLUMNS["Genres"]:
        resolved[f"genres.{alias}"] = mm_first_existing(genres_cols, candidates)

    # Helper: produce either `alias.col AS outname` or `NULL AS outname` if missing
    def pick(key: str, out: str) -> str:
        col = resolved[key]
        table_prefix = key.split(".")[0]
        
        # If the JOIN for this table will be skipped, fallback to inline Songs columns or NULL
        if table_prefix == "artists" and not resolved["songs.id_artist"]:
            if out == "artist" and "Artist" in songs_cols: return f"s.Artist AS {out}"
            return f"NULL AS {out}"
        if table_prefix == "genres" and not resolved["songs.id_genre"]:
            if out == "genre" and "Genre" in songs_cols: return f"s.Genre AS {out}"
            return f"NULL AS {out}"
        if table_prefix == "albums" and not resolved["songs.id_album"]:
            if out == "album" and "Album" in songs_cols: return f"s.Album AS {out}"
            return f"NULL AS {out}"

        if col is None:
            return f"NULL AS {out}"
            
        table_alias = {"songs": "s", "artists": "a", "albums": "al", "genres": "g"}[table_prefix]
        return f"{table_alias}.{col} AS {out}"

    # "artists" alias is for track artist; use "aa" for album artist (same table)
    def pick_album_artist(out: str) -> str:
        col = resolved["artists.artist_name"]
        can_join_aa = (resolved["songs.id_album"] and resolved["albums.id_album_artist"] and 
                       resolved["artists.id"] and "Artists" in tables)
        
        if not can_join_aa:
            if "AlbumArtist" in songs_cols: return f"s.AlbumArtist AS {out}"
            return f"NULL AS {out}"
            
        return f"aa.{col} AS {out}" if col else f"NULL AS {out}"

    # Build the SELECT clause column-by-column
    select_parts = [
        "s.ID AS id",
        pick("songs.title",           "title"),
        pick("songs.year",            "year"),
        pick("songs.length_ms",       "length_ms"),
        pick("songs.path",            "path"),
        pick("songs.rating_0_100",    "rating_0_100"),
        pick("songs.play_count",      "play_count"),
        pick("songs.date_added_ole",  "date_added_ole"),
        pick("songs.last_played_ole", "last_played_ole"),
        pick("songs.bpm",             "bpm"),
        pick("songs.custom1",         "custom1"),
        pick("songs.custom2",         "custom2"),
        pick("artists.artist_name",   "artist"),
        pick("albums.album_name",     "album"),
        pick_album_artist(            "album_artist"),
        pick("genres.genre_name",     "genre"),
    ]

    # Build FROM with LEFT JOINs only for tables whose join key exists
    from_parts = ["FROM Songs s"]
    if resolved["songs.id_artist"] and resolved["artists.id"] and "Artists" in tables:
        from_parts.append(f"LEFT JOIN Artists a  ON a.{resolved['artists.id']} = s.{resolved['songs.id_artist']}")
    if resolved["songs.id_album"] and resolved["albums.id"] and "Albums" in tables:
        from_parts.append(f"LEFT JOIN Albums al ON al.{resolved['albums.id']} = s.{resolved['songs.id_album']}")
        if resolved["albums.id_album_artist"] and resolved["artists.id"] and "Artists" in tables:
            from_parts.append(f"LEFT JOIN Artists aa ON aa.{resolved['artists.id']} = al.{resolved['albums.id_album_artist']}")
    if resolved["songs.id_genre"] and resolved["genres.id"] and "Genres" in tables:
        from_parts.append(f"LEFT JOIN Genres g  ON g.{resolved['genres.id']} = s.{resolved['songs.id_genre']}")

    sql = "SELECT\n    " + ",\n    ".join(select_parts) + "\n" + "\n".join(from_parts)
    return sql, resolved


def cmd_mm_inspect(args) -> None:
    """Diagnostic: dump MediaMonkey schema summary for the tables we care about."""
    mm_path = Path(args.mm_db)
    if not mm_path.exists():
        print(f"Error: MM.DB not found at {mm_path}", file=sys.stderr)
        sys.exit(1)
    try:
        mm = sqlite3.connect(f"file:{mm_path}?mode=ro", uri=True, timeout=30)
        mm.create_collation("IUNICODE", lambda x, y: 1 if x.lower() > y.lower() else -1 if x.lower() < y.lower() else 0)
    except sqlite3.OperationalError as e:
        print(f"Error opening MM.DB: {e}", file=sys.stderr)
        sys.exit(1)

    print(f"MediaMonkey database: {mm_path}")

    # DBInfo table (if present) usually tells us the MM version
    try:
        info = mm.execute("SELECT * FROM DBInfo").fetchall()
        print(f"\nDBInfo: {info}")
    except sqlite3.OperationalError:
        print("\n(no DBInfo table)")

    print("\nTables present:")
    tables = [row[0] for row in mm.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
    ).fetchall()]
    for t in tables:
        try:
            count = mm.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            print(f"  {t:<35} {count:>8,} rows")
        except sqlite3.OperationalError as e:
            print(f"  {t:<35} (Skipped: {e})")

    print("\nColumn structure for key tables:")
    for t in ("Songs", "Artists", "Albums", "Genres"):
        if t not in tables:
            print(f"  [{t}] -- not present!")
            continue
        print(f"\n  [{t}]")
        for row in mm.execute(f"PRAGMA table_info({t})").fetchall():
            # row = (cid, name, type, notnull, default, pk)
            pk = " (PK)" if row[5] else ""
            nn = " NOT NULL" if row[3] else ""
            print(f"    {row[1]:<25} {row[2]:<15}{nn}{pk}")

    # Try to auto-build the query and show what it resolved to
    print("\nAuto-built query column resolution:")
    try:
        sql, resolved = mm_build_query(mm)
        for alias, actual in sorted(resolved.items()):
            status = actual if actual else "(MISSING)"
            print(f"  {alias:<35} -> {status}")
        print("\nGenerated SQL:")
        print(sql)
    except RuntimeError as e:
        print(f"  ERROR: {e}")

    mm.close()


def cmd_mediamonkey(args) -> None:
    conn = open_db(args.music_db)

    mm_path = Path(args.mm_db)
    if not mm_path.exists():
        print(f"Error: MM.DB not found at {mm_path}", file=sys.stderr)
        sys.exit(1)

    print(f"Reading MediaMonkey database: {mm_path}")
    try:
        mm = sqlite3.connect(f"file:{mm_path}?mode=ro", uri=True, timeout=30)
        mm.create_collation("IUNICODE", lambda x, y: 1 if x.lower() > y.lower() else -1 if x.lower() < y.lower() else 0)
    except sqlite3.OperationalError as e:
        print(f"Error opening MM.DB (is MediaMonkey running?): {e}", file=sys.stderr)
        sys.exit(1)

    # Build a query that adapts to whatever MM version/schema is actually present
    try:
        sql, resolved = mm_build_query(mm)
    except RuntimeError as e:
        print(f"Error: {e}", file=sys.stderr)
        print("Run 'music_ingest.py mm-inspect --mm-db ...' to dump the schema.", file=sys.stderr)
        sys.exit(1)

    # Report any missing fields so the user knows what data won't come through
    missing = [k for k, v in resolved.items() if v is None]
    if missing and args.verbose:
        print(f"Note: these fields are missing from your MM schema and will be NULL: {', '.join(missing)}")

    # Use Row factory so we access columns by name — robust against SELECT column reordering
    mm.row_factory = sqlite3.Row

    try:
        rows = mm.execute(sql).fetchall()
    except sqlite3.OperationalError as e:
        print(f"MM query failed despite schema probing: {e}", file=sys.stderr)
        print("\nRun 'music_ingest.py mm-inspect --mm-db ...' for a diagnostic dump.", file=sys.stderr)
        print("\nGenerated SQL was:\n" + sql, file=sys.stderr)
        sys.exit(1)

    print(f"Found {len(rows):,} tracks in MediaMonkey.")

    jf_rows = conn.execute("SELECT song_id, audio_path, artist, title FROM songs").fetchall()
    path_idx = {normalise_path_for_match(r[1]): r[0] for r in jf_rows if r[1]}
    name_idx: dict[tuple[str, str], int] = {}
    for sid, _, art, tit in jf_rows:
        name_idx[(normalise(art), normalise(tit))] = sid

    stats = {"mm_rows": len(rows), "matched_path": 0, "matched_fuzzy": 0,
             "inserted_new": 0, "skipped": 0}

    for row in tqdm(rows, unit="track", dynamic_ncols=True):
        title           = row["title"]
        artist          = row["artist"]
        album           = row["album"]
        album_artist    = row["album_artist"]
        year            = row["year"]
        genre           = row["genre"]
        length_ms       = row["length_ms"]
        path            = row["path"]
        rating_0_100    = row["rating_0_100"]
        play_count      = row["play_count"]
        date_added_ole  = row["date_added_ole"]
        last_played_ole = row["last_played_ole"]
        bpm             = row["bpm"]
        custom1         = row["custom1"]
        custom2         = row["custom2"]

        if not title or not artist:
            stats["skipped"] += 1
            continue

        rating_5  = int(round(rating_0_100 / 20.0)) if rating_0_100 and rating_0_100 > 0 else None
        duration  = (length_ms / 1000.0) if length_ms else None
        date_add  = ole_to_iso(date_added_ole)
        last_play = ole_to_iso(last_played_ole)
        sig       = compute_significance(rating_5, play_count or 0)
        now       = datetime.now().isoformat(timespec="seconds")

        song_id = None
        if path:
            song_id = path_idx.get(normalise_path_for_match(path))
            if song_id:
                stats["matched_path"] += 1
        if not song_id:
            song_id = name_idx.get((normalise(artist), normalise(title)))
            if song_id:
                stats["matched_fuzzy"] += 1

        if song_id:
            conn.execute("""
                UPDATE songs
                SET play_count=?, rating=?, date_added=?, last_played=?, bpm=?,
                    mm_custom1=?, mm_custom2=?, significance_score=?,
                    source = CASE WHEN source='jellyfin' THEN 'both' ELSE source END,
                    updated_at=?
                WHERE song_id=?
            """, (play_count or 0, rating_5, date_add, last_play, bpm,
                  custom1, custom2, sig, now, song_id))
        else:
            era_start = (year - 2) if year else None
            era_end   = (year + 2) if year else None
            try:
                conn.execute("""
                    INSERT INTO songs (
                        title, artist, album, album_artist, release_year, genre,
                        duration_sec, audio_path, play_count, rating, date_added,
                        last_played, bpm, mm_custom1, mm_custom2,
                        era_start, era_end, significance_score,
                        source, ingested_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (title, artist, album, album_artist, year, genre,
                      duration, path, play_count or 0, rating_5, date_add,
                      last_play, bpm, custom1, custom2,
                      era_start, era_end, sig, "mediamonkey", now, now))
                stats["inserted_new"] += 1
            except sqlite3.IntegrityError:
                stats["skipped"] += 1

    conn.commit()
    mm.close()
    log_run(conn, "mediamonkey", stats)
    conn.close()

    print(f"\nMediaMonkey merge complete.")
    print(f"  Tracks in MM:              {stats['mm_rows']:>6,}")
    print(f"  Matched by path:           {stats['matched_path']:>6,}")
    print(f"  Matched by artist+title:   {stats['matched_fuzzy']:>6,}")
    print(f"  Inserted as MM-only:       {stats['inserted_new']:>6,}")
    print(f"  Skipped (collision/empty): {stats['skipped']:>6,}")


# ─── phase 4a: genre themes ───────────────────────────────────────────────────

GENRE_THEMES: list[tuple[list[str], list[str]]] = [
    (["folk", "singer-songwriter", "acoustic"],
     ["acoustic", "reflective", "earthy", "intimate", "storytelling"]),
    (["celtic", "irish", "scottish", "traditional"],
     ["sea", "rain", "diaspora", "pastoral", "old", "windswept"]),
    (["blues"],
     ["melancholy", "smoke", "night", "longing", "rain", "heat"]),
    (["rock", "classic rock", "hard rock"],
     ["motion", "road", "energy", "outdoors", "crowd", "dust"]),
    (["punk", "post-punk"],
     ["urban", "edge", "youth", "graffiti", "tension"]),
    (["grunge", "alternative", "indie"],
     ["overcast", "interior", "solitude", "youth", "cold"]),
    (["country", "americana", "bluegrass"],
     ["rural", "dust", "horizon", "family", "distance"]),
    (["jazz", "bebop", "swing"],
     ["night", "city", "smoke", "elegance", "reflection"]),
    (["classical", "baroque", "romantic", "orchestral"],
     ["grandeur", "architecture", "ceremony", "stillness", "light"]),
    (["reggae", "ska", "dub"],
     ["sun", "water", "warmth", "ease", "coast"]),
    (["electronic", "ambient", "synth"],
     ["night", "interior", "neon", "geometry", "water"]),
    (["world", "ethnic", "african", "latin"],
     ["colour", "gathering", "sun", "rhythm", "travel"]),
    (["christmas", "holiday"],
     ["family", "indoors", "warmth", "winter", "celebration"]),
    (["soundtrack", "score", "film"],
     ["cinematic", "landscape", "narrative"]),
    (["pop"],
     ["colour", "crowd", "youth", "light"]),
]


def cmd_themes_genre(args) -> None:
    conn = open_db(args.music_db)
    rows = conn.execute("SELECT song_id, genre FROM songs WHERE genre IS NOT NULL").fetchall()
    stats = {"songs_tagged": 0, "themes_added": 0}

    for song_id, genre in tqdm(rows, unit="song", dynamic_ncols=True):
        g = (genre or "").lower()
        matched: set[str] = set()
        for substrs, themes in GENRE_THEMES:
            if any(s in g for s in substrs):
                matched.update(themes)
        if matched:
            stats["songs_tagged"] += 1
            for theme in matched:
                before = conn.total_changes
                conn.execute(
                    "INSERT OR IGNORE INTO song_themes VALUES (?, ?, ?, ?)",
                    (song_id, theme, 1.0, "genre"),
                )
                if conn.total_changes > before:
                    stats["themes_added"] += 1

    conn.commit()
    log_run(conn, "themes-genre", stats)
    conn.close()
    print(f"\nGenre theme tagging complete: {stats['songs_tagged']:,} songs, {stats['themes_added']:,} themes.")


# ─── phase 4b: MusicBrainz artist-tag enrichment ──────────────────────────────

def cmd_themes_musicbrainz(args) -> None:
    if not REQUESTS_AVAILABLE:
        print("Error: 'requests' not installed. pip install requests", file=sys.stderr)
        sys.exit(1)

    conn = open_db(args.music_db)
    headers = {"User-Agent": "MemoryJukebox/0.2 (personal archival use)"}
    stats = {"artist_queries": 0, "themes_added": 0, "errors": 0}

    artist_rows = conn.execute("""
        SELECT DISTINCT a.artist_id, a.musicbrainz_artist_id
        FROM artists a
        WHERE a.musicbrainz_artist_id IS NOT NULL
    """).fetchall()

    print(f"Querying MusicBrainz for {len(artist_rows):,} artists (~1/sec)...")
    for artist_id, mbid in tqdm(artist_rows, unit="artist", dynamic_ncols=True):
        try:
            url = f"https://musicbrainz.org/ws/2/artist/{mbid}?inc=tags&fmt=json"
            r = requests.get(url, headers=headers, timeout=15)
            if r.status_code != 200:
                stats["errors"] += 1
                time.sleep(1.1)
                continue
            tags = r.json().get("tags", []) or []
            song_ids = [row[0] for row in conn.execute(
                "SELECT song_id FROM songs WHERE artist_id = ?", (artist_id,)
            ).fetchall()]
            for tag in tags:
                name = (tag.get("name") or "").strip().lower()
                count = tag.get("count") or 1
                if not name or len(name) > 40:
                    continue
                for sid in song_ids:
                    before = conn.total_changes
                    conn.execute(
                        "INSERT OR IGNORE INTO song_themes VALUES (?, ?, ?, ?)",
                        (sid, name, float(max(1, count)), "musicbrainz"),
                    )
                    if conn.total_changes > before:
                        stats["themes_added"] += 1
            stats["artist_queries"] += 1
            conn.commit()
        except Exception:
            stats["errors"] += 1
        time.sleep(1.1)

    log_run(conn, "themes-musicbrainz", stats)
    conn.close()
    print(f"\nMusicBrainz complete. Artists queried: {stats['artist_queries']:,}  Themes: {stats['themes_added']:,}  Errors: {stats['errors']:,}")


# ─── phase 4c: LLM themes grounded in bio + lyrics ────────────────────────────

LLM_PROMPT = """You are tagging a song for a personal photo-jukebox. The themes will be used to match photos by mood and setting.

Song: "{title}"
Artist: {artist}
Album: {album}
Year: {year}
Genre: {genre}

{bio_block}{lyrics_block}
Give 5-10 themes this song evokes, focusing on:
- Settings: locations, environments, times of day (e.g. "coast", "dusk", "kitchen")
- Moods: emotional qualities (e.g. "melancholy", "yearning", "celebration")
- Concrete imagery: things one might see (e.g. "road", "rain", "crowd")

Do NOT use musical jargon (tempo, chords, vocals) or generic words (good, nice, song).
Respond with JSON only: {{"themes": ["theme1", "theme2", ...]}}"""


def build_llm_prompt(row: dict) -> str:
    bio_block = ""
    if row.get("biography"):
        bio_block = f"Artist background: {row['biography'][:800]}\n\n"
    lyrics_block = ""
    if row.get("lyrics"):
        lyrics_block = f"Lyrics excerpt:\n{row['lyrics'][:1200]}\n\n"
    return LLM_PROMPT.format(
        title=row["title"],
        artist=row["artist"],
        album=row.get("album") or "(unknown)",
        year=row.get("release_year") or "(unknown)",
        genre=row.get("genre") or "(unknown)",
        bio_block=bio_block,
        lyrics_block=lyrics_block,
    )


def cmd_themes_llm(args) -> None:
    if not OLLAMA_AVAILABLE:
        print("Error: 'ollama' package not installed. pip install ollama", file=sys.stderr)
        sys.exit(1)

    conn = open_db(args.music_db)

    where = ["NOT EXISTS (SELECT 1 FROM song_themes t WHERE t.song_id = s.song_id AND t.source = 'llm')"]
    params: list = []
    if args.min_significance is not None:
        where.append("s.significance_score >= ?")
        params.append(args.min_significance)
    if args.year_from is not None and args.year_to is not None:
        where.append("s.release_year BETWEEN ? AND ?")
        params.extend([args.year_from, args.year_to])
    if args.require_lyrics:
        where.append("s.lyrics IS NOT NULL")

    sql = f"""
        SELECT s.song_id, s.title, s.artist, s.album, s.release_year, s.genre,
               s.lyrics, a.biography
        FROM songs s
        LEFT JOIN artists a ON a.artist_id = s.artist_id
        WHERE {' AND '.join(where)}
        ORDER BY s.significance_score DESC, s.release_year DESC
    """
    if args.limit:
        sql += f" LIMIT {int(args.limit)}"

    rows = conn.execute(sql, params).fetchall()
    if not rows:
        print("No songs match those filters.")
        conn.close()
        return

    print(f"Generating LLM themes for {len(rows):,} songs using '{args.model}' at {args.ollama_host}")
    client = ollama.Client(host=args.ollama_host)
    stats = {"processed": 0, "themes_added": 0, "errors": 0}

    for r in tqdm(rows, unit="song", dynamic_ncols=True):
        song_id, title, artist, album, year, genre, lyrics, biography = r
        row_dict = {
            "title": title, "artist": artist, "album": album,
            "release_year": year, "genre": genre,
            "lyrics": lyrics, "biography": biography,
        }
        prompt = build_llm_prompt(row_dict)
        try:
            resp = client.chat(
                model=args.model,
                messages=[{"role": "user", "content": prompt}],
                options={"temperature": 0.3},
            )
            text = resp.message.content.strip()
            text = re.sub(r"^```[a-z]*\n?", "", text)
            text = re.sub(r"\n?```$", "", text)
            data = json.loads(text)
            for theme in data.get("themes", []):
                t = str(theme).lower().strip()
                if t and len(t) < 40:
                    before = conn.total_changes
                    conn.execute(
                        "INSERT OR IGNORE INTO song_themes VALUES (?, ?, ?, ?)",
                        (song_id, t, 1.0, "llm"),
                    )
                    if conn.total_changes > before:
                        stats["themes_added"] += 1
            stats["processed"] += 1
            conn.commit()
        except Exception:
            stats["errors"] += 1

    log_run(conn, "themes-llm", stats)
    conn.close()
    print(f"\nLLM themes complete. Processed: {stats['processed']:,}  Added: {stats['themes_added']:,}  Errors: {stats['errors']:,}")


# ─── report ────────────────────────────────────────────────────────────────────

def cmd_report(args) -> None:
    conn = open_db(args.music_db)
    print("\n=== Memory Jukebox music-ingest report ===\n")

    total_songs   = conn.execute("SELECT COUNT(*) FROM songs").fetchone()[0]
    total_artists = conn.execute("SELECT COUNT(*) FROM artists").fetchone()[0]
    with_lyrics   = conn.execute("SELECT COUNT(*) FROM songs WHERE lyrics IS NOT NULL").fetchone()[0]
    with_audio    = conn.execute("SELECT COUNT(*) FROM songs WHERE audio_path IS NOT NULL").fetchone()[0]
    with_sig      = conn.execute("SELECT COUNT(*) FROM songs WHERE significance_score > 0").fetchone()[0]
    with_bio      = conn.execute("SELECT COUNT(*) FROM artists WHERE biography IS NOT NULL").fetchone()[0]

    print(f"Songs:   {total_songs:,}    with audio: {with_audio:,}    with lyrics: {with_lyrics:,}    with significance: {with_sig:,}")
    print(f"Artists: {total_artists:,}   with biography: {with_bio:,}")
    print()

    print("Source breakdown:")
    for src, n in conn.execute("SELECT source, COUNT(*) FROM songs GROUP BY source ORDER BY 2 DESC"):
        print(f"  {src or '(null)':<15} {n:>6,}")

    if with_sig > 0:
        print("\nTop 20 songs by significance:")
        for t, a, y, pc, r, s in conn.execute("""
            SELECT title, artist, release_year, play_count, rating, significance_score
            FROM songs WHERE significance_score > 0
            ORDER BY significance_score DESC LIMIT 20
        """):
            stars = "*" * (r or 0) + "-" * (5 - (r or 0))
            print(f"  {s:>5.2f}  {stars}  {pc:>4} plays  {y or '----'}  {(a or '')[:25]:<25}  {(t or '')[:40]}")

        bump = conn.execute("""
            SELECT COUNT(*), AVG(significance_score)
            FROM songs WHERE release_year BETWEEN 1971 AND 1991
        """).fetchone()
        print(f"\nReminiscence-bump era (1971-1991):  {bump[0]:,} songs, avg significance {bump[1] or 0:.2f}")

    themes_total = conn.execute("SELECT COUNT(*) FROM song_themes").fetchone()[0]
    if themes_total:
        print("\nTheme sources:")
        for src, n in conn.execute("SELECT source, COUNT(*) FROM song_themes GROUP BY source ORDER BY 2 DESC"):
            print(f"  {src:<15} {n:>6,}")

        print("\nTop 15 themes by coverage:")
        for theme, n in conn.execute("""
            SELECT theme, COUNT(DISTINCT song_id) FROM song_themes
            GROUP BY theme ORDER BY 2 DESC LIMIT 15
        """):
            print(f"  {theme:<25} {n:>5,} songs")

    conn.close()


# ─── entry point ───────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Ingest Jellyfin + MediaMonkey music metadata into a standalone music_index.db."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    def add_music_db(p):
        p.add_argument("--music-db", required=True, type=Path,
                       help="Path to music_index.db (created if it does not exist)")

    p_init = sub.add_parser("init", help="Create music tables")
    add_music_db(p_init)
    p_init.set_defaults(func=cmd_init)

    p_jf = sub.add_parser("jellyfin", help="Scan Jellyfin album.nfo and artist.nfo files")
    add_music_db(p_jf)
    p_jf.add_argument("--nfo-root", required=True, help="Root directory of Jellyfin music library")
    p_jf.add_argument("--verbose", action="store_true")
    p_jf.set_defaults(func=cmd_jellyfin)

    p_ly = sub.add_parser("lyrics", help="Scan LRC files and attach lyrics to songs")
    add_music_db(p_ly)
    p_ly.add_argument("--music-root", required=True, help="Root directory containing LRC files")
    p_ly.set_defaults(func=cmd_lyrics)

    p_mm = sub.add_parser("mediamonkey", help="Merge MediaMonkey MM.DB data")
    add_music_db(p_mm)
    p_mm.add_argument("--mm-db", required=True, help="Path to MediaMonkey MM.DB")
    p_mm.add_argument("--verbose", action="store_true", help="Report missing schema fields")
    p_mm.set_defaults(func=cmd_mediamonkey)

    p_mi = sub.add_parser("mm-inspect",
                          help="Diagnostic: dump MediaMonkey schema (no music-db required)")
    p_mi.add_argument("--mm-db", required=True, help="Path to MediaMonkey MM.DB")
    p_mi.set_defaults(func=cmd_mm_inspect)

    p_tg = sub.add_parser("themes-genre", help="Apply genre-based theme dictionary")
    add_music_db(p_tg)
    p_tg.set_defaults(func=cmd_themes_genre)

    p_tm = sub.add_parser("themes-musicbrainz", help="Enrich themes via MusicBrainz artist-tag API")
    add_music_db(p_tm)
    p_tm.set_defaults(func=cmd_themes_musicbrainz)

    p_tl = sub.add_parser("themes-llm", help="Generate themes via local Ollama LLM")
    add_music_db(p_tl)
    p_tl.add_argument("--model", default="llama3.1:8b")
    p_tl.add_argument("--ollama-host", default="http://192.168.1.20:11434")
    p_tl.add_argument("--min-significance", type=float, default=0.5)
    p_tl.add_argument("--year-from", type=int)
    p_tl.add_argument("--year-to",   type=int)
    p_tl.add_argument("--require-lyrics", action="store_true",
                      help="Only process songs with lyrics attached")
    p_tl.add_argument("--limit", type=int)
    p_tl.set_defaults(func=cmd_themes_llm)

    p_rp = sub.add_parser("report", help="Show a summary")
    add_music_db(p_rp)
    p_rp.set_defaults(func=cmd_report)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
