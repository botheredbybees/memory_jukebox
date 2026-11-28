# Reel feedback Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Never-show, working thumbs, liked-first ranking, a More photos button and an Open in Immich link for the photo reel.

**Architecture:** Backend first: new log events, a service function that works out which photos to skip and prefer, a `skip`/`prefer` pair in the pure matcher, and two optional fields on `POST /api/pick`. Then the page: three buttons and the JS state for removing, undoing and appending photos.

**Tech Stack:** Python 3.12, SQLite, Flask blueprint, plain JS (no build step), pytest with `-W error`.

**Spec:** `docs/superpowers/specs/2026-11-28-reel-feedback-design.md`

## Global Constraints

- The photo database stays read-only: nothing here writes to it. All feedback is stored in the jukebox's own `listen_log`; no schema change.
- `music_ingest.py` is not modified. Tests use invented data only (no real artist, album, person or photo names).
- All SQL uses bound parameters. All text from the server goes into the page with `textContent`, never `innerHTML`.
- Defaults: a pick returns `k = 24` photos; `k` is 1 to 48; `exclude` holds at most 1000 strings of at most 200 characters; the candidate pool is `k * 4 + len(excluded)`, capped at 2000.
- Tests run with `python -W error -m pytest -q -p no:cacheprovider -p no:asyncio` (use the venv with Flask).
- The 300-line cap test for `jukebox.js` becomes 450 lines (spec, recorded ruling).

## Review Focus

- A photo hidden under one song never appears for any other song, and still never appears after `unhide` is followed by a newer `hide` (latest event wins), in both directions.
- Thumb votes are per song: down on song A does not exclude the photo for song B; an up after a down (and a down after an up) for the same song and photo follows the latest.
- `exclude` with junk (not a list, non-strings, too long, too many) is a 400, never a 500; a missing or null `exclude` behaves as today; `k` as a bool, string, 0, 49 or negative is a 400.
- When every candidate is excluded the pick returns no matches with the "No more photos" note, not an error; an empty `listen_log` and a song with no votes behave exactly as before.
- Page: double clicks on Never show or thumbs down must not skip two photos; a slow More photos reply for a song that is no longer current is ignored; Undo after the reel has moved on restores the right photo; removing the last photo hides the reel cleanly.

---

### Task 1: Backend (events, exclusion and preference, pick parameters)

**Files:**
- Modify: `jukebox/service.py`, `jukebox/match.py`, `jukebox/web.py`
- Test: `tests/test_service.py`, `tests/test_match.py`, `tests/test_web.py`

**Interfaces:**
- Produces, in `jukebox/service.py`: `EVENTS` gains `"hide"` and `"unhide"`; `NO_MORE_NOTE = "No more photos for this song."`; `def feedback_for_song(conn, song_id: int) -> tuple[set[str], set[str]]` returning `(skip, prefer)` as described in the spec's rules 2 and 3 (photo ids as strings); `pick_song(conn, song_id, *, gen, emb, source, weights=Weights(), k=24, rng=None, exclude=())` where `exclude` is an iterable of photo-id strings added to the skip set; when matches come back empty and `exclude` was non-empty the note is `NO_MORE_NOTE`, otherwise unchanged.
- Produces, in `jukebox/match.py`: `Weights.liked: float = 1.0` (validated like the others, in `from_dict` too); `match_song(..., skip: frozenset[str] = frozenset(), prefer: frozenset[str] = frozenset())`: asks the source for `min(k * POOL_FACTOR + len(skip), 2000)` candidates, drops any whose `photo_id` is in `skip`, adds `weights.liked` to the score of any whose `photo_id` is in `prefer`, and otherwise behaves exactly as before (confidence is computed on the remaining candidates; an empty remainder returns `[]`).
- Produces, in `jukebox/web.py`: `POST /api/pick` reads optional `exclude` and `k` per the spec's rule 5 and passes them to `pick_song`; `GET`-side nothing changes; `/api/log` already accepts any event in `EVENTS`, so `hide` and `unhide` need no new route.

