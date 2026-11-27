"""The favourites list: parse the owner's list file, match it to songs, store it.

The list is tab-separated, one entry per line: source, artist, album. A blank artist means
"any artist"; a blank album means "everything by this artist". Re-importing a source replaces
that source's rows.
"""

import os
import re
import sqlite3
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path

ALBUM_RATIO = 0.88
ARTIST_RATIO = 0.8
MIN_CONTAINED = 4
MIN_RATIO_LEN = 6
MAX_LISTED_ARTISTS = 5
MIN_FUZZY_LEN = 8
_ROMAN = {"i", "ii", "iii", "iv", "v", "vi", "vii", "viii", "ix", "x"}

_QUOTES = {"‘": "'", "’": "'", "‚": "'", "‛": "'",
           "“": '"', "”": '"', "„": '"', "‟": '"'}
_DISC = re.compile(r"\b(?:disc|disk|cd)\s*\d+\b")
_PLACEHOLDER_ARTISTS = {"compilations", "various artists", "unknown artist", "unknown"}
_PLACEHOLDER_ALBUMS = {"unknown album"}
_FOLD = {"ø": "o", "æ": "ae", "ß": "ss", "đ": "d", "ł": "l"}  # letters NFKD does not split


@dataclass(frozen=True)
class Entry:
    source: str
    artist: str
    album: str


@dataclass
class MatchResult:
    entry: Entry
    status: str  # "matched", "unmatched" or "rejected"
    song_ids: list[int]
    note: str
    approximate: bool = False  # matched by a close title or a loose artist, not by equality
    artists: list[str] = field(default_factory=list)  # distinct artists of the matched songs


@dataclass
class ImportReport:
    results: list[MatchResult]
    sources: list[str]
    songs: int
    per_source: dict[str, int] = field(default_factory=dict)  # distinct songs per source
    previous: dict[str, int] = field(default_factory=dict)  # rows per source before the import
    dry_run: bool = False

    def _count(self, status: str) -> int:
        return sum(1 for r in self.results if r.status == status)

    @property
    def matched(self) -> int:
        return self._count("matched")

    @property
    def unmatched(self) -> int:
        return self._count("unmatched")

    @property
    def rejected(self) -> int:
        return self._count("rejected")

    @property
    def cleared_sources(self) -> list[str]:
        """Sources none of whose entries matched. An import replaces them with nothing."""
        matched = {r.entry.source for r in self.results if r.status == "matched"}
        return [s for s in self.sources if s not in matched]


_SKIP_FOLDERS = {"Automatically Add to iTunes"}


def _listable(name: str) -> bool:
    """True if the name can be written as UTF-8 and holds nothing that would break a TSV line."""
    if any(c in name for c in "\t\n\r"):
        return False
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:  # undecodable bytes come back from the OS as lone surrogates
        return False
    return True


def _subfolders(path: Path) -> tuple[list[str], list[str]]:
    """The real (not symlinked) folders directly inside `path`, as (listable, unlistable)
    sorted names, minus the hidden, `$`-prefixed and iTunes auto-add ones. Files are never
    listed."""
    with os.scandir(path) as it:
        names = sorted(
            e.name for e in it
            if not e.name.startswith((".", "$")) and e.name not in _SKIP_FOLDERS
            and e.is_dir(follow_symlinks=False)
        )
    return [n for n in names if _listable(n)], [n for n in names if not _listable(n)]


def scan_folders(
    root: Path, layout: str, source: str, skipped: list[str] | None = None
) -> list[Entry]:
    """Turn a music folder tree into entries, from folder names alone.

    layout "albums": root/<album>, except that a folder holding folders is an artist
    (root/<artist>/<album>). layout "artist-album": root/<artist>/<album>, and an artist
    folder with no albums gives an artist-only entry.

    A folder name that is not valid UTF-8, or holds a tab, newline or carriage return, cannot
    be written safely as a list line, so it is left out; if `skipped` is given, each such
    name is appended to it.
    """
    if layout not in ("albums", "artist-album"):
        raise ValueError(f"unknown layout {layout!r}; use albums or artist-album")
    root = Path(root)
    if not root.exists():
        raise FileNotFoundError(f"{root} does not exist")
    if not root.is_dir():
        raise NotADirectoryError(f"{root} is not a folder")
    if skipped is None:
        skipped = []
    entries: list[Entry] = []
    top, bad = _subfolders(root)
    skipped.extend(bad)
    for name in top:
        inner, bad_inner = _subfolders(root / name)
        skipped.extend(bad_inner)
        if inner:
            entries.extend(Entry(source, name, album) for album in inner)
        elif bad_inner:
            continue  # an artist folder whose albums all had unlistable names
        elif layout == "albums":
            entries.append(Entry(source, "", name))
        else:
            entries.append(Entry(source, name, ""))
    return entries


