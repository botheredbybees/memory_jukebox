# Favourites list design

Extends the memory jukebox (`docs/superpowers/specs/2026-11-27-memory-jukebox-design.md`).

## Intent

There is no play history (the MediaMonkey database is lost), so nothing says which songs the
owner loves. Two collections the owner curated years ago do say it: a curated playlist folder tree
(a folder tree of albums, now empty of audio, so only the folder names survive) and an old iTunes
music folder (artist and album folders with real files). Turn them into a favourites list and use it
three ways:

1. **Tag first.** Tag the favourites' songs ahead of everything else, using album and artist notes
   where a song has no lyrics (tiers 2 and 3).
2. **Favourites in the picker.** A "My favourites" view on the page, and a heart on favourites in
   search results, so a session can start from songs the owner chose.
3. **Seed the model trial.** The blind model trial can draw part of its song sample from the
   favourites.

## Non-goals and anti-goals

- No change to how photos are matched or ranked. Favourites never touch the matcher.
- No audio is read, moved or written. The collections are read by folder name only.
- The favourites list itself is personal taste data. It lives with the owner's data, never in this
  public repository; tests use invented names only.
- Not a play-history substitute: no counts, no weighting. A song is a favourite or it is not.

## Approach

Considered:

- **A.** Store favourites as a flag column on `songs`. Rejected: `songs` is rebuilt by
  `music_ingest.py`, which this work must not touch, and a flag cannot say which source listed it.
- **B.** A separate `favourites (song_id, source)` table in the jukebox's own schema, filled by an
  import from a plain text list. Chosen. Re-running an import replaces that source's rows, so the
  list can be edited and re-imported; two sources listing one song is not a conflict.
- **C.** Read the two folders live at request time. Rejected: the iTunes folder is on a different
  machine from the index, and the playlist has no audio.

The list file is tab-separated, one entry per line: `source`, `artist`, `album`. A blank artist
means "any artist" (album-only); a blank album means "everything by this artist". A helper command
writes the file from a folder tree, and the owner can fix or add lines by hand; that is how names
that no automatic rule resolves get settled.

Matching an entry to songs, in order: album titles are compared after normalising (case, accents,
punctuation and underscores to spaces, disc markers like "(Disc 1)" removed); an exact normalised
match is tried first, then a close match (similarity of at least 0.88). When an artist is given it
must also agree, or the entry is **rejected** and reported (an album called "Greatest Hits" under
the wrong artist is the typical false match). The artists "Compilations" and "Various Artists", and
the album "Unknown Album", count as blank. Entries that match nothing are reported, never an error.

## What is left to the builder

Module layout beyond `jukebox/favourites.py`, report wording, test fixtures, and the exact look of
the heart and the "My favourites" button (plain markup in the existing page style).
