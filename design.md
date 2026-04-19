# design.md — music_ingest.py

This document explains the *why* behind the ingest pipeline. For usage instructions see `README.md`; for implementation internals see `programmers_notes.md`.

---

## The problem the jukebox solves

The memory-jukebox project's goal is that a person picks a song from their own music library and a visual reel of photos from their own archive plays alongside it — matched to the song's era, mood, and imagery. The matching should feel organic and surprising, not deterministic.

For that to work, the software needs to know two things about each song that are not normally stored together:

1. **What the song is** — title, artist, album, year, genre, MusicBrainz IDs (bibliographic data, readily available from many music managers).
2. **What it evoked in the listener** — the emotional and imagistic themes that a human curator would attach to it, in vocabulary that overlaps with how photos get described (`dusk`, `coast`, `solitude`, `celebration`, not `tempo 120bpm` or `minor key`).

The ingest pipeline's job is to produce both, progressively, from the data sources the user already has.

---

## Architectural decisions and their reasons

### Standalone database

The music ingest writes to its own SQLite file (`music_index.db`) rather than the photo archive's `ingest_index.db`. The matching engine joins them later via `ATTACH DATABASE`.

**Why:** The two domains evolve independently. The photo archive grows when new backup drives are connected; the music archive grows when new albums are purchased or ripped. Coupling them in one database file would mean every photo ingest blocks every music ingest, or vice versa. They also happen on different machines in this household's setup — music on the GPU server, photos on a workstation. Two files, one ATTACH at query time, is the minimum-surface solution.

### Subcommand-per-phase, not one monolithic run

The ingest is seven subcommands (`init`, `jellyfin`, `lyrics`, `mediamonkey`, `themes-genre`, `themes-musicbrainz`, `themes-llm`, `report`), not one "run everything" command.

**Why:** The phases have wildly different cost profiles:

| Phase | Typical cost for 2,000-track library |
|---|---|
| `jellyfin` | Seconds |
| `lyrics` | Seconds |
| `mediamonkey` | Seconds |
| `themes-genre` | Seconds |
| `themes-musicbrainz` | ~35 minutes (rate-limited) |
| `themes-llm` | Hours (depends on model and GPU) |

A single run-everything command either forces the user to wait for the slowest phase or encourages "interrupt when bored" behaviour that corrupts state. Separate subcommands make each phase cheap to re-run when the user wants to add more data or try a different model, and make interruption harmless.

### Three sources of bibliographic data, not one

Jellyfin NFOs are the primary source. MediaMonkey is queried for personal-significance data only. LRC files attach lyrics. None of these sources is authoritative alone:

- **Jellyfin** has good bibliographic coverage but no play history or ratings.
- **MediaMonkey** has rich play history but inconsistent MusicBrainz IDs (depends on whether the user ran Picard).
- **LRC** files provide concrete imagery vocabulary for free, but only for songs the user has bothered to download lyrics for.

The ingest merges them with clear provenance (the `source` column on `songs`: `'jellyfin'`, `'mediamonkey'`, or `'both'`) so the user can audit where any given piece of data came from.

### Three-tier theme generation, not one

The three theme sources (`genre`, `musicbrainz`, `llm`) represent a deliberate progression from cheap-and-coarse to expensive-and-specific. They are additive, not exclusive — every song can accumulate themes from multiple sources, with `song_themes.source` distinguishing them. The matching engine can later weight or filter by source.

