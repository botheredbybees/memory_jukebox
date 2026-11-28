# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project overview

`memory-jukebox` is a personal music-photo reminiscence tool. This repo holds two things: the **music metadata ingest pipeline** (`music_ingest.py`, one file) and the **`jukebox/` package**, which tags songs, embeds them, matches them to photos in the companion photo database (kept in `photo-dedupe`) and serves a page as a Flask blueprint for an existing host app. `music_ingest.py` is separate from the package and the package must not change it.

See `README.md` for user-facing usage, `design.md` for architectural rationale, and `programmers_notes.md` for implementation gotchas and schema details.

## Running the pipeline

```bash
# No build step. Direct Python invocation:
python music_ingest.py init --music-db /path/to/music_index.db
python music_ingest.py jellyfin  --music-db ... --nfo-root D:\music
python music_ingest.py lyrics    --music-db ... --music-root D:\music
python music_ingest.py mediamonkey --music-db ... --mm-db "%APPDATA%\MediaMonkey5\MM5.DB"
python music_ingest.py themes-genre       --music-db ...
python music_ingest.py themes-musicbrainz --music-db ...
python music_ingest.py themes-llm         --music-db ... --year-from 1971 --year-to 1991
python music_ingest.py report --music-db ...
```

Requirements: Python 3.10+. Optional deps (`requests`, `ollama`, `tqdm`) — the script degrades gracefully without them.

## Running tests

Run `pytest` from the repo root (Flask must be installed: `pip install -r requirements.txt`). The suite in `tests/` covers the `jukebox/` package only, not `music_ingest.py`.

## Manual testing

`music_ingest.py` has no automated tests, and the sample fixtures (`test/`, `examples/`) do not exist in the repo; the `jukebox/` tests build their own invented data. To try the ingest, build a small fixture yourself (see `programmers_notes.md` § "Minimum test fixture"):

```bash
python music_ingest.py init     --music-db /tmp/test.db
python music_ingest.py jellyfin --music-db /tmp/test.db --nfo-root test/music
python music_ingest.py lyrics   --music-db /tmp/test.db --music-root test/music
python music_ingest.py themes-genre --music-db /tmp/test.db
python music_ingest.py report   --music-db /tmp/test.db
```

Expected output: 1 artist, 27 songs, 1 lyric attached, 135 genre-themes.

## Architecture

The ingest is one file, `music_ingest.py` (~1000 lines); the jukebox is the `jukebox/` package (below). Top-to-bottom layout of `music_ingest.py`:

```
imports + optional-dependency flags
SCHEMA (SQL string, applied idempotently via CREATE TABLE IF NOT EXISTS)
helpers: open_db, normalise, ole_to_iso, compute_significance, parse_xml_forgiving, ...
cmd_init
Jellyfin phase: parse_artist_nfo, parse_album_nfo, match_audio_to_track, upsert_artist, cmd_jellyfin
LRC phase: clean_lrc_text, cmd_lyrics
MediaMonkey phase: MM_QUERY, cmd_mediamonkey
Genre themes: GENRE_THEMES dict, cmd_themes_genre
MusicBrainz themes: cmd_themes_musicbrainz
LLM themes: LLM_PROMPT, build_llm_prompt, cmd_themes_llm
cmd_report
main() — argparse dispatcher
```

### The `jukebox/` package

One line per module:

- `__main__.py`: the `python -m jukebox` commands. `config.py`: settings from `JUKEBOX_*` environment variables.
- `store.py`: opens the music index and adds the jukebox tables (`song_tags`, `song_vectors`, `listen_log`, `album_reviews`).
- `albums.py`: loads album review text from `album.nfo` files. `tagger.py`: tags songs with imagery and theme words (tiers; rule-based fallback).
- `llm.py`: clients for the generate and embed model server. `embed.py`: embeds a song's tag text.
- `photos.py`: read-only access to the photo database (Postgres with pgvector). `match.py`: ranks a song's nearest photos.
- `service.py`: pick a song, search, listen log (no web code). `web.py` and `templates/`, `static/`: the Flask blueprint and page.
- `trial.py`: blind comparison of candidate generate models.

### Data model

```
artists (1) ─< songs (1) ─< song_themes
```

