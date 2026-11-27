# Memory Jukebox: design

Status: approved by the listener, 2026-11-27. Date: 2026-11-27.

## Intent

A personal reminiscence tool for one listener, for private use on a home network. You choose a
song and a reel of photos from your own life drifts past, matched to what the song is about and
what it evokes. The idea comes from the reminiscence bump (the songs that lodge in memory from
roughly ages 10 to 30) and from cascading bumps, where music inherited from parents and
grandparents also carries weight.

The listener grew up before digital photography. The years when the music mattered most have
almost no photos, and the years with tens of thousands of photos have little of the music that
mattered. A match on release year therefore fails exactly where it matters. The jukebox matches
on **meaning**: what a song's lyrics and context describe, against what a photo shows.

## Goals

- Pick a song, hear it, see photos that fit its imagery and themes, each with a visible reason
  ("matched: sea, leaving, night").
- Work across the whole life archive, not only the years that have photos.
- Stay on the home network. No lyrics, photos, titles or descriptions go to a hosted service.
- Read-only on the media drive. Never write to, move or delete the music or photo files.
- Resumable: every long job can stop and restart without redoing finished work.
- Build up a record of what the listener actually plays, stars and skips, so that later ranking
  uses real behaviour.

## Non-goals

- No sharing, accounts, multi-user support or public hosting.
- No mobile app, no physical Raspberry Pi object in this phase (deferred).
- No editing of photo or music metadata. Fixing tags happens in the existing photo tools.
- No use of memoir text in matching in this phase (planned later; keep the data path open).
- Not a general music player or library manager.

## Anti-goals (a failure even if it technically works)

- Photos that appear with no explanation. Every match shows its reason.
- A blank screen for songs from years with no photos. The matcher must always find something
  plausible, and say how confident it is.
- Guessed lyrics presented as real lyrics. Tags made from a title alone are marked low confidence.
- Any step that copies private photos, lyrics or descriptions outside the home network.

## Context: what exists (observed 2026-11-27)

- **Music:** about 176,000 audio files (mostly mp3, also wav, m4a, wma) in a Jellyfin-style tree
  `Artist/Album/NN. Title.ext`. About 29,000 `.lrc` synced-lyrics files. About 17,000 `.nfo`
  Jellyfin sidecars (`artist.nfo` with a biography, `album.nfo` with a review). The sidecar text is
  mostly encyclopaedic (dates, sales), useful for era and genre, weak for mood.
- **Photos:** about 85,000 personal photos already catalogued in a Postgres database with vector
  search. Each has a date, a one-sentence description and short visual tags (for example
  `beach, pebbles, shoreline`). Coverage is very uneven: before 2000 there are well under 100
  photos; from 2003 there are tens of thousands. More metadata is being added over time, so the
  jukebox reads photos **live** and keeps no copy.
- **No play history:** the old media-player database with play counts and ratings is lost.
- **Compute:** a media server with a mid-range GPU, and a separate, more powerful model server
  running Ollama. The existing photo "Memoir Draft" feature already calls the model server through
  a small client with a clear "unavailable" error, and parses model output defensively because
  Ollama ignores `format=json`.
- **Photo web app:** a Python Flask app, with features added as blueprints (the Memoir Draft page
  is one). It lives in the listener's separate photo/knowledge-base repo, which the listener owns
  and releases. That repo's own rules require its full process (brainstorm, plan, TDD, verify) for
  anything that touches the live photo database or the web app.
- **Photo embeddings:** photos are embedded with `nomic-embed-text` into a pgvector table, the same
  model planned here for songs, so vectors are directly comparable. Table and column names, vector
  dimension and distance metric were **not** read for this spec; verifying them is the builder's
  first task.
- **Existing code in this repo:** `music_ingest.py` already builds a SQLite music index with a
  subcommand per phase. `design.md` and `programmers_notes.md` describe it.

## Approaches considered

1. **Standalone service** with its own web page, reading photos read-only from the photo
   database. Clean repo boundary, but a second web app to run and secure.
2. **A new page inside the existing photo web app**, beside its Slideshow page. Least new
   infrastructure, same login-free home-network access, and the memoir features it already has
   can join matching later. Cost: the jukebox page is coupled to that app's codebase and release.
3. **Copy the photo index** into the jukebox and join with `ATTACH DATABASE` (the original
   design). Simple, but the copy goes stale while photo metadata keeps improving.

**Chosen: 2**, by the listener, because memoir information may join the matching later. The
matching and tagging code stays in this repo as a plain Python package with no web dependency, so
the web page is a thin layer over it. That keeps option 1 open if the coupling ever hurts.

## Design

### Parts

1. **Music index** (`music_ingest.py`, extended). Scans the music tree read-only. Records artist,
   album, title, file path, file-tag year, whether a `.lrc` exists, and the `.nfo` text. Stored in
   its own SQLite file (`music_index.db`).
