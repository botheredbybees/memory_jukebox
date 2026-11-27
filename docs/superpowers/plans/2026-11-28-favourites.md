# Favourites list Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Turn two curated folder trees into a favourites list, then use it to tag favourites first, show them in the picker, and seed the model trial.

**Architecture:** A new `favourites` table in the jukebox's own schema, filled by `jukebox favourites import` from a plain tab-separated list; `jukebox favourites scan` writes that list from a folder tree. `jukebox/favourites.py` holds parsing, scanning and matching. The tagger, service/web layer and trial each gain a small favourites option reading that table.

**Tech Stack:** Python 3.12, SQLite, Flask blueprint (existing), pytest with `-W error`.

**Spec:** `docs/superpowers/specs/2026-11-28-favourites-design.md`

## Global Constraints

- `music_ingest.py` is not modified. No file is written under the music folders; folders are read by name only.
- No personal data in the repo: tests use invented names only; no favourites list file is committed.
- All new SQL uses bound parameters. The `favourites` table is created by `STORE_SCHEMA` in `jukebox/store.py` (`CREATE TABLE IF NOT EXISTS`), so existing databases gain it on open.
- Tests run with: `python -W error -m pytest -q -p no:cacheprovider -p no:asyncio` (use a venv with Flask installed; the system python lacks it).
- Exit codes follow the existing CLI: `2` for bad input or configuration, `3` for a model server that stopped a run.
- The tagging batch started earlier on the real index is unaffected: nothing here changes `run_batch`'s default behaviour (no argument = today's behaviour).

## Review Focus

- Accented and curly-quote names (Björk vs Bjork, "We’re" vs "We're"): both sides normalise the same way, so they match.
- A favourites entry list with CRLF line endings, a BOM, blank lines and `#` comment lines parses cleanly; a line with the wrong column count is a clear error naming the line number.
- `scan` on a missing path, a file, or a folder with unreadable children: a clear message and exit 2, no traceback; it never follows symlinks out of the tree.
- An empty `favourites` table: search, the favourites list, `tag --favourites` and `trial --favourites` all behave (empty result or a plain "no favourites" message), none crash.
- Re-importing the same list is idempotent; a song listed by two sources appears once in lists and counts.
- `GET /api/favourites` with a negative, non-numeric or huge `limit`/`offset`, and a `q` containing `%` or `_`: clamped or rejected with 400, `q` matched literally.

---

### Task 1: Favourites table, list parsing and matching

**Files:**
- Modify: `jukebox/store.py` (add the table to `STORE_SCHEMA`)
- Create: `jukebox/favourites.py`
- Test: `tests/test_favourites.py`, `tests/test_store.py`

**Interfaces:**
- Produces, in `jukebox/store.py` schema: `favourites (song_id INTEGER NOT NULL, source TEXT NOT NULL, PRIMARY KEY (song_id, source))`.
- Produces, in `jukebox/favourites.py`:
  - `@dataclass(frozen=True) class Entry: source: str; artist: str; album: str` (blank string = unspecified).
  - `def parse_entries(text: str) -> list[Entry]`: tab-separated `source<TAB>artist<TAB>album`; ignores blank lines and lines starting `#`; tolerates a BOM and CRLF; strips each field; a line without exactly three columns, or with a blank source, raises `ValueError` whose message names the 1-based line number; an entry with both artist and album blank is also a `ValueError`.
  - `def normalise(text: str) -> str`: lowercase; accents folded (NFKD, combining marks dropped); curly quotes to plain; every run of non-alphanumeric characters (underscore included) becomes one space; disc markers removed (`(Disc 1)`, `[Disc 2]`, `Disc 3`, `CD1`, `Disk 4`, any case); a leading `the ` dropped; ends trimmed.
  - `@dataclass class MatchResult: entry: Entry; status: str; song_ids: list[int]; note: str`, where `status` is `"matched"`, `"unmatched"` or `"rejected"`.
  - `def match_entries(conn, entries: list[Entry]) -> list[MatchResult]`: builds an in-memory index of the songs once, then matches each entry by the rules in the spec's Approach section: album compared by `normalise`, exact first then `difflib` ratio >= 0.88; when an artist is given it must agree with the song's `artist` or `album_artist` (normalised equal, or one contains the other and is at least 4 characters, or ratio >= 0.8), otherwise `"rejected"` with the note naming the artist the album was found under; the artists `Compilations` and `Various Artists` and the album `Unknown Album` count as blank; artist-only entries (blank album) match every song whose normalised artist or album_artist equals the normalised entry artist, no fuzzy step; no match is `"unmatched"`.
  - `@dataclass class ImportReport: results: list[MatchResult]; sources: list[str]; songs: int` (distinct matched songs) and properties `matched`, `unmatched`, `rejected` (entry counts).
  - `def import_entries(conn, entries: list[Entry], *, dry_run: bool = False) -> ImportReport`: in one transaction, for each source named in `entries` delete that source's existing rows then insert the matched `(song_id, source)` pairs; `dry_run=True` writes nothing.
  - `def favourite_song_ids(conn) -> list[int]`: distinct song ids across all sources, ascending.
  - `def format_report(report: ImportReport) -> str`: one summary line (entries, matched, unmatched, rejected, songs), then one line per unmatched or rejected entry showing source, artist, album and the note.

