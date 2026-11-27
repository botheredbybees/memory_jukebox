# Memory Jukebox Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Pick a song and see photos matched on lyrics imagery and themes, with a visible reason for each match, as a page in the existing photo web app.

**Architecture:** A plain importable Python package `jukebox/` in this repo: store, model clients, tagger, embedder, photo source, matcher, service and a Flask blueprint factory. The existing `music_ingest.py` builds the song index and is left working and untouched except where a task says otherwise. The photo web app registers the blueprint; it is the only change in that repo. Tagging runs on a remote Ollama model server, embeddings on the media server; photos are read live and read-only.

**Tech Stack:** Python 3.12, SQLite (stdlib), `requests`, Flask, a Postgres driver matching the photo app's (check, see Task 2), pytest.

**Spec:** `docs/superpowers/specs/2026-11-27-memory-jukebox-design.md`

## Global Constraints

- Repo is public: no hostnames, addresses, credentials, personal names or photo contents in code, tests, fixtures or docs. Settings come from environment variables (`JUKEBOX_*`, see Task 1). Test data is invented.
- Read-only on the media drive; read-only on the photo database (no tables, no writes). The only writes are to the jukebox SQLite file (`music_index.db`).
- Everything local: no hosted APIs. The `themes-musicbrainz` phase of `music_ingest.py` is not used by this plan.
- Every model call that fails (connection, timeout, 5xx, unusable reply) raises `ModelUnavailable`; batches stop cleanly on it and resume without redoing finished songs.
- Tag rows record `tier` (1, 2 or 3), `model` and `created_at`. Tier 3 and rule-based tags are shown as low confidence.
- Ollama ignores `format=json`: parse replies defensively; send `think: false`.
- Matches always carry a reason, and the matcher never returns an empty list when the photo source has any photo.

## Review Focus

Failure modes the spec implies that no task would otherwise cover; each has a named test in its owning task.

1. Audio route path traversal (`..`, absolute paths, symlinks out of the music root): Task 8, `test_audio_rejects_path_outside_music_root`.
2. Model server down mid-batch, then back: no duplicate tags, no lost progress: Task 3, `test_batch_resumes_after_outage_without_duplicates`.
3. Compilation albums carrying the compilation's year (a song on "70's Hits" tagged 1992): Task 6, `test_era_bonus_ignored_when_year_is_a_compilation_year`.
4. Photo source returns nothing or one weak hit: Task 6, `test_empty_photo_source_returns_empty_list_without_error` and Task 8, `test_pick_with_no_photos_reports_no_matches`.
5. Lyrics files that are blank or only timestamps (instrumentals): Task 3, `test_blank_lyrics_fall_to_tier_2`.

---

## Execution Notes (added at pre-flight, 2026-11-27)

- **Branch and commits:** The owner authorised local commits on the worktree branch `jukebox-matching` only. Implementers commit each task there. Nothing is pushed or merged to `main` without a new instruction from the owner.
- **Controller steps:** steps that touch the live systems (Task 2 Step 4 and 5, Task 2b Step 5, Task 3 Step 5, Task 5 Step 4, Task 9) are performed by the controller, with the owner told first of anything heavy or outside this worktree, never by an implementer subagent. Read-only checks of the photo database are allowed; the library scan and any write outside the worktree need the owner's go-ahead.
- **Task 9 is a stop point:** it edits another repo that runs live. Ask the owner before touching it.
- **Running on the media server:** the code gets there by copying the worktree to a folder in the server's home directory (not the media drive). Do that only when a controller step needs it.

### Task 1: Package skeleton, config and store

**Files:**
- Create: `jukebox/__init__.py`, `jukebox/config.py`, `jukebox/store.py`, `tests/conftest.py`, `tests/test_store.py`, `pytest.ini`, `requirements.txt` (`requests`, `flask`, `pytest`), `pyproject.toml` (setuptools; `packages = ["jukebox"]`, `py-modules = ["music_ingest"]`, package data for `jukebox/templates/*` and `jukebox/static/*`, so an editable install exposes both the package and `music_ingest` to the photo app)
- Modify: `CLAUDE.md` (add a "Running tests" line: `pytest`; note that `test/` fixtures mentioned there do not exist in the repo)