2. **Tagger.** Turns each song or album into tags the photo side can match.
   - **Tier 1, songs with a `.lrc`:** the model server reads the lyrics and returns (a) a few
     concrete imagery words (sea, road, kitchen, night, train) and (b) a few themes or feelings
     (longing, homecoming). Roughly 29,000 songs; an overnight resumable batch.
   - **Tier 2, everything else:** tags at album or artist level from the `.nfo` text, genre and era,
     marked as lower precision.
   - **Tier 3, title only:** if even that text is missing, tags from title, artist and album, marked
     low confidence.
   - Tiers 2 and 3 are also written by the model server, from the same prompt shape with less input.
   - Every tag row stores its tier, the model name and a timestamp.
   - **Coverage (my call):** the batch pre-tags Tier 1 only. Any other song is tagged **on demand**
     the first time it is picked (a few seconds), then cached. If the model server is down, the
     page falls back to a rule-based tag from genre, era and artist, marked low confidence, so
     the screen is never blank. Tagging the whole library in advance is optional later work.
3. **Embeddings.** Imagery and theme text for each song is embedded on the media server with the
   embedding model already installed (`nomic-embed-text`) and stored with the song. Photo
   descriptions and tags are embedded by the existing photo system with the same model; the jukebox
   uses those vectors and never re-embeds photos. **First task:** confirm the photo model name,
   dimension and distance metric. If they do not match, stop and report; do not re-embed 85,000
   photos or keep a copy (my call). Song vectors live in the jukebox's SQLite; the matcher
   fetches the song vector and queries the photo table with it, so no vectors cross databases in
   bulk.
4. **Matcher** (`match.py`, no web dependencies). Given a song, returns ranked photos, each with
   a score and a human-readable reason (the shared imagery or theme words). Inputs: embedding
   similarity (main signal), era proximity as a gentle bonus (never a filter), and a small random
   drift so repeat plays vary. Always returns results; if confidence is low it says so.
5. **Listening log.** Stored in the jukebox's own SQLite file, never in the live photo database
   (my call: that database is load-bearing and write access to it is out of scope). The page
   records play, star, skip and, in review mode, thumbs up or down on each shown photo.
   Review mode is how the listener judges "plausible" and "yes, that's it"; the thumbs are the
   labelled set used to tune the matcher's weights. The weights (similarity, era bonus, drift)
   are plain config values with sensible defaults (my call).
   No ranking uses it in this phase beyond ordering the song picker (recently starred first);
   the point is to start collecting history.
6. **Page.** A new Flask blueprint added to the existing photo web app, on the home network. The
   blueprint file is a thin layer in the photo repo; the matcher, tagger and index live in this
   repo as an importable package (my call). The listener owns both repos, and the photo-repo change
   is one new blueprint plus its registration, built under that repo's own rules. Song-first (my call;
   the listener did not choose): search or browse for a song, press play, and see photos
   drift with a short "why" caption. Audio is streamed from the media server (from the Jellyfin
   service or served directly; see "Left to the builder"). The reverse direction (start from a
   photo, a year or a person and hear songs) is a later phase and the matcher is written
   symmetrically to allow it.

### Data flow

```
music tree -> music_ingest -> music_index.db
                                 |
   lyrics + nfo -> model server -> tags (tier-marked) -> embeddings
                                                          |
photo database (live, read-only) -> photo vectors --------+--> match.py -> page
                                                                          |
                                                              listening log (own table)
```

### Priorities without play history (my call)

No ranking by play count is possible. Instead: Tier 1 runs first for the 29,000 songs that have
lyrics, because someone chose to keep those. Within Tier 1, songs from the reminiscence-bump window
(about 1971 to 1991) run first. The listening log gradually replaces this ordering.

## Constraints

- Read-only on the media drive. Writes go only to the jukebox's own SQLite file. The live photo
  database is read-only for the jukebox: no tables created, no rows written.
- Everything local. The model server and media server are on the same network; no hosted APIs.
- The model server may be off or busy: every call raises a clear "unavailable" error and the
  batch resumes later without redoing work.
- The media drive is nearly full; do not write large files to it. Keep the databases small.
- The repository is public: no personal names, addresses, hostnames, credentials or photo
  contents in the repo, its tests or its docs. Use fixtures and anonymised examples.

## Success

- Pick a song with lyrics. A few seconds later, photos appear with a reason shown, and the
  listener judges most of the first dozen as "plausible" and a few as "yes, that's it".
- Pick a song from the 1950s or 1970s, years with almost no photos. The page still shows photos
  with a confidence note, and not a blank screen.
- Kill the model server mid-batch, restart: it continues without redoing finished songs.
- No file on the media drive changed (checked by a before-and-after listing).

## Left to the builder

- Database layout of the tag, embedding and listening-log tables.
- Exact model prompts, tag counts per song, and the prompt/parse code, reusing the pattern in the
  existing memoir model client (`think:false`, defensive parsing, unavailable error).
- Which model: trial the large model-server model against the smaller local ones on 20 songs
  (10 the listener knows well, 10 random Tier 1), shown blind side by side as in the listener's
  earlier model bake-off, and pick; record the choice. The trial does not block the rest.
- How audio is served to the page (Jellyfin stream versus direct file route).
- Connection details (model server, photo database, media paths) come from environment variables
  or a config file outside the repo; none are committed (my call).
- `music_ingest.py`: make the old media-player database an optional source, since it is lost.
- How the compilation-year problem is handled (a track on "70's Hits" carries the compilation's
  year); start with the file tag and flag doubtful years.
- Test strategy (fixtures with a handful of invented songs and photos).

## Open

- Whether release year should later come from an external source (for example MusicBrainz). It
  conflicts with "stays local", so it is **not** in this phase.
- Whether the Raspberry Pi object, or a phone view, comes after this.
