# Match reasons design

Extends the memory jukebox (`docs/superpowers/specs/2026-11-27-memory-jukebox-design.md`).

## Intent

Every photo the jukebox shows must say why it matched. A real-data test showed good matches but a
"because" line that was almost always the fallback "similar mood". The reason code compares each song
tag as a WHOLE phrase with the photo's keywords and description, so the tag "baby blankets" never
matches a photo tagged "baby, newborn, blanket". Make the reason name what the song and the photo
actually share.

## Goals, non-goals

- Goal: a reason lists the words (or whole tags) that appear in both the song's tags and the photo's
  keywords or description, up to the existing limit of 5, in the song's tag order.
- Non-goal: no change to ranking, scores, confidence, or what photos are returned. Only the `reason`
  list changes.
- Anti-goal: a reason that sounds literal but is not (a common word like "the" or "night" matching
  loosely). Better to fall back to "similar mood" than to show a misleading word.

## Approach

Considered:

- **A.** Keep whole-tag matching only. Rejected: it is the cause of the problem.
- **B.** Word-level matching with plural folding and a small stop list. Chosen: cheap, deterministic,
  no model call, easy to test.
- **C.** Ask a model to explain each match. Rejected: slow and costly for a page that shows 12 photos
  per song, and the explanation could invent things that are not in the photo.

Rules for B, in `_reason` in `jukebox/match.py`:

1. For each song tag in order (imagery then themes, as `_song_words` returns them): if the whole tag
   appears in the photo text as a whole-word phrase (today's rule), the tag itself is a reason.
2. Otherwise split the tag into words, ignore stop words and words shorter than 3 characters, fold a
   trailing plural ("blankets" to "blanket", "stories" to "story", "uniforms" to "uniform"; "glass"
   and "bus" stay as they are) and report each word that also appears, after the same folding, among
   the photo's words. A word is reported in its song-tag spelling, lowercase.
3. Remove duplicates, keep first-seen order, cap at `MAX_REASON_WORDS` (5); if nothing remains the
   reason is `["similar mood"]` as today.
4. The photo's words come from its keyword list and description. A multi-word tag still cannot match
   across two separate photo keywords for the whole-phrase rule (the existing newline guard stays);
   the word-level rule does not need the guard.

The stop list is a short fixed set of function words and generic filler (articles, prepositions,
pronouns, "and", "or", "with", "from", "into", "over", "under", "through", plus a few generic words
like "thing", "something"). Its exact contents are the builder's call.

## What is left to the builder

The stop list contents, the folding helper's exact shape, and test data (invented names only).
