# Match reasons Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make each photo match's reason name the words the song's tags and the photo share, instead of almost always "similar mood".

**Architecture:** One function, `_reason` in `jukebox/match.py`, gains a word-level rule after the existing whole-tag rule. Nothing else changes: ranking, scores and confidence are untouched.

**Tech Stack:** Python 3.12, pytest with `-W error`.

**Spec:** `docs/superpowers/specs/2026-11-28-match-reasons-design.md`

## Global Constraints

- Only the `reason` list changes. `match_song`'s signature, `Match` fields, scores, ordering and confidence must be identical for the same inputs.
- `MAX_REASON_WORDS = 5` and `FALLBACK_REASON = "similar mood"` keep their values.
- `jukebox/match.py` stays a pure module: no web, no database, no network, no new third-party dependency; stdlib only.
- Tests use invented data only (no real artist, album or person names). Run with `python -W error -m pytest -q -p no:cacheprovider -p no:asyncio`.
- `music_ingest.py` is not modified.

## Review Focus

- A reason must never show a stop word or a very short word ("the", "of", "a", "in") even when the photo text contains it.
- Plural folding must not mangle words ending in "ss", "us", "is" ("glass", "bus", "iris" stay whole) or very short words.
- Whole-tag matches still come first and still win over their own words (no "military uniforms" followed by "military", "uniform").
- Photos with no tags and an empty description, and songs with no tags at all, give `["similar mood"]`, never an error.
- Accented and non-ASCII words ("café", "señor") compare equal to themselves; matching is case-insensitive.
- A very long description or many tags must not make the function slow (no per-word regex scans of the whole text).

---

### Task 1: Word-level match reasons

**Files:**
- Modify: `jukebox/match.py` (`_reason` and small private helpers)
- Test: `tests/test_match.py`

**Interfaces:**
- Consumes: `_song_words(tags) -> list[str]` (lowercase tag phrases, order kept), `PhotoHit` with `.tags: list[str]` and `.description: str`.
- Produces: `_reason(words: list[str], photo: PhotoHit) -> list[str]` with the rules in the spec's Approach section; same return type as today. Add private helpers as needed (for example a plural-folding function and a `STOP_WORDS` frozenset) in `jukebox/match.py`.

- [ ] **Step 1: Write failing tests** in `tests/test_match.py`: `test_reason_names_shared_words_when_the_whole_tag_is_absent` (tag "baby blankets", photo keywords `["baby", "newborn", "blanket"]` gives `["baby", "blanket"]`), `test_whole_tag_match_is_reported_whole_and_not_repeated_as_words` ("military uniforms" present as a phrase gives exactly `["military uniforms"]`), `test_plural_folding_matches_either_direction_but_leaves_glass_and_bus_alone` (photo "glasses" vs tag "glass" folds, "bus" vs "bu" does not), `test_stop_words_and_short_words_never_become_reasons` (tag "the end of a day" with a photo containing "the", "of", "a", "end" gives `["end", "day"]` only if those are in the photo, and never "the"/"of"/"a"), `test_reason_order_follows_song_tag_order_and_is_capped_at_five`, `test_no_overlap_gives_the_fallback`, `test_empty_photo_text_or_no_song_tags_gives_the_fallback`, `test_reason_is_case_and_accent_insensitive`, `test_reason_has_no_duplicates`. Update any existing test that asserted a multi-word tag cannot match across two photo keywords so that it still asserts the whole PHRASE is not reported as one reason (its separate words may now appear).
- [ ] **Step 2: Run them; expect FAIL** (current `_reason` only does whole-tag matching).
- [ ] **Step 3: Implement** the word-level rule in `_reason` per the spec: whole-tag rule first for each tag, otherwise the tag's significant words folded and compared with a set of the photo's folded words (tokenise the photo text once per call, not per tag).
- [ ] **Step 4: Run the full suite; expect PASS** (622 existing tests plus the new ones).
- [ ] **Step 5: Commit** `feat: match reasons name the words a song and a photo share (JUKEBOX-003)`.