**Interfaces:**
- Produces:
  - `Config` dataclass, `Config.from_env() -> Config`: fields `db_path: Path`, `music_root: Path | None`, `gen_host: str | None`, `gen_model: str | None`, `embed_host: str | None`, `embed_model: str = "nomic-embed-text"`, `pg_dsn: str | None`. Env names: `JUKEBOX_DB` (the only one `from_env` requires; missing raises `ConfigError` naming it), `JUKEBOX_MUSIC_ROOT`, `JUKEBOX_GEN_HOST`, `JUKEBOX_GEN_MODEL`, `JUKEBOX_EMBED_HOST`, `JUKEBOX_EMBED_MODEL`, `JUKEBOX_PG_DSN`. `Config.need(field: str)` returns the value or raises `ConfigError` naming that field's env variable, so each command checks only what it uses.
  - `open_store(path: Path) -> sqlite3.Connection`: calls `music_ingest.open_db(path)` then applies the store schema idempotently.
  - Tables: `song_tags(song_id, kind CHECK IN ('imagery','theme'), tag, tier, model, created_at, PRIMARY KEY (song_id, kind, tag))`, `song_vectors(song_id PRIMARY KEY, model, dim, vector BLOB, tier, created_at)`, `listen_log(id INTEGER PRIMARY KEY, at, song_id, event, photo_id)`, `album_reviews(album_folder PRIMARY KEY, review)`.
  - `SongTags(imagery: list[str], themes: list[str], tier: int | None)` dataclass; `tags_for(conn, song_id) -> SongTags`; `vector_to_blob(v: list[float]) -> bytes`; `blob_to_vector(b: bytes) -> list[float]` (float32 via `array('f')`).
  - Fixture `store` in `tests/conftest.py`: an `open_store` on `tmp_path` seeded with five invented songs (ids 1 to 5): one with lyrics, one with only an artist biography, one with only a title, one blank-lyrics instrumental, one on a compilation with a 1992 `release_year`.

- [ ] **Step 1: Write failing tests** in `tests/test_store.py`: `test_open_store_is_idempotent` (open twice, table list unchanged), `test_vector_blob_roundtrip` (`blob_to_vector(vector_to_blob([0.5, -1.0])) == [0.5, -1.0]`), `test_tags_for_returns_empty_for_untagged_song` (`tags_for(store, 1) == SongTags([], [], None)`), `test_config_names_missing_variable` (`ConfigError` message contains `JUKEBOX_DB`), `test_need_names_the_missing_env_variable` (`Config.need("gen_host")` with it unset raises `ConfigError` containing `JUKEBOX_GEN_HOST`), `test_music_ingest_importable_alongside_package` (`import jukebox.store` then `import music_ingest` both succeed from the repo root).
- [ ] **Step 2: Run** `pytest tests/test_store.py -v`; expect FAIL (module missing).
- [ ] **Step 3: Implement** `config.py` and `store.py` per the interfaces; `pytest.ini` sets `pythonpath = .`.
- [ ] **Step 4: Run** `pytest -v`; expect all PASS.
- [ ] **Step 5: Commit** on branch `jukebox-matching`: `feat: package skeleton, config and store (JUKEBOX-001)`.

### Task 2: Verify the photo database (read-only spike)

Gates Tasks 6 and 9. Its output is a short written finding, not code in the repo.

**Files:**
- Create: `jukebox/photos.py` (the `inspect` function only for now), `jukebox/__main__.py` (subcommand `inspect-photos`), `tests/test_photos_inspect.py`
- Modify: `requirements.txt` (add `psycopg2-binary`)

