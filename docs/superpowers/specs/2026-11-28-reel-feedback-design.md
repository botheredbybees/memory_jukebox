# Reel feedback design

Extends the memory jukebox (`docs/superpowers/specs/2026-11-27-memory-jukebox-design.md`).

## Intent

First real use of the page showed that a photo matched to a song can be wrong in a way that matters
(a badly captioned, distressing photo shown beside a gentle song), that the reel loops a small fixed
set of photos, and that the thumb buttons record a vote but change nothing the viewer can see. The
viewer needs to say "never show this", "not for this song", "more like this" and "show me more photos",
and the page must honour it at once and next time.

## Goals, non-goals, anti-goals

- Goal: **Never show this photo** hides a photo from every song, immediately and for good, with a one-step undo.
- Goal: **Thumbs down** removes the photo from the reel now and from that song's future picks. **Thumbs up**
  keeps it and ranks it first the next time that song is picked.
- Goal: **More photos** appends the next batch of photos for the same song, skipping everything already
  shown or hidden. A first pick returns 24 photos instead of 12.
- Non-goal: no change to the photo database. It stays read-only. Corrections to a photo's description
  or embedding are a separate piece of work (JUKEBOX-005); hiding is the jukebox's own remedy.
- Goal: each photo carries an **Open in Immich** link when the host app supplies one, opening the photo's
  Immich page in a new tab so its description and tags can be edited there. Edits made in Immich do not
  reach the database the jukebox reads (JUKEBOX-005), so the link is for viewing and for the owner's
  memoir notes, not a fix for a caption; the hide button is the remedy for a bad caption. The jukebox
  does not know about Immich: it only shows a URL the host gives it.
- Anti-goal: a hidden photo must never come back by another route (a later pick, More photos, another song,
  a restart of the app). A thumbs-down photo must never come back for the same song.

## Approach

Considered:

- **A.** Store hides and votes in the photo database. Rejected: it is read-only by design and shared.
- **B.** Store them in the jukebox's own SQLite `listen_log`, which already records thumbs and has a
  `photo_id` column. Chosen: no schema change, survives restarts, and the history is useful in itself.
- **C.** Keep them in the browser only. Rejected: lost on a different device or browser.

Rules:

1. **Events.** Add `hide` and `unhide` to the allowed events in `jukebox/service.py` (`EVENTS`). The
   existing `thumb_up` and `thumb_down` events are used as they are. A `hide` is logged under the song
   being viewed, but applies to the photo for every song.
2. **What is excluded.** For a pick of song S, the excluded photo ids are: every photo whose latest
   `hide`/`unhide` event is `hide` (any song), plus every photo whose latest `thumb_up`/`thumb_down`
   event for song S is `thumb_down`, plus any ids the caller passes in `exclude` (the photos already
   shown). "Latest" means the highest `listen_log.id`.
3. **What is preferred.** Photos whose latest `thumb_up`/`thumb_down` event for song S is `thumb_up` are
   "liked": when one appears among the candidates it is ranked ahead of every unliked candidate
   (a new weight `liked`, default 1.0, which exceeds the largest possible other score components).
4. **Pool size.** The matcher asks the photo source for `k * 4 + len(excluded)` candidates (capped at
   2000), drops the excluded ones, then scores and returns the best `k`. Confidence is judged on the
   candidates that remain.
5. **API.** `POST /api/pick` accepts optional `exclude` (a list of at most 1000 photo-id strings, each at
   most 200 characters) and optional `k` (an integer from 1 to 48; default 24). Anything else is a 400.
   When nothing is left and `exclude` was given, the note is "No more photos for this song."
6. **Page.** The reel gains three buttons: "Never show this photo", "More photos", and (after a hide)
   "Undo hide". Thumbs down and Never show remove the current photo and move on to the next; if the reel
   is empty, it says so and offers More photos. Undo puts the last hidden photo back where it was and
   logs `unhide`. More photos sends every photo id shown so far for this song as `exclude` and appends
   the result; when it returns nothing it says so and disables itself until another song is picked.
   Late replies for a song that is no longer current are ignored, as the page already does for picks.

7. **Edit link.** `make_blueprint` gains an optional `edit_url: Callable[[str], str | None] | None = None`
   (the host's function from a photo's `rel_path` to a URL). Each match in the pick JSON gains
   `"edit_url"` (a string or null). A host function that raises, or a photo with no `rel_path`, gives null for
   that photo; the photo is still shown. The page shows the link only when it is not null. The host in
   the photo app builds the URL on its own side and does the Immich lookup when the link is clicked,
   so a pick makes no Immich call.
8. **Logging safety.** `POST /api/log` answers 400 for `hide`, `unhide`, `thumb_up` and `thumb_down` without a
   `photo_id`, so a page bug cannot silently drop a "never show again".

## What is left to the builder

Button labels' exact wording beyond those given, layout and styling in the existing page style, test
data (invented names only), and how the JS keeps its state tidy. The existing test that caps
`jukebox.js` at 300 lines is raised to 450 lines for this change (a recorded ruling; the file may not
grow past that without another decision).