- [ ] **Step 1: Write failing tests** in `tests/test_favourites.py` using an invented song set built in the test (not the shared fixture): at minimum `test_parse_entries_skips_comments_and_blank_lines_and_tolerates_bom_and_crlf`, `test_parse_entries_names_the_bad_line` (a 2-column line raises `ValueError` containing `line 3`), `test_normalise_folds_accents_quotes_underscores_and_disc_markers` (`"Papper_Lanterns (Disc 2)"`->`"papper lanterns"`, `"Björk"`->`"bjork"`, `"We’re Only"`->`"we re only"`, `"The Glass Orchards"`->`"glass orchards"`), `test_exact_album_match_marks_every_song_on_it`, `test_close_album_title_matches` (ratio >= 0.88 case), `test_album_under_another_artist_is_rejected_with_a_note`, `test_album_only_entry_accepts_any_artist`, `test_compilations_artist_is_treated_as_blank`, `test_unknown_album_means_whole_artist`, `test_artist_only_entry_matches_all_that_artists_songs`, `test_unmatched_entry_is_reported_not_raised`, `test_import_replaces_only_the_named_source` (two sources; re-import of one with fewer entries removes its old rows, leaves the other), `test_import_is_idempotent`, `test_dry_run_writes_nothing`, `test_song_in_two_sources_counts_once`, `test_favourite_song_ids_empty_table`. In `tests/test_store.py` add `test_open_store_creates_favourites_table`.
- [ ] **Step 2: Run them; expect FAIL** (module and table missing).
- [ ] **Step 3: Implement** the table in `STORE_SCHEMA` and everything in the Interfaces block above in `jukebox/favourites.py`.
- [ ] **Step 4: Run the full suite; expect PASS** (existing 486 tests plus the new ones).
- [ ] **Step 5: Commit** `feat: favourites table, list parsing and matching (JUKEBOX-002)`.

---

### Task 2: scan and import commands

**Files:**
- Modify: `jukebox/favourites.py` (add `scan_folders`), `jukebox/__main__.py`
- Test: `tests/test_favourites.py`, `tests/test_cli.py` (create; there is no CLI test file yet, so follow how `tests/test_trial.py` calls `main`)

**Interfaces:**
- Consumes: `Entry`, `parse_entries`, `import_entries`, `format_report` from Task 1; `main(argv)` and `COMMANDS` in `jukebox/__main__.py`.
- Produces: `def scan_folders(root: Path, layout: str, source: str) -> list[Entry]` with `layout` one of `"albums"` or `"artist-album"`; raises `ValueError` for any other layout and `FileNotFoundError`/`NotADirectoryError` for a missing or non-directory root. It lists directory names only (never files), never follows symlinks, skips names starting with `.` or `$` and the name `Automatically Add to iTunes`, and returns entries in sorted order. `"albums"`: each child directory with no subdirectories is `Entry(source, "", name)`; a child directory that has subdirectories is treated as an artist, giving `Entry(source, name, subname)` per subdirectory and no entry for the parent. `"artist-album"`: for each child directory (artist), each subdirectory is `Entry(source, artist, album)`; an artist directory with no subdirectories is `Entry(source, artist, "")`.
- Produces CLI: `jukebox favourites scan DIR --layout {albums,artist-album} --source NAME` prints the entries as tab-separated lines to stdout and needs no database or `JUKEBOX_DB`; `jukebox favourites import FILE [--dry-run]` reads the file (UTF-8), parses, imports into the store at `JUKEBOX_DB`, prints `format_report`; exit 2 with a one-line message on an unreadable file, a `ValueError` from parsing, or (for scan) a bad root. A dry run prints the report and writes nothing.