All three enrichment phases write to `song_themes` with different `source` values (`'genre'`, `'musicbrainz'`, `'llm'`). The `significance_score` on `songs` is `log(play_count+1) × (rating/5.0)` — populated only by the MediaMonkey phase.

### Resumability pattern

- Every phase is independently re-runnable. Commits happen per file/artist, not at end of phase — safe to interrupt.
- LLM phase uses a `NOT EXISTS (SELECT 1 FROM song_themes WHERE ...)` guard to skip already-processed songs.
- Jellyfin phase UPDATEs bibliographic fields without clobbering MediaMonkey play-stats.

## Jukebox package

Commands (`python -m jukebox <command>`). Every command needs `JUKEBOX_DB`, except `favourites scan`. Exit code 2 means a bad config or database; 3 means it stopped because the model server was unavailable or gave 10 unusable replies in a row (what was done is kept; run it again to resume).

| Command | Purpose | Also needs |
|---|---|---|
| `albums` | load album review text from `album.nfo` files | none |
| `tag [--limit N] [--favourites]` | tag songs that have lyrics; with `--favourites`, tag only the imported favourites, in every tier | `JUKEBOX_GEN_HOST`, `JUKEBOX_GEN_MODEL` |
| `embed [--limit N]` | embed tagged songs that have no vector | `JUKEBOX_EMBED_HOST` (`JUKEBOX_EMBED_MODEL` is optional) |
| `embed --reset --yes` | only delete every stored song vector, after changing the embed model (without `--yes` it deletes nothing and exits 2); then run `embed` again | none |
| `inspect-photos` | list the vector columns and indexes of the photo database (read-only) | `JUKEBOX_PG_DSN` |
| `trial --models HOST=MODEL,HOST=MODEL ...` | blind comparison of generate models on the tagging prompt; song sources are `--ids`, `--favourites N`, `--random N` (at least one) | none (hosts are in `--models`) |
| `favourites scan DIR ...`, `favourites import FILE` | build and load the favourites list (see "Favourites" below) | `JUKEBOX_DB` for `import` only |

Order: `albums`, `tag`, `embed`, then run the page inside the host app. A song not yet tagged is tagged and embedded on its first pick, so the batch commands are an optional head start.

Environment variable names (set them in the environment; no values belong in this repo): `JUKEBOX_DB`, `JUKEBOX_MUSIC_ROOT`, `JUKEBOX_GEN_HOST`, `JUKEBOX_GEN_MODEL`, `JUKEBOX_EMBED_HOST`, `JUKEBOX_EMBED_MODEL`, `JUKEBOX_PG_DSN`. The host app, which serves the page, uses all of them.

### Favourites

The owner's favourite songs are kept in the `favourites` table (`song_id`, `source`) and are used three ways: the page's favourites view and hearts, `tag --favourites` (tags only them, in every tier), and `trial --favourites N`.

- `favourites scan DIR --layout albums|artist-album --source NAME` prints list lines from folder names only (needs no database; files are not read). `albums`: each folder is an album. `artist-album`: each folder is an artist holding album folders.
- `favourites import FILE [--dry-run]` matches the list to songs and replaces the rows of every source named in the file. `--dry-run` prints the report and writes nothing.
- `tag --favourites` tags only the favourites (lyrics first, then notes, then bare title and artist); plain `tag` is still needed for the rest. Run `albums` before `tag --favourites`, otherwise tier 2 songs get bare tier 3 tags and are skipped as already tagged from then on. `trial --favourites N` adds up to N favourites that have lyrics, at most one per album, after any `--ids` and before any `--random` picks, never repeating a song (same `--seed` for both).

List file format: UTF-8, one entry per line, three tab-separated columns: `source`, `artist`, `album`. A blank artist means any artist; a blank album means every song by the artist (both blank is an error). Lines starting with `#` and blank lines are ignored.

Matching: names are normalised (case, accents, punctuation, quotes, disc markers, a leading "the"), an album matches exactly first and then by close title, and a given artist must agree with the song's artist or album artist or the entry is rejected. Placeholder artists ("Various Artists") and albums ("Unknown Album") count as blank, and the report lists every entry that did not match. An artist agrees by equal name, by a whole-word run ("Pine" agrees with "Pine Orchard") or, for names of six or more characters, by close spelling. Matches that are only approximate (a close album title or a loose artist), and album-only matches that span several artists, get an `approximate:` line. "Unknown Artist" and "Unknown" are placeholders too. Each source also gets a line saying how many songs it now holds (was N).