def parse_entries(text: str) -> list[Entry]:
    """Parse the list file. Raises ValueError naming the 1-based line of a bad entry."""
    text = text.lstrip("﻿")
    entries: list[Entry] = []
    for number, line in enumerate(re.split(r"\r\n|\n|\r", text), start=1):
        if not line.strip() or line.strip().startswith("#"):
            continue
        cols = line.split("\t")
        if len(cols) != 3:
            raise ValueError(
                f"line {number}: expected 3 tab-separated columns "
                f"(source, artist, album), found {len(cols)}"
            )
        source, artist, album = (c.strip() for c in cols)
        if not source:
            raise ValueError(f"line {number}: the source is blank")
        if not artist and not album:
            raise ValueError(f"line {number}: both artist and album are blank")
        entries.append(Entry(source, artist, album))
    return entries


def normalise(text: str) -> str:
    """Fold case, accents, quotes, punctuation and disc markers so names compare equal."""
    text = unicodedata.normalize("NFKD", text.lower()).replace("&", " and ")
    text = "".join(_FOLD.get(c, _QUOTES.get(c, c)) for c in text if not unicodedata.combining(c))
    text = "".join(c if c.isalnum() else " " for c in text)
    text = _DISC.sub(" ", text)
    text = " ".join(text.split())
    if text.startswith("the "):
        text = text[4:].strip()
    return text