- [ ] **Step 1: Write failing tests**: `test_scan_albums_layout`, `test_scan_albums_layout_treats_a_folder_with_subfolders_as_an_artist`, `test_scan_artist_album_layout`, `test_scan_skips_hidden_dollar_and_itunes_auto_folders`, `test_scan_ignores_files_and_does_not_follow_symlinks`, `test_scan_bad_root_and_bad_layout`; CLI: `test_scan_needs_no_database_setting` (unset `JUKEBOX_DB`, exit 0), `test_import_prints_a_report_and_writes_rows`, `test_import_dry_run_writes_nothing`, `test_import_bad_line_exits_2_naming_the_line`, `test_import_missing_file_exits_2`.
- [ ] **Step 2: Run them; expect FAIL.**
- [ ] **Step 3: Implement** `scan_folders`; add the `favourites` command with `scan` and `import` sub-subcommands to `jukebox/__main__.py`; `main` must dispatch `favourites scan` without calling `Config.from_env()` (every other command keeps today's behaviour).
- [ ] **Step 4: Run the full suite; expect PASS.**
- [ ] **Step 5: Commit** `feat: favourites scan and import commands (JUKEBOX-002)`.

---

### Task 3: Tag favourites first

**Files:**
- Modify: `jukebox/tagger.py`, `jukebox/__main__.py`
- Test: `tests/test_tagger.py`, `tests/test_cli.py`

**Interfaces:**
- Consumes: `favourite_song_ids(conn)` from Task 1; existing `tier_for`, `tag_song`, `BatchStats`.
- Produces: `run_batch(conn, client, *, limit=None, favourites_only=False) -> BatchStats`. With `favourites_only=True` the candidates are the favourite song ids, ordered by tier ascending (lyrics first, then notes, then bare) then song_id; songs that already have tags are skipped and counted in `skipped`; **all tiers** are tagged (the default mode stays tier 1 only); stop rules (ModelUnavailable, unusable streak) are identical. CLI: `jukebox tag --favourites`; when the favourites table is empty it prints `no favourites imported; run "favourites import" first` and exits 0 without contacting the model.

- [ ] **Step 1: Write failing tests** with a fake client like the existing ones in `tests/test_tagger.py`: `test_favourites_mode_tags_only_favourites_in_every_tier` (a lyric song, a notes-only song and a bare song are favourites; a non-favourite lyric song is not touched), `test_favourites_mode_orders_by_tier_then_id`, `test_favourites_mode_skips_already_tagged`, `test_favourites_mode_respects_limit`, `test_default_mode_unchanged_for_non_favourites` (existing behaviour with favourites present), `test_favourites_mode_stops_when_model_unavailable`; CLI `test_tag_favourites_with_empty_table_makes_no_model_call`.
- [ ] **Step 2: Run them; expect FAIL.**
- [ ] **Step 3: Implement** the `favourites_only` option and the `--favourites` flag.
- [ ] **Step 4: Run the full suite; expect PASS.**
- [ ] **Step 5: Commit** `feat: tag favourites first, in every tier (JUKEBOX-002)`.

---

### Task 4: Favourites in the picker (service, web, page)

**Files:**
- Modify: `jukebox/service.py`, `jukebox/web.py`, `jukebox/templates/jukebox.html`, `jukebox/static/jukebox.js`, `jukebox/static/jukebox.css`
- Test: `tests/test_service.py`, `tests/test_web.py`

**Interfaces:**
- Consumes: the `favourites` table.
- Produces in `jukebox/service.py`: `search_songs` results gain `"favourite": bool`, and the ordering becomes starred first, then favourites, then artist/title as before. New `def list_favourites(conn, *, q: str = "", limit: int = 50, offset: int = 0) -> dict` returning `{"songs": [...same song dicts as search_songs...], "total": int}`, ordered by artist, album, `track_position`, title (all NOCASE where text); `q` filters on title/artist/album literally (reuse `_like_pattern`); `limit` is clamped to 1..200 (bool or non-int raises `ValueError` as `search_songs` does); `offset` must be a non-negative int (else `ValueError`); `total` counts all favourites matching `q`, not just the page.
- Produces in `jukebox/web.py`: `GET /api/favourites?q=&limit=&offset=` returning that dict as JSON; non-numeric or negative `limit`/`offset` answer 400 with the same error style as `/api/songs`; `"favourites"` is added to `api_views` so the response is `no-store`.
- Produces on the page: a "My favourites" button next to the search form that loads the first page (50) into the existing results list, with a "Show more" button while `total` exceeds what is shown; favourite songs in any list show a visible heart with accessible text "favourite". The existing search, pick, audio and star flows are unchanged.

- [ ] **Step 1: Write failing tests**: service: `test_search_flags_favourites_and_orders_them_after_starred`, `test_list_favourites_orders_and_pages`, `test_list_favourites_total_counts_all_matches`, `test_list_favourites_q_is_literal` (a `q` of `%`), `test_list_favourites_empty_table`, `test_list_favourites_rejects_bad_limit_and_offset`; web: `test_favourites_endpoint_returns_songs_and_total`, `test_favourites_endpoint_rejects_bad_numbers_with_400`, `test_favourites_endpoint_is_no_store`, `test_page_has_favourites_button` (the template contains the button's id).
- [ ] **Step 2: Run them; expect FAIL.**
- [ ] **Step 3: Implement** service, endpoint, template, JS and CSS. The JS has no unit tests in this repo; keep it small and state in the report that the page needs a browser check.
- [ ] **Step 4: Run the full suite; expect PASS.**
- [ ] **Step 5: Commit** `feat: favourites view and hearts in the picker (JUKEBOX-002)`.

---

### Task 5: Seed the model trial from favourites, and document

**Files:**
- Modify: `jukebox/trial.py`, `jukebox/__main__.py`, `CLAUDE.md`
- Test: `tests/test_trial.py`, `tests/test_cli.py`

**Interfaces:**
- Consumes: `favourite_song_ids`, `tier_for`, `load_song`, existing `pick_random_songs`.
- Produces: `def pick_favourite_songs(conn, count: int, seed: int, exclude: list[int]) -> list[int]` in `jukebox/trial.py`: only favourites with usable lyrics (tier 1), at most one song per album (songs with no album each count as their own), skipping `exclude`, chosen with `random.Random(seed)`, at most `count`, returned sorted. CLI: `jukebox trial --favourites N`; it counts as songs to try (so `--ids`, `--random` and `--favourites` may each be omitted as long as one is given, and the "give --ids, --random, ..." error message names all three); picks are appended after `--ids` and before `--random` picks, and a song already chosen is not picked twice. `CLAUDE.md` gains the favourites commands (scan, import, `tag --favourites`, `trial --favourites`), the list file format, and the rule that the list file is private and stays with the data, never in the repo.

- [ ] **Step 1: Write failing tests**: `test_pick_favourite_songs_one_per_album_tier1_only_seeded`, `test_pick_favourite_songs_skips_excluded_and_handles_empty_table`, CLI `test_trial_favourites_flag_counts_as_songs_to_try`, `test_trial_requires_some_song_source` (error text mentions `--favourites`).
- [ ] **Step 2: Run them; expect FAIL.**
- [ ] **Step 3: Implement** `pick_favourite_songs`, the flag and the `CLAUDE.md` section.
- [ ] **Step 4: Run the full suite; expect PASS.**
- [ ] **Step 5: Commit** `feat: seed the model trial from favourites; document (JUKEBOX-002)`.
