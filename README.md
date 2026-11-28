# memory-jukebox

A personal photo-and-music reminiscence tool: pick a song you love, and watch a reel of photos from your own archive drift past, matched to the song's era, mood, and imagery. Intended for a family audience (one household, not public distribution) and designed to draw on the well-documented phenomenon of music-evoked autobiographical memory.

This repository holds the **music metadata ingest** pipeline (`music_ingest.py`) and the **`jukebox/` package**: song tagging, embedding, photo matching and a Flask page for an existing host app. The photo pipeline lives separately in `photo-dedupe`. The jukebox commands, the order to run them, the `JUKEBOX_*` settings and how to register the page are in `CLAUDE.md` under "Jukebox package".

---

## Background: the reminiscence bump

The project rests on a few well-replicated findings from memory research. They explain why songs are the starting point and why the jukebox ranks and prioritises the way it does.

- **The bump.** People remember more of their lives from roughly ages 10 to 30 than from earlier or later, and they rate those memories as more vivid and more important. The same period is also remembered best for general knowledge such as films and current events (Rubin, Rahhal, & Poon, 1998).
- **Music carries the bump.** Older adults gave their highest emotion ratings to songs from their youth and remembered more about them (Schulkind, Hennis, & Rubin, 1999). In a large study with popular songs, about 30% of song presentations evoked an autobiographical memory, most songs evoked emotion (mostly positive), and nostalgia was the third most common feeling (Janata, Tomic, & Rakowski, 2007).
- **The bump cascades.** Young adults show a bump for the music of their own youth and also for their parents' generation, which the authors link to the music heard at home in childhood (Krumhansl & Zupnick, 2013). In a household, songs can therefore matter across more than one generation.
- **A caveat that shapes the design.** The same 1999 study found that the songs often failed to cue memories of specific events. Emotion and familiarity are more reliable than detailed recall. So the jukebox treats photos as cues to a feeling and to imagery, not as a way to retrieve particular events.

**How the project uses this**

- **Matching is by meaning, not by year.** Photos from a person's bump years often predate digital cameras (the author's own collection has very few from before 2000), so a match on dates would find almost nothing. Each song is tagged with imagery and themes (from its lyrics where there are any) and matched to photos by embedding similarity.
- **Songs from the bump years are tagged first.** `PRIME_YEARS` in `jukebox/tagger.py` is a 20-year window, 1971 to 1991 by default, set for the author's own bump years. Change it for yours.
- **A small era bonus in ranking.** Photos taken near a song's year get a modest bonus (`Weights.era`, over a 30-year span). It is switched off for compilation albums, whose release year says nothing about the era a song evokes.
- **Favourites stand in for personal significance.** There is no play history to say which songs matter, so a favourites list (`favourites` commands in `CLAUDE.md`) can be built from folders of albums you chose.

These are design choices informed by the research, not claims about outcomes; nothing here has been tested as an intervention.

---

## Scope and adapting

This is a personal tool, built for one household around one set of tools. It works end to end there. It is not packaged to install elsewhere, so this section says what it assumes and where you would change it.

**The generic parts.** The `jukebox/` package has no machine names or addresses in it; everything configurable comes from `JUKEBOX_*` settings (see `CLAUDE.md`, "Jukebox package").

- **Tagging and embedding** talk to any Ollama-compatible server (`/api/generate` and `/api/embed`). The model names are settings; the embedding model defaults to `nomic-embed-text`.
- **Matching and ranking** (`jukebox/match.py`) is pure Python with tests: no web, database or network code.
- **Favourites, the listening log, and the hide and thumb feedback** live in the jukebox's own SQLite file.
- **The page** is a Flask blueprint (`jukebox/web.py`) that a host app mounts. The host supplies `photo_url(rel_path)` and, optionally, `edit_url(rel_path)`.

**Where it assumes the author's setup.** Two places, both isolated:

1. **Where the photos come from.** `PgPhotoSource` (`jukebox/photos.py`) runs one query against a Postgres database with pgvector. It expects photos stored as documents (`source_type = 'photo'`) with the caption text in `content`, a keyword list in `metadata->'keywords'`, a relative file path in `metadata->>'rel_path'`, and one embedding per text chunk in a `document_chunks` table. The embeddings must come from the same model as the songs' (768 dimensions with `nomic-embed-text`), or the two cannot be compared. To use another store, write a class with one method, `nearest(vector, k) -> list[PhotoHit]`, and pass it to `make_blueprint`. `FakePhotoSource` in the same file shows the shape and is what the tests use.
2. **How the music is read.** `music_ingest.py` reads Jellyfin `album.nfo` and `artist.nfo` files, LRC lyric files, and optionally a MediaMonkey database. A different layout needs a different reader that fills the same `songs` table. Its default Ollama host (`--ollama-host`) is the author's LAN address; pass your own.

