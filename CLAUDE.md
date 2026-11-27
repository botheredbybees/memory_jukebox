# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project overview

`memory-jukebox` is a personal music-photo reminiscence tool. This repo holds only the **music metadata ingest pipeline** (`music_ingest.py`). The companion photo pipeline lives in `photo-dedupe`; the jukebox player is not yet built.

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

Run `pytest` from the repo root. The suite in `tests/` covers the `jukebox/` package only, not `music_ingest.py`.

## Manual testing

`music_ingest.py` has no automated tests. The `test/` fixtures mentioned below do not exist in the repo. Use the sample fixtures in `examples/` and `test/` (see `programmers_notes.md` § "Minimum test fixture"):

```bash
python music_ingest.py init     --music-db /tmp/test.db
python music_ingest.py jellyfin --music-db /tmp/test.db --nfo-root test/music
python music_ingest.py lyrics   --music-db /tmp/test.db --music-root test/music
python music_ingest.py themes-genre --music-db /tmp/test.db
python music_ingest.py report   --music-db /tmp/test.db
```

Expected output: 1 artist, 27 songs, 1 lyric attached, 135 genre-themes.

## Architecture

Everything lives in one file: `music_ingest.py` (~1000 lines). Top-to-bottom layout:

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

### Data model

```
artists (1) ─< songs (1) ─< song_themes
```

All three enrichment phases write to `song_themes` with different `source` values (`'genre'`, `'musicbrainz'`, `'llm'`). The `significance_score` on `songs` is `log(play_count+1) × (rating/5.0)` — populated only by the MediaMonkey phase.

### Resumability pattern

- Every phase is independently re-runnable. Commits happen per file/artist, not at end of phase — safe to interrupt.
- LLM phase uses a `NOT EXISTS (SELECT 1 FROM song_themes WHERE ...)` guard to skip already-processed songs.
- Jellyfin phase UPDATEs bibliographic fields without clobbering MediaMonkey play-stats.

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