- [ ] **Step 1: Write failing tests**: service: `test_hide_is_global_and_latest_event_wins` (hide under song A excludes for song B; unhide re-includes; a later hide excludes again), `test_thumb_down_is_per_song_and_latest_vote_wins`, `test_thumb_up_marks_liked_and_a_later_down_removes_it`, `test_feedback_with_no_events_is_empty`, `test_pick_song_skips_excluded_and_passes_exclude_through`, `test_pick_song_says_no_more_photos_when_exclude_leaves_nothing`, `test_record_event_accepts_hide_and_unhide`; match: `test_skip_drops_candidates_and_pool_grows_by_len_skip` (a fake source that records the requested k), `test_prefer_ranks_liked_first_even_with_lower_similarity`, `test_liked_weight_is_validated_and_defaults_to_one`, `test_all_candidates_skipped_returns_empty`, `test_pool_is_capped_at_2000`; web: `test_pick_accepts_exclude_and_k`, `test_pick_rejects_bad_exclude_and_bad_k_with_400` (not a list, list with a non-string, a 201-character id, 1001 ids, k = true / "5" / 0 / 49 / -1), `test_pick_default_k_is_24`, `test_log_accepts_hide_and_unhide`.
- [ ] **Step 2: Run them; expect FAIL.**
- [ ] **Step 3: Implement** per the Interfaces block. One query over `listen_log` (ordered by `id`) per pick builds both sets; do not query per photo.
- [ ] **Step 4: Run the full suite; expect PASS.**
- [ ] **Step 5: Commit** `feat: hide, thumbs and more photos in the backend (JUKEBOX-004)`.

---

### Task 2: The page (buttons, removal, undo, more photos)

**Files:**
- Modify: `jukebox/templates/jukebox.html`, `jukebox/static/jukebox.js`, `jukebox/static/jukebox.css`, `CLAUDE.md`
- Test: `tests/test_web.py`

**Interfaces:**
- Consumes: `POST api/pick` with `{song_id, exclude?, k?}` and `POST api/log` with events `hide`, `unhide`, `thumb_up`, `thumb_down`, all from Task 1.
- Produces: in the template, buttons `#hide` ("Never show this photo"), `#more-photos` ("More photos") and `#undo-hide` ("Undo hide", hidden until a hide has happened) inside the reel controls, plus a status line `#reel-note` (aria-live polite). In the JS: state for the photos seen for the current song (so More photos can send them as `exclude`), removal of a match from the reel with correct index handling, and undo of the last hide. Behaviour exactly as the spec's rule 6.

- [ ] **Step 1: Write failing tests** in `tests/test_web.py` (Python side only; there are no JS unit tests): `test_log_rejects_hide_unhide_and_thumbs_without_a_photo_id` (400 for each of the four events when `photo_id` is missing or null; `play`, `star` and `skip` still need none), `test_template_has_the_reel_feedback_buttons` (ids `hide`, `more-photos`, `undo-hide`, `reel-note` present and `undo-hide` is `hidden`), `test_script_uses_the_new_events_and_exclude` (the script file contains `"hide"`, `"unhide"`, `"thumb_down"`, `exclude` and still no `innerHTML`), update `test_front_end_files_stay_small` to 450.
- [ ] **Step 2: Run them; expect FAIL.**
- [ ] **Step 3: Implement** the `/api/log` check (spec rule 8), then the template, CSS and JS. Keep the existing behaviours (search, favourites, pick retry, skip logging, star, previous/next) unchanged. Thumbs down and Never show: log first, then remove the current match and show the next one at the same position; guard double clicks with a flag that is cleared when the removal finishes. More photos: disable itself while loading; on success append and keep showing the current photo; on an empty reply show the note and stay disabled until the next song. Document the new buttons and events in `CLAUDE.md` (one short paragraph in the jukebox section).
- [ ] **Step 4: Run the full suite; run `node --check jukebox/static/jukebox.js`; expect PASS.** State in the report that the page needs a real-browser check.
- [ ] **Step 5: Commit** `feat: never show, working thumbs and more photos on the page (JUKEBOX-004)`.