**What you would bring:** a music library (lyrics make the tags much better); photos with text descriptions and embeddings made by the same embedding model; an Ollama server with a text model for tagging; and a Flask app to host the page.

**Not provided:** a way to caption and embed your photos (the author's photo pipeline is a separate project), a standalone server, or an installer. A standalone mode that indexes a folder of photos itself is an idea, not built.

---

## What this component does

`music_ingest.py` builds a standalone SQLite database (`music_index.db`) that describes your music collection in enough detail to drive the jukebox's photo-matching engine. It reads from four sources and progressively enriches what it knows:

1. **Jellyfin `album.nfo` files** — one per album folder, with inline track listings, genre, year, and MusicBrainz album IDs.
2. **Jellyfin `artist.nfo` files** — per artist, with biography and MusicBrainz artist IDs.
3. **LRC lyric files** — plain-text lyrics alongside audio files.
4. **MediaMonkey `MM5.DB`** — play counts, ratings, date added, and last-played timestamps. This is where personal significance comes from: a song played 100 times and rated five stars matters differently from one that's merely present in the library.

Three optional enrichment passes then generate the semantic themes that will drive photo-matching:

5. **Genre dictionary** — a small built-in map (folk → `acoustic, reflective, earthy, intimate, storytelling`; celtic → `sea, rain, diaspora, pastoral, old, windswept`; and so on).
6. **MusicBrainz artist-tag API** — community-contributed mood and style tags, queried once per artist, applied to every song by that artist.
7. **Local LLM via Ollama** — themes grounded in the artist biography and song lyrics, producing concrete imagery vocabulary (`coast`, `dusk`, `kitchen`, `road`) that matches the vocabulary the photo tagger uses.

Each phase is an independent, resumable subcommand. You can run them in any order, stop and restart freely, and re-run any one without affecting the others.

---

## Why a separate database?

The music ingest is independent of the photo ingest. Writing to its own SQLite file (`music_index.db`) means:

- The music pipeline can run on one machine while the photo pipeline runs on another.
- The music database is a self-contained artefact — easy to back up, move, or share.
- The jukebox player joins the two databases at query time via SQLite's `ATTACH DATABASE` — no schema coupling until the last possible moment.

---

## Quick start

```bash
pip install -r requirements.txt

# Create the database (or just run any other phase — the schema is auto-created)
python music_ingest.py init --music-db D:\music_archive\music_index.db

# Ingest Jellyfin album and artist NFOs
python music_ingest.py jellyfin --music-db D:\music_archive\music_index.db --nfo-root D:\music

# Attach any LRC lyric files to their songs
python music_ingest.py lyrics --music-db D:\music_archive\music_index.db --music-root D:\music

# Merge MediaMonkey play counts, ratings, and dates
python music_ingest.py mediamonkey --music-db D:\music_archive\music_index.db --mm-db "%APPDATA%\MediaMonkey5\MM5.DB"

# Generate themes (each phase is independent — run as many as you want)
python music_ingest.py themes-genre --music-db D:\music_archive\music_index.db
python music_ingest.py themes-musicbrainz --music-db D:\music_archive\music_index.db
python music_ingest.py themes-llm --music-db D:\music_archive\music_index.db --year-from 1971 --year-to 1991

# See what you've got
python music_ingest.py report --music-db D:\music_archive\music_index.db
```

---

## Requirements

```
requests>=2.31    (MusicBrainz API calls; optional)
ollama>=0.4       (LLM theme generation; optional)
tqdm>=4.0         (progress bars; optional)
```

`requests`, `ollama`, and `tqdm` are all optional — the script degrades gracefully if any are missing, refusing only the phases that need them. Only Python 3.10+ is required; everything else is standard library.

An NFO-saving Jellyfin music library is required for Phases 1 and 2. To enable NFO saving in Jellyfin, go to Dashboard → Libraries → (your music library) → Manage Library → turn on "Nfo" in the metadata savers list. The ingest handles UTF-8 BOMs, mangled ampersands, and stray whitespace without complaint.

A running Ollama server with a text-only LLM (`llama3.1:8b`, `qwen2.5:7b`, or similar) is required for Phase 7 only. The default host `http://192.168.1.20:11434` can be overridden with `--ollama-host`.

---

## What's in the database

The database has three primary tables and one operational log:

| Table | What it holds |
|---|---|
| `artists` | One row per artist, with biography, MusicBrainz ID, and genre. |
| `songs` | One row per song (or remix variant). Bibliographic fields, file path, lyrics, MediaMonkey play-stats, derived significance score. |
| `song_themes` | Many-to-many of songs to themes, tagged with `source` so you can tell genre-dictionary themes from MusicBrainz from LLM-generated. |
| `music_ingest_log` | Every run appends a row with a JSON stats blob — useful for debugging long runs. |

The `significance_score` on each song is a derived value: `log(play_count + 1) × (rating / 5.0)`, with unrated songs using `0.5` as a neutral multiplier. This single number captures "how much does this song seem to have mattered to me" and will weight the jukebox's song selection later.

---

## Subcommand reference

| Subcommand | Required flags | What it does |
|---|---|---|
| `init` | `--music-db` | Create or verify the database schema. |
| `jellyfin` | `--music-db`, `--nfo-root` | Parse all `album.nfo` and `artist.nfo` files under `--nfo-root`. Match each track to an audio file in its album folder. |
| `lyrics` | `--music-db`, `--music-root` | Find all `*.lrc` files under `--music-root`. Strip timestamps and metadata tags; attach to the matching song. |
| `mediamonkey` | `--music-db`, `--mm-db` | Open MM5.DB read-only, merge play counts and ratings into existing songs or insert new MM-only rows. Close MediaMonkey first. |
| `themes-genre` | `--music-db` | Apply the built-in genre-to-themes dictionary to every song with a genre. |
| `themes-musicbrainz` | `--music-db` | Query MusicBrainz for every artist with an MBID; apply returned tags to every song by that artist. Rate-limited to 1 request/second. |
| `themes-llm` | `--music-db` | Generate themes via Ollama. Supports `--year-from`, `--year-to`, `--min-significance`, `--require-lyrics`, `--limit`. |
| `report` | `--music-db` | Print coverage summary, top 20 songs by significance, and theme breakdown. |

---

## Known limitations

- **MediaMonkey schema drift.** The MM4 and MM5 schemas share the same core tables (`Songs`, `Artists`, `Albums`, `Genres`) but MM6 or later versions may change this. If the query fails, the script prints a diagnostic and you can inspect the schema with `sqlite3 MM5.DB .schema`.
- **Windows path case sensitivity.** The MM-to-Jellyfin path matching lowercases both sides, but if your libraries reference the same files via different mount points or drive letters, path-match will fail and fuzzy artist+title matching takes over. Check the `matched_path` vs `matched_fuzzy` numbers in the `mediamonkey` phase report.
- **Artist duplicates.** Jellyfin may write an artist name differently on different albums ("The Beatles" vs "Beatles"). Each distinct spelling becomes a separate `artists` row. A one-off SQL UPDATE can merge these when they matter.
- **Music copyright.** Designed for household/personal use only. Distribution of the resulting reels with copyrighted music would need separate licensing or substitution with Creative Commons material.

---

## Related components

- **`photo-dedupe`** — ingest, dedup, AI tagging, blur culling, and similar-scene culling for the photo archive. Independent development, same household, shared design philosophy.
- **`jukebox/match.py`** — the matching engine. It matches by meaning (song tags and photo captions, both embedded) and does not join the two databases directly.
- **The page** — a Flask blueprint (`jukebox/web.py`, with `static/` and `templates/`) that plays a song and shows its matched photos, mounted inside a host app (see "Scope and adapting").

---

## References

Istvandity, L. (2017). Combining music and reminiscence therapy interventions for wellbeing in elderly populations: A systematic review. *Complementary Therapies in Clinical Practice, 28*, 18–25. https://doi.org/10.1016/j.ctcp.2017.03.003

Janata, P. (2009). The neural architecture of music-evoked autobiographical memories. *Cerebral Cortex, 19*(11), 2579–2594. https://doi.org/10.1093/cercor/bhp008

Janata, P., Tomic, S. T., & Rakowski, S. K. (2007). Characterisation of music-evoked autobiographical memories. *Memory, 15*(8), 845–860. https://doi.org/10.1080/09658210701734593

Krumhansl, C. L., & Zupnick, J. A. (2013). Cascading reminiscence bumps in popular music. *Psychological Science, 24*(10), 2057–2068. https://doi.org/10.1177/0956797613486486

Lazar, A., Thompson, H., & Demiris, G. (2014). A systematic review of the use of technology for reminiscence therapy. *Health Education & Behavior, 41*(1_suppl), 51S–61S. https://doi.org/10.1177/1090198114537067

Rubin, D. C., Rahhal, T. A., & Poon, L. W. (1998). Things learned in early adulthood are remembered best. *Memory & Cognition, 26*(1), 3–19. https://doi.org/10.3758/BF03211366

Schulkind, M. D., Hennis, L. K., & Rubin, D. C. (1999). Music, emotion, and autobiographical memory: They're playing your song. *Memory & Cognition, 27*(6), 948–955. https://doi.org/10.3758/BF03201225

Westerhof, G. J., & Bohlmeijer, E. T. (2014). Celebrating fifty years of research and applications in reminiscence and life review: State of the art and new directions. *Journal of Aging Studies, 29*, 107–114. https://doi.org/10.1016/j.jaging.2014.02.003