**Interfaces:**
- Produces: `inspect_photo_db(dsn: str) -> dict` with keys `vector_columns: list[{"schema": str, "table": str, "column": str, "dim": int | None, "approx_rows": int}]` (every pgvector column found in the catalog, dimension from the column's declared type) and `index_opclasses: list[{"table": str, "index": str, "opclass": str}]` (operator class of each vector index, e.g. `vector_cosine_ops`, which reveals the distance metric). The table layout is not known in advance, so it must be discovered, not assumed. Read-only transaction (`SET default_transaction_read_only = on`). Uses `psycopg2` (what the photo app uses; already installed on the media server). `python -m jukebox inspect-photos` prints it as text.

- [ ] **Step 1: Write failing test** `test_inspect_uses_read_only_transaction` with a fake connection that records executed statements; assert the first statement sets read-only and no statement starts with `INSERT`, `UPDATE`, `DELETE`, `CREATE`, `DROP` or `ALTER`.
- [ ] **Step 2: Run** it; expect FAIL.
- [ ] **Step 3: Implement** `inspect_photo_db` against the photo database's catalog (information_schema and the pgvector column's declared dimension). Use `psycopg2` (add `psycopg2-binary` to `requirements.txt`; the media server already has `psycopg2`).
- [ ] **Step 4: Run** the test; expect PASS. (Controller step, not the implementer's: then run `python -m jukebox inspect-photos` against the live database with `JUKEBOX_PG_DSN` set, and work out which vector column holds photo embeddings.)
- [ ] **Step 5: Record the finding** outside this repository, in the owner's own notes (model name used for photo embeddings, dimension, distance operator, table and column names, photo count). Do not put table or host names in this repo. **If the photo embedding model is not `nomic-embed-text` or the dimension differs from the embedder's, stop and report to the owner; do not re-embed photos.**

### Task 2b: Index the real library and load album reviews

`music_ingest.py` never parsed `album.nfo` review text, and no `music_index.db` exists yet. This task builds the real index using the existing phases and adds the missing review text without editing the monolith.

**Files:**
- Create: `jukebox/albums.py`, `tests/test_albums.py`
- Modify: `jukebox/__main__.py` (subcommand `albums`)

**Interfaces:**
- Consumes: `open_store` (Task 1); `songs.album_nfo_path` and `songs.album_folder` written by the existing `jellyfin` phase.
- Produces: `parse_review(nfo_path: Path) -> str | None` (the `<review>` element text, else `<outline>`, stripped; None when both absent or the XML is broken); `load_album_reviews(conn, *, limit: int | None = None) -> int` (inserts or ignores one `album_reviews` row per distinct `album_folder`; returns rows added; re-running adds none). CLI `python -m jukebox albums`.

- [ ] **Step 1: Write failing tests** with invented `album.nfo` files in `tmp_path`: `test_parse_review_prefers_review_over_outline`, `test_parse_review_returns_none_for_broken_xml`, `test_load_album_reviews_is_idempotent`.
- [ ] **Step 2: Run** `pytest tests/test_albums.py -v`; expect FAIL.
- [ ] **Step 3: Implement** per the interfaces.
- [ ] **Step 4: Run**; expect PASS.
- [ ] **Step 5: Build the real index** (controller step, run by the person executing the plan after the task's code is committed, not by the implementer; see Execution Notes) on the media server with the existing phases, read-only on the media drive and writing only to the new `music_index.db` kept off the nearly full media drive: `python music_ingest.py jellyfin --nfo-root <music root>`, then `lyrics --music-root <music root>`, then `python -m jukebox albums`, then `python music_ingest.py report`. Run in the background, as the full scan is slow on the 176,000-file tree. If a MediaMonkey database is found (the search is running), also run `python music_ingest.py mediamonkey --mm-db <path>` so `significance_score` ranks the Tier 1 batch.
- [ ] **Step 6: Commit** on branch `jukebox-matching`: `feat: album review loader (JUKEBOX-001)`.

### Task 3: Model clients, tagger, batch and on-demand tagging

**Files:**
- Create: `jukebox/llm.py`, `jukebox/tagger.py`, `tests/test_llm.py`, `tests/test_tagger.py`
- Modify: `jukebox/__main__.py` (subcommand `tag`)

**Interfaces:**
- Consumes: `store` fixture, `SongTags`, `tags_for` (Task 1); `GENRE_THEMES` from `music_ingest`.
- Produces in `llm.py`:
  - `class ModelUnavailable(Exception)`.
  - `parse_json_reply(text: str) -> dict`: strips code fences, takes the first balanced `{...}`; raises `ValueError` if none.
  - `GenerateClient(host: str, model: str, *, post=requests.post, timeout: float = 120)` with `generate_json(prompt: str) -> dict`: POST `/api/generate` with `stream=false`, `think=false`; any connection error, timeout, HTTP 5xx or `ValueError` becomes `ModelUnavailable`.
  - `EmbedClient(host: str, model: str, *, post=requests.post, timeout: float = 60)` with `embed(text: str) -> list[float]`: POST `/api/embed` with body `{"model": model, "input": [text]}` and return `embeddings[0]`; send the text unchanged with no task prefix, because that is exactly how the photo vectors were made (the photo pipeline embeds with `nomic-embed-text` via `/api/embed`, no prefix). Same error rule.
- Produces in `tagger.py`:
  - `load_song(conn, song_id: int) -> dict`: the `songs` row plus `biography` (from `artists`) and `album_review` (from `album_reviews` on `album_folder`); every later function takes this dict.
  - `tier_for(song: dict) -> int`: 1 if lyrics have at least one non-timestamp line; else 2 if `biography` or `album_review` present; else 3.
  - `build_prompt(song: dict, tier: int) -> str`: asks for JSON `{"imagery": [...], "themes": [...]}` (concrete picture words; feelings), at most 8 each; includes lyrics (first 1200 characters) for tier 1, bio/review text for tier 2, only title/artist/album/year/genre for tier 3.
  - `parse_tags(reply: dict) -> tuple[list[str], list[str]]`: lowercase, strip, drop empty or 40+ character tags, dedupe, cap 8 each.
  - `tag_song(conn, song_id: int, client: GenerateClient) -> int`: writes `song_tags` rows with tier, model, timestamp; returns the tier; one transaction per song.
  - `fallback_tags(song: dict) -> tuple[list[str], list[str]]`: from `GENRE_THEMES` and the release decade; never empty.
  - `ensure_tags(conn, song_id: int, client: GenerateClient) -> SongTags`: returns stored tags if any; else `tag_song`; on `ModelUnavailable` returns fallback tags with `tier=3` and stores nothing.
  - `run_batch(conn, client, *, limit: int | None = None) -> BatchStats` (`processed`, `skipped`, `stopped_unavailable`); order: `significance_score DESC`, then release years 1971 to 1991 first, then the rest; tier 1 songs only; skips songs that already have tags; stops at the first `ModelUnavailable`. CLI exit code 3 when stopped for that reason.

- [ ] **Step 1: Write failing tests.** `test_llm.py`: `test_parse_json_reply_handles_fenced_and_chatty_replies`, `test_generate_json_raises_model_unavailable_on_connection_error`, `test_generate_json_raises_model_unavailable_on_http_503`, `test_generate_json_sends_think_false`. `test_tagger.py`: `test_tier_for_song_with_lyrics_is_1`, `test_blank_lyrics_fall_to_tier_2` (fixture song 4 has only timestamp lines for lyrics; the test first gives its artist a biography, so the expected tier is 2), `test_tier_for_title_only_is_3`, `test_tag_song_stores_tier_and_model`, `test_ensure_tags_returns_fallback_and_stores_nothing_when_model_down`, `test_batch_resumes_after_outage_without_duplicates` (fake client raises on the third song, then succeeds; second run completes; `SELECT COUNT(*) ... GROUP BY song_id, kind, tag` has no count above 1).
- [ ] **Step 2: Run** `pytest tests/test_llm.py tests/test_tagger.py -v`; expect FAIL.
- [ ] **Step 3: Implement** per the interfaces; reuse the reply-parsing and unavailable-error pattern of the existing memoir model client where the builder can read it, otherwise as specified here.
- [ ] **Step 4: Run** the tests; expect PASS.
- [ ] **Step 5: Smoke test against the real model server** (controller step, not the implementer's) on three fixture-like songs: `python -m jukebox tag --limit 3`; confirm rows exist and re-running adds none.
- [ ] **Step 6: Commit** on branch `jukebox-matching`: `feat: model clients and tagger (JUKEBOX-001)`.

### Task 4: Embedder

**Files:**
- Create: `jukebox/embed.py`, `tests/test_embed.py`
- Modify: `jukebox/__main__.py` (subcommand `embed`)

**Interfaces:**
- Consumes: `EmbedClient`, `ModelUnavailable` (Task 3); `tags_for`, `vector_to_blob` (Task 1).
- Produces: `song_text(song: dict, tags: SongTags) -> str` (imagery, then themes, then genre; never lyrics, to keep it small); `embed_song(conn, song_id: int, client: EmbedClient) -> None` (stores a `song_vectors` row with the tag tier); `embed_pending(conn, client, *, limit: int | None = None) -> int` (songs with tags and no vector; stops on `ModelUnavailable`; returns count).

- [ ] **Step 1: Write failing tests**: `test_song_text_excludes_lyrics`, `test_embed_song_stores_vector_with_dim_and_tier`, `test_embed_pending_skips_embedded_and_untagged`, `test_embed_pending_stops_on_model_unavailable_and_keeps_progress`.
- [ ] **Step 2: Run** `pytest tests/test_embed.py -v`; expect FAIL.
- [ ] **Step 3: Implement** per the interfaces.
- [ ] **Step 4: Run**; expect PASS.
- [ ] **Step 5: Commit** on branch `jukebox-matching`: `feat: song embeddings (JUKEBOX-001)`.

### Task 5: Photo source

**Files:**
- Modify: `jukebox/photos.py`, `tests/test_photos.py` (create)

**Interfaces:**
- Consumes: findings from Task 2 (table, column and operator names; kept in code constants, not in docs).
- Produces: `PhotoHit(photo_id: str, rel_path: str, taken_at: str | None, description: str, tags: list[str], similarity: float)` dataclass; `PhotoSource` protocol with `nearest(vector: list[float], k: int) -> list[PhotoHit]`; `PgPhotoSource(dsn: str)` implementing it with a read-only session, personal-photo filter as the photo app defines it, and `similarity = 1 - distance` for a cosine operator (or the builder's documented equivalent); `FakePhotoSource(hits: list[PhotoHit])` returning hits sorted by a stored score for tests.

- [ ] **Step 1: Write failing tests**: `test_fake_source_returns_at_most_k`, `test_pg_source_issues_only_select_statements` (fake connection records SQL), `test_pg_source_sets_read_only_session`.
- [ ] **Step 2: Run** `pytest tests/test_photos.py -v`; expect FAIL.
- [ ] **Step 3: Implement** both sources.
- [ ] **Step 4: Run**; expect PASS. Then, with `JUKEBOX_PG_DSN` set, call `PgPhotoSource(...).nearest(<a song vector>, 5)` once by hand and confirm five plausible hits.
- [ ] **Step 5: Commit** on branch `jukebox-matching`: `feat: photo source (JUKEBOX-001)`.

### Task 6: Matcher

**Files:**
- Create: `jukebox/match.py`, `tests/test_match.py`

**Interfaces:**
- Consumes: `PhotoSource`, `PhotoHit` (Task 5); `SongTags` (Task 1).
- Produces: `Weights(similarity: float = 1.0, era: float = 0.15, drift: float = 0.05)` dataclass, loadable from a dict; `Match(photo: PhotoHit, score: float, reason: list[str], confidence: str)` where confidence is `"high"` or `"low"`; `match_song(song_vector: list[float], tags: SongTags, song_year: int | None, source: PhotoSource, *, album: str | None = None, weights: Weights = Weights(), k: int = 12, rng: random.Random | None = None, low_similarity: float = 0.5) -> list[Match]`. `photo_year` is the first four digits of `PhotoHit.taken_at`; if `taken_at` is None or unparseable the era bonus for that photo is 0.
- Behaviour: request `k * 4` candidates; `score = weights.similarity * similarity + weights.era * max(0, 1 - abs(photo_year - song_year) / 30) + weights.drift * rng.random()`; era bonus is 0 when `song_year` is None or when the song is flagged as a compilation year (`song_year` later than 1990 and `album` matches `\b(hits|best of|gold|collection|\d0'?s)\b` case-insensitively; a documented heuristic, the builder may refine; `album=None` never counts as a compilation); `reason` is the tags that appear in the photo's tags or description, or `["similar mood"]` if none; confidence is `"low"` if the top similarity is below `low_similarity` or `tags.tier` is 3.

- [ ] **Step 1: Write failing tests**: `test_matches_carry_reason_words`, `test_empty_photo_source_returns_empty_list_without_error`, `test_weak_hits_are_still_returned_with_low_confidence`, `test_era_bonus_prefers_nearer_year_when_similarity_equal`, `test_era_bonus_ignored_when_year_is_a_compilation_year`, `test_drift_changes_order_only_among_near_ties` (seeded `random.Random(1)`), `test_tier_3_tags_force_low_confidence`.
- [ ] **Step 2: Run** `pytest tests/test_match.py -v`; expect FAIL.
- [ ] **Step 3: Implement** `match_song` per the behaviour above.
- [ ] **Step 4: Run**; expect PASS.
- [ ] **Step 5: Commit** on branch `jukebox-matching`: `feat: matcher (JUKEBOX-001)`.

### Task 7: Service layer and listening log

**Files:**
- Create: `jukebox/service.py`, `tests/test_service.py`

**Interfaces:**
- Consumes: `ensure_tags` (Task 3), `embed_song` (Task 4), `match_song`, `Weights`, `Match` (Task 6), `tags_for`, `blob_to_vector` (Task 1).
- Produces: `EVENTS = ("play", "star", "skip", "thumb_up", "thumb_down")`; `record_event(conn, song_id: int, event: str, photo_id: str | None = None) -> None` (unknown event raises `ValueError`); `search_songs(conn, q: str, limit: int = 20) -> list[dict]` (case-insensitive substring on title, artist, album; recently starred first on ties; each dict has `song_id, title, artist, album, release_year, has_lyrics`); `PickResult(song: dict, tier: int, matches: list[Match], note: str | None)`; `pick_song(conn, song_id: int, *, gen: GenerateClient, emb: EmbedClient, source: PhotoSource, weights: Weights = Weights()) -> PickResult`. `pick_song` passes `song["release_year"]` and `song["album"]` to `match_song`; it tags and embeds on demand if needed; if the embedder is unavailable it returns `matches=[]` with a `note` saying so, never raising.

- [ ] **Step 1: Write failing tests**: `test_record_event_rejects_unknown_event`, `test_search_songs_matches_artist_case_insensitively`, `test_search_orders_starred_first`, `test_pick_song_tags_and_embeds_on_first_pick_and_caches`, `test_pick_with_no_photos_reports_no_matches` (empty `FakePhotoSource`, `matches == []`, `note` non-empty), `test_pick_when_model_down_uses_fallback_and_low_confidence`.
- [ ] **Step 2: Run** `pytest tests/test_service.py -v`; expect FAIL.
- [ ] **Step 3: Implement** per the interfaces.
- [ ] **Step 4: Run**; expect PASS.
- [ ] **Step 5: Commit** on branch `jukebox-matching`: `feat: service layer and listening log (JUKEBOX-001)`.

### Task 8: Flask blueprint and page

**Files:**
- Create: `jukebox/web.py`, `jukebox/static/jukebox.js`, `jukebox/static/jukebox.css`, `jukebox/templates/jukebox.html`, `tests/test_web.py`

**Interfaces:**
- Consumes: `search_songs`, `pick_song`, `record_event` (Task 7); `Config` (Task 1).
- Produces: `make_blueprint(*, db_path: Path, music_root: Path, gen: GenerateClient, emb: EmbedClient, source: PhotoSource, photo_url: Callable[[str], str], weights: Weights = Weights()) -> flask.Blueprint` named `jukebox`. Routes (relative to the mount point): `GET /` page; `GET /api/songs?q=` list; `POST /api/pick` body `{"song_id": int}` returns `{song, tier, note, matches: [{photo_url, taken_at, description, score, reason, confidence}]}`; `GET /api/audio/<int:song_id>` streams the file with HTTP Range support; `POST /api/log` body `{"song_id", "event", "photo_id"?}`. The registering app supplies `photo_url(rel_path) -> str`.
- The page is song-first: search box, results list, an audio player, a drifting photo reel with a caption under each photo (reason words, plus "low confidence" when set) and thumbs up and down buttons that post `thumb_up` or `thumb_down`.

- [ ] **Step 1: Write failing tests** with Flask's test client: `test_songs_endpoint_returns_matches`, `test_pick_returns_photo_urls_reasons_and_confidence`, `test_audio_supports_range_requests`, `test_audio_rejects_path_outside_music_root` (a song row whose `audio_path` is `../outside.mp3`, an absolute path outside the root, and a symlink out of the root; each returns 404 and never opens the file), `test_audio_unknown_song_is_404`, `test_log_rejects_unknown_event_with_400`.
- [ ] **Step 2: Run** `pytest tests/test_web.py -v`; expect FAIL.
- [ ] **Step 3: Implement** the blueprint; resolve each audio path with `Path.resolve()` and require `music_root in resolved.parents`; open files read-only. Keep the front end plain HTML and JS, no build step.
- [ ] **Step 4: Run** `pytest -v`; expect all PASS.
- [ ] **Step 5: Commit** on branch `jukebox-matching`: `feat: web blueprint and page (JUKEBOX-001)`.

### Task 9: Register in the photo app and verify live

Done **in the photo repo**, under that repo's own rules (full process for anything touching the web app or live database; its `pkb-web-verify` check after editing the web app). Plan only the seam here.

**Files:**
- Modify (photo repo): the web app's blueprint registration, to add `app.register_blueprint(make_blueprint(...), url_prefix="/jukebox")` built from `Config.from_env()`, passing the photo app's existing photo-URL helper as `photo_url`.

**Interfaces:**
- Consumes: `make_blueprint`, `Config`, `PgPhotoSource`, `GenerateClient`, `EmbedClient`. The jukebox package is made importable by the photo app (editable install or path setting; the builder chooses and records which).

- [ ] **Step 1: Add the registration** behind a try/except that logs and skips the jukebox if its settings are missing, so the photo app never fails to start because of it.
- [ ] **Step 2: Run a Tier 1 slice**: `python -m jukebox tag --limit 200` then `python -m jukebox embed --limit 200` on the media server.
- [ ] **Step 3: Verify in a browser** from the laptop: pick one song with lyrics, one without, one from the 1950s to 1970s; photos appear with reasons; kill the model server mid-pick and confirm a low-confidence answer, not an error page.
- [ ] **Step 4: Verify the media drive is untouched**: listing before and after (`find ... -newer` or a checksum of a directory listing) shows no change.
- [ ] **Step 5: Record results** outside this repository (the owner's own notes). Commit in each repo only when the owner asks.

### Task 10: Model trial tool

Not blocking Tasks 1 to 9.

**Files:**
- Create: `jukebox/trial.py`, `tests/test_trial.py`
- Modify: `jukebox/__main__.py` (subcommand `trial`)

**Interfaces:**
- Consumes: `build_prompt`, `parse_tags`, `GenerateClient` (Task 3).
- Produces: `run_trial(songs: list[dict], models: list[tuple[str, str]], *, seed: int = 0) -> TrialResult` and `write_blind_report(result, path: Path) -> None`: a Markdown file showing each song with each model's tags under shuffled labels A, B, C; the key to the labels goes to a separate JSON file. CLI: `python -m jukebox trial --models host=model,host=model --ids 1,2,3`.

- [ ] **Step 1: Write failing tests**: `test_blind_report_hides_model_names`, `test_key_file_maps_labels_to_models`, `test_trial_continues_when_one_model_is_unavailable` (that model's cell reads "unavailable", others fill).
- [ ] **Step 2: Run** `pytest tests/test_trial.py -v`; expect FAIL.
- [ ] **Step 3: Implement** per the interfaces.
- [ ] **Step 4: Run**; expect PASS.
- [ ] **Step 5: Run the trial** on 20 songs (10 picked by the owner, 10 random from Tier 1), let the owner judge blind, record the chosen model outside this repository (the owner's own notes), and set `JUKEBOX_GEN_MODEL` accordingly.
- [ ] **Step 6: Commit** on branch `jukebox-matching`: `feat: blind model trial (JUKEBOX-001)`.