A source whose entries matched no songs at all gets a warning on stderr and its rows are cleared (with `--dry-run`, "would be cleared"). Re-importing a source replaces its rows, so a bad list file can empty a source: run `--dry-run` first.

The list file is personal taste data. Keep it with the data (next to the database), outside this repo, and never commit it. No real names, artists or album titles belong in this repo's tests or docs; use invented ones.

Registering the page in a Flask host:

```python
from jukebox.web import make_blueprint
bp = make_blueprint(db_path=..., music_root=..., gen=GenerateClient(...), emb=EmbedClient(...),
                    source=PgPhotoSource(dsn), photo_url=host_photo_url, weights=Weights())
app.register_blueprint(bp, url_prefix="/jukebox")  # always mount under a prefix
```

`photo_url(rel_path)` is the host's own link to a photo; the blueprint never builds one. `make_blueprint` raises `FileNotFoundError` if `db_path` is not an existing file (so a mistyped path cannot create an empty database), so register it inside a try/except that logs the error and skips the page.

The optional `edit_url(rel_path)` (keyword-only, default `None`) is the host's link to open a photo in its editor: each pick match carries it as `"edit_url"` (a string or `null`; `null` when no function is given, the photo has no `rel_path`, or the function raises or returns an empty or non-string value, and the photo is still shown) and the page shows an "Open in Immich" link only for a value starting with a single `/` or `http://` or `https://`. The blueprint calls `photo_url` and `edit_url` synchronously for every kept photo on every pick (24 by default, up to 48), so each must return a plain string with no I/O; do slow work when the link is clicked.

Reel buttons: under each photo the page has Thumbs up, Thumbs down, **Never show this photo**, **Undo hide** (shown only after a hide) and **More photos**. They write `listen_log` events (`thumb_up`, `thumb_down`, `hide`, `unhide`; each needs a `photo_id`, `/api/log` answers 400 without one) and the next pick obeys them: a hidden photo is excluded for every song until an `unhide`, a thumbs-down photo is excluded for that song, a thumbs-up photo ranks first for that song (by an additive `liked` weight, so only when it is among the candidates the photo search returns). Thumbs down and Never show take the photo out of the reel at once. More photos sends the ids already shown as `exclude` to `/api/pick` and appends the new photos; when none are left it disables itself until another song is picked. A second open browser tab keeps showing a photo hidden in another tab until a song is picked there (the server honours the hide on every later fetch).

## Key implementation details

- **`match_audio_to_track`** tries three strategies: (1) position-prefix + title substring, (2) pure title substring, (3) positional index fallback. Strategy 3 can give wrong results on multi-disc albums.
- **`ole_to_iso`** converts MediaMonkey OLE dates (float days since 1899-12-30). Zero/negative → None. Values < 1 are filtered. Fragile — see `programmers_notes.md` if you see implausible dates like "1900-01-02".
- **`conn.total_changes` pattern** in `cmd_themes_genre` counts actual inserts vs. `INSERT OR IGNORE` no-ops. Don't replace it without an equivalent.
- **`source` column** on `songs` transitions from `'jellyfin'` → `'both'` inside the MediaMonkey UPDATE via `CASE WHEN` — not a separate step.
- **MusicBrainz `User-Agent` header** is required by their ToS — don't remove it.

## Coding conventions

- Type hints on public functions; `dict | None` over `Optional[dict]` (Python 3.10+ style).
- Early return over deep nesting — `parse_*_nfo` functions return `None` on unrecoverable issues.
- `print` to stdout for progress; `print(..., file=sys.stderr)` for errors. No logging module.
- Per-file try/except with a counter — individual failures never stop a phase.

## What not to add

- Web UI or live reporting (belongs in the player).
- Parallel phase execution (risks DB lock contention; bottleneck is MusicBrainz rate-limit and LLM forward pass anyway).
- "Smart" schema migration — deleting `music_index.db` and re-running is always the correct fix for schema confusion; all data is re-derivable from source files.