**Genre dictionary** is a handcrafted map of about 15 genre-substring patterns to 3–6 themes each. This is opinionated (the maintainer's view of what "blues" evokes visually) and deliberately not exhaustive. Its job is to give every song at least some themes as a baseline, instantly, with no API calls.

**MusicBrainz artist tags** are community-contributed and so reflect a broader consensus than genre alone. Queried at artist level rather than per-track because:

- Artist MBIDs are reliably populated in Jellyfin NFOs; per-track MBIDs usually aren't.
- Most useful mood/theme tags on MusicBrainz live at the artist level anyway (tempo, mood, decade, style).
- Per-artist queries at 1 req/sec cost minutes, not hours.

**LLM-generated themes** are the richest signal but the most expensive to produce. The prompt feeds in the artist biography (up to 800 chars) and lyrics (up to 1200 chars) along with title/artist/year/genre, and asks for concrete imagery vocabulary — explicitly forbidding musical jargon. The intent is to produce themes in the same descriptive register that the photo vision-tagger uses, so matching becomes a direct vocabulary overlap rather than a cross-domain translation problem.

The LLM phase is biased by default toward high-significance songs from the reminiscence-bump window (1971–1991 for this user), because those are the songs the jukebox will most likely play. Low-played, low-rated songs can be processed later if the user wants complete coverage.

### Significance as a single derived score

`significance_score = log(play_count + 1) × (rating / 5.0)` collapses two personal-significance signals into one comparable number.

**Why `log(play_count + 1)`:** Raw play count is misleading — a song played 100 times doesn't matter twice as much as one played 50 times; both are "on heavy rotation" in a way a song played twice is not. Logarithmic scaling captures the intuition that the gap between 1 and 10 plays matters more than the gap between 100 and 200.

**Why rating as a multiplier:** A high play count on a three-star song reflects convenience (it's on an album you often listen to) more than preference. Rating scales the interpretation. Songs with no rating get a neutral `0.5` multiplier so they can still rise on play count alone.

This score then drives LLM-phase prioritisation and (later) jukebox song-selection weighting. It is never the only signal — but it is the cheapest-to-compute proxy for "music that actually mattered."

### Remixes as distinct songs, not merged

An early draft of the script normalised "Wanted (Radio Edit)", "Wanted (Vince Clarke Remix)", and "Wanted" to the same canonical title, intending to deduplicate. That was wrong.

**Why:** These are different audio files. If the user chose to own and play the Vince Clarke remix 47 times, that is a distinct personal-significance signal from playing the original once. The database must preserve these as separate rows or it loses information the jukebox will want.

### Album-level NFO as the primary Jellyfin source, not per-track

Jellyfin music libraries typically store one `album.nfo` per album folder, with inline `<track>` children listing each song's title, position, and duration. Per-track `.nfo` files are uncommon in music libraries (they're more typical in movie/TV libraries).

The ingest walks for `album.nfo` and `artist.nfo` specifically, then iterates the inline tracks. Audio files are matched to tracks by position-prefix (`07 - Wanted.mp3`) or title substring in the same folder. This makes the Jellyfin phase both fast (one file parse per album, not per track) and tolerant of the fact that track NFOs may not exist.

### Artist biography in its own table, not duplicated per song

The `artists` table exists because the White Town biography is 1.5 KB of text, and the same band has 27 tracks on one album. Storing the biography once keeps the database compact and lets the LLM phase join once per song rather than carrying the bio through every row.

---

## What the ingest does not do (by design)

- **It does not modify any source file.** Jellyfin NFOs, LRC files, and MM5.DB are read-only inputs. The music files themselves are never touched. If the ingest goes wrong, the fix is to delete `music_index.db` and re-run.
- **It does not fetch audio from the internet.** Missing audio files (tracks listed in NFO but not present in the folder) are flagged in the report, not downloaded.
- **It does not dedup across the music library.** Duplicates in the source library become duplicates in the database. The jukebox's song-selection logic will handle preference between versions.
- **It does not produce reels.** That's `match.py`'s job. The ingest only produces the data substrate.

---

## What's deferred to later components

### `match.py` — the matching engine

When built, `match.py` will open both databases:

```python
conn = sqlite3.connect(':memory:')
conn.execute("ATTACH DATABASE 'music_index.db' AS music")
conn.execute("ATTACH DATABASE 'ingest_index.db' AS photos")
```

and run queries that join song themes to photo tags, weighted by era proximity and significance. The matching query is sketched in earlier design conversations and will involve a `WITH candidate_photos AS (...)` CTE that scores photos on theme overlap, era proximity, and sharpness, with a small random drift factor so the same song played twice yields different reels.

### The player itself

Three candidate architectures, in order of increasing ambition:

1. **HTML single-page app** — `sql.js` reads the databases, HTML5 audio plays the song, photos cross-fade. Local-only, no server, portable.
2. **Python desktop app** — PyQt or Tkinter, more control over timing and the Ken Burns effect.
3. **Raspberry Pi embedded artefact** — a physical object that lives in a room. One button to shuffle, one to pick a song. This is the arts-and-health variant.

The database is designed so that any of the three can read it without modification.

---

## References

Gerdner, L. A. (2012). Individualized music for dementia: Evolution and application of evidence-based protocol. *World Journal of Psychiatry, 2*(2), 26–32. https://doi.org/10.5498/wjp.v2.i2.26

Janata, P., Tomic, S. T., & Rakowski, S. K. (2007). Characterisation of music-evoked autobiographical memories. *Memory, 15*(8), 845–860. https://doi.org/10.1080/09658210701734593

Krumhansl, C. L., & Zupnick, J. A. (2013). Cascading reminiscence bumps in popular music. *Psychological Science, 24*(10), 2057–2068. https://doi.org/10.1177/0956797613486486

Lee, J. H., Bainbridge, D., Cunningham, S. J., & Downie, J. S. (2015). Crowdsourcing metadata for the MusicBrainz community: Challenges, implications, and directions. In *Proceedings of the 16th International Society for Music Information Retrieval Conference* (pp. 417–423). https://doi.org/10.5281/zenodo.1417812