---

### Task 3: Open in Immich link (jukebox side)

**Files:**
- Modify: `jukebox/web.py`, `jukebox/templates/jukebox.html`, `jukebox/static/jukebox.js`, `jukebox/static/jukebox.css`, `CLAUDE.md`
- Test: `tests/test_web.py`

**Interfaces:**
- Consumes: `make_blueprint(...)` and the pick route from Task 1; the reel controls from Task 2.
- Produces: `make_blueprint(..., edit_url: Callable[[str], str | None] | None = None)`; every match in the `/api/pick` JSON gains `"edit_url"`: the host function's result for the photo's `rel_path`, or `null` when no function was given, the photo has no `rel_path`, the function returns a non-string or empty value, or it raises (that photo is kept; unlike `photo_url`, a failing `edit_url` never drops the photo and never leaks the exception). In the page, an anchor `#edit-link` (text "Open in Immich", `target="_blank"`, `rel="noopener noreferrer"`, hidden when the current photo's `edit_url` is null) in the reel controls, updated as the reel moves. `CLAUDE.md` documents the new `edit_url` parameter in one sentence.

- [ ] **Step 1: Write failing tests** in `tests/test_web.py`: `test_pick_includes_edit_url_from_the_host_function`, `test_edit_url_is_null_when_no_function_is_given`, `test_edit_url_failure_keeps_the_photo_and_gives_null` (function raises; returns None; returns a non-string; returns ""; photo with empty `rel_path`), `test_edit_url_is_called_with_the_photos_rel_path`, `test_template_has_the_edit_link` (id `edit-link`, hidden, `target="_blank"` and `rel` containing `noopener`), `test_script_sets_the_edit_link_from_the_match` (the script mentions `edit_url` and `edit-link`, no `innerHTML`; the link's href is set with `setAttribute("href", ...)` only for a string beginning with `/` or `http://` or `https://`, never `javascript:`).
- [ ] **Step 2: Run them; expect FAIL.**
- [ ] **Step 3: Implement** per the Interfaces block. Keep `jukebox.js` within the 450-line cap.
- [ ] **Step 4: Run the full suite and `node --check jukebox/static/jukebox.js`; expect PASS.** State in the report that the page needs a real-browser check.
- [ ] **Step 5: Commit** `feat: open in Immich link on each photo (JUKEBOX-004)`.

---

### Task 4: One hit per photo

**Files:**
- Modify: `jukebox/match.py`
- Test: `tests/test_match.py`

**Interfaces:**
- Consumes: `match_song(...)` from Task 1 (candidates come from `source.nearest(...)`, which returns one hit per photo *chunk*).
- Produces: `match_song` keeps one candidate per `photo_id`, the one with the highest `similarity` (ties keep the earlier candidate), applied after the `skip` filter and before confidence, scoring and the drift draws. Candidate order among the survivors is unchanged, so with no duplicate photo ids the output (including the drift draws) is identical to before. Reason: a photo whose text exceeds the chunk size (2000 characters, for example after a long note is added to it in the photo database) has two chunks, and the nearest-chunk query would return that photo twice.

- [ ] **Step 1: Write failing tests** in `tests/test_match.py`: `test_duplicate_photo_ids_keep_the_best_similarity_hit` (two hits, same id, 0.6 and 0.8 gives one match scored from 0.8), `test_duplicate_tie_keeps_the_earlier_candidate`, `test_dedupe_runs_after_skip_and_before_confidence` (a skipped duplicate does not resurrect; the low-confidence check uses the surviving candidates), `test_no_duplicates_gives_identical_output_and_draws` (same seed, same results as a run without the change; compare against the stored expectation from an existing test).
- [ ] **Step 2: Run them; expect FAIL.**
- [ ] **Step 3: Implement** in `match_song`.
- [ ] **Step 4: Run the full suite; expect PASS.**
- [ ] **Step 5: Commit** `feat: show each photo once even if it has several chunks (JUKEBOX-004)`.