def _ratio(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio()


_NO, _LOOSE, _EXACT = 0, 1, 2


def _word_run(short: str, long_: str) -> bool:
    """True if the words of `short` appear as one unbroken run of the words of `long_`."""
    s, l = short.split(), long_.split()
    return any(l[i:i + len(s)] == s for i in range(len(l) - len(s) + 1))


def _artist_match(wanted: str, found: str) -> int:
    """_EXACT if the normalised names are equal, _LOOSE if they agree by a whole-word run or
    a close spelling, _NO otherwise."""
    if not wanted or not found:
        return _NO
    if wanted == found:
        return _EXACT
    short, long_ = sorted((wanted, found), key=len)
    if len(short) >= MIN_CONTAINED and _word_run(short, long_):
        return _LOOSE
    if (min(len(wanted), len(found)) >= MIN_RATIO_LEN
            and _ratio(wanted, found) >= ARTIST_RATIO):
        return _LOOSE
    return _NO


def _artist_agrees(wanted: str, found: str) -> bool:
    return _artist_match(wanted, found) != _NO


def _numbering(title: str) -> Counter:
    """The digit and roman-numeral words of a normalised title ("vol 1", "hits ii")."""
    return Counter(w for w in title.split() if w.isdigit() or w in _ROMAN)


def _fuzzy_titles(album: str, titles) -> list[str]:
    """Album titles close enough to `album` to count as the same album.

    Short titles match exactly or not at all, and the numbering must agree, so "Vol 1" never
    matches "Vol 2" and "Greatest Hits II" never matches "Greatest Hits".
    """
    if len(album) < MIN_FUZZY_LEN:
        return []
    wanted = _numbering(album)
    matcher = SequenceMatcher()
    matcher.set_seq2(album)  # the expensive per-sequence analysis is done once
    close = []
    for title in titles:
        if title == album:
            continue
        matcher.set_seq1(title)
        if (matcher.real_quick_ratio() >= ALBUM_RATIO
                and matcher.quick_ratio() >= ALBUM_RATIO
                and matcher.ratio() >= ALBUM_RATIO
                and _numbering(title) == wanted):
            close.append(title)
    return close


@dataclass
class _Song:
    song_id: int
    artist: str
    album_artist: str
    album: str
    artist_raw: str
    album_artist_raw: str

    @property
    def credited(self) -> str:
        """The artist the song is filed under: its album artist, else its artist."""
        return self.album_artist_raw or self.artist_raw


def _build_index(conn: sqlite3.Connection) -> list[_Song]:
    rows = conn.execute("SELECT song_id, artist, album_artist, album FROM songs ORDER BY song_id")
    return [
        _Song(song_id, normalise(artist or ""), normalise(album_artist or ""),
              normalise(album or ""), artist or "", album_artist or "")
        for song_id, artist, album_artist, album in rows
    ]


def _entry_artist(entry: Entry) -> str:
    n = normalise(entry.artist)
    return "" if n in _PLACEHOLDER_ARTISTS else n


def _entry_album(entry: Entry) -> str:
    n = normalise(entry.album)
    return "" if n in _PLACEHOLDER_ALBUMS else n


def _match_one(
    entry: Entry, by_artist: dict[str, list[_Song]], albums: dict[str, list[_Song]]
) -> MatchResult:
    artist = _entry_artist(entry)
    album = _entry_album(entry)

    def result(status: str, found: list[_Song], note: str, approximate: bool = False) -> MatchResult:
        ids = sorted({s.song_id for s in found})
        distinct: dict[str, str] = {}
        for s in found:
            if s.credited:
                distinct.setdefault(normalise(s.credited), s.credited)
        return MatchResult(entry, status, ids, note, approximate, sorted(distinct.values()))

    if not artist and not album:
        return result("unmatched", [], "no usable artist or album")

    if not album:
        found = by_artist.get(artist, [])
        if found:
            return result("matched", found, "")
        return result("unmatched", [], "no songs by this artist")

    def stages():
        exact = albums.get(album, [])
        if exact:
            yield exact, False
        # the fuzzy scan runs only if the exact stage found nothing or was rejected
        yield [s for t in _fuzzy_titles(album, albums) for s in albums[t]], True

    rejected: list[_Song] = []
    for candidates, fuzzy in stages():
        if not candidates:
            continue
        if not artist:
            return result("matched", candidates, "", fuzzy)
        agreeing = []
        loose = False
        for s in candidates:
            level = max(_artist_match(artist, s.artist), _artist_match(artist, s.album_artist))
            if level != _NO:
                agreeing.append(s)
                loose = loose or level == _LOOSE
        if agreeing:
            return result("matched", agreeing, "", fuzzy or loose)
        if not rejected:
            rejected = candidates

    if rejected:
        names = sorted({(s.album_artist_raw or s.artist_raw) for s in rejected} - {""})
        under = ", ".join(names) if names else "an unknown artist"
        return result("rejected", [], f"album found under {under}")
    return result("unmatched", [], "no album with this title")


def match_entries(conn: sqlite3.Connection, entries: list[Entry]) -> list[MatchResult]:
    songs = _build_index(conn)
    albums: dict[str, list[_Song]] = {}
    for s in songs:
        if s.album:
            albums.setdefault(s.album, []).append(s)
    by_artist: dict[str, list[_Song]] = {}
    for s in songs:
        for key in {s.artist, s.album_artist} - {""}:
            by_artist.setdefault(key, []).append(s)
    return [_match_one(e, by_artist, albums) for e in entries]


def import_entries(
    conn: sqlite3.Connection, entries: list[Entry], *, dry_run: bool = False
) -> ImportReport:
    """Match the entries and replace each named source's rows, in one transaction."""
    results = match_entries(conn, entries)
    sources = list(dict.fromkeys(e.source for e in entries))
    pairs = {(sid, r.entry.source) for r in results if r.status == "matched" for sid in r.song_ids}
    previous = {
        source: conn.execute(
            "SELECT COUNT(DISTINCT song_id) FROM favourites WHERE source = ?", (source,)
        ).fetchone()[0]
        for source in sources
    }
    per_source = {source: sum(1 for _, src in pairs if src == source) for source in sources}
    if not dry_run:
        with conn:
            for source in sources:
                conn.execute("DELETE FROM favourites WHERE source = ?", (source,))
            conn.executemany(
                "INSERT INTO favourites (song_id, source) VALUES (?, ?)", sorted(pairs)
            )
    return ImportReport(results, sources, len({sid for sid, _ in pairs}), per_source, previous,
                        dry_run)


def favourite_song_ids(conn: sqlite3.Connection) -> list[int]:
    return [r[0] for r in conn.execute("SELECT DISTINCT song_id FROM favourites ORDER BY song_id")]


def format_report(report: ImportReport) -> str:
    lines = [
        f"{len(report.results)} entries: {report.matched} matched, {report.unmatched} unmatched, "
        f"{report.rejected} rejected, {report.songs} songs"
    ]
    for r in report.results:
        e = r.entry
        if r.status != "matched":
            lines.append(f"{e.source}\t{e.artist}\t{e.album}\t{r.status}: {r.note}")
        elif r.approximate or (e.album and len(r.artists) > 1):
            # an artist-only entry is matched by name, so it is never reported as spanning artists
            listed = ", ".join(r.artists[:MAX_LISTED_ARTISTS])
            if len(r.artists) > MAX_LISTED_ARTISTS:
                listed += f" and {len(r.artists) - MAX_LISTED_ARTISTS} more"
            lines.append(
                f"approximate: {e.source} | {e.artist} | {e.album}: "
                f"{len(r.song_ids)} songs under {len(r.artists)} artists: {listed}"
            )
    return "\n".join(lines)


def format_source_lines(report: ImportReport) -> list[str]:
    """One line per source: how many songs it now holds (or would), and how many it held."""
    verb = "would be" if report.dry_run else "now"
    return [
        f"source {source}: {report.per_source.get(source, 0)} songs {verb} favourites "
        f"(was {report.previous.get(source, 0)})"
        for source in report.sources
    ]
