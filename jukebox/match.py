"""Match a song to photos: rank the photo source's nearest hits for a song.

A pure function module: no web, no database, no network. The caller supplies a
PhotoSource, so tests use FakePhotoSource and the service layer uses the real one.
"""

import math
import random
import re
import unicodedata
from functools import lru_cache
from dataclasses import dataclass, fields
from typing import TYPE_CHECKING

from jukebox.llm import validate_vector
from jukebox.photos import PhotoHit, PhotoSource

if TYPE_CHECKING:  # annotations only: keeps the store (and sqlite3) out of this module
    from jukebox.store import SongTags

# Heuristic, not a fact: a song dated after 1990 on an album like "70's Hits"
# or "Gold" is probably a compilation, so the song's year says nothing about
# the era it evokes and the era bonus is switched off. It will misfire on the
# odd genuine album with such a title; that only costs a small score bonus.
COMPILATION_ALBUM = re.compile(r"\b(hits|best of|gold|collection|\d0'?s)\b", re.IGNORECASE)
COMPILATION_AFTER_YEAR = 1990
ERA_SPAN_YEARS = 30
MAX_REASON_WORDS = 5
FALLBACK_REASON = "similar mood"
MIN_REASON_WORD_LENGTH = 3
POOL_FACTOR = 4  # candidates requested per match returned
MAX_POOL = 2000  # most candidates ever requested from the photo source
DEFAULT_K = 24  # photos in a pick


@dataclass(frozen=True)
class Weights:
    similarity: float = 1.0
    era: float = 0.15
    drift: float = 0.05
    liked: float = 1.0  # added to a photo the viewer gave a thumbs up for this song

    @classmethod
    def from_dict(cls, d: dict) -> "Weights":
        """Build weights from a (possibly partial) dict; missing keys keep their defaults."""
        if not isinstance(d, dict):
            raise ValueError("weights must be a dict")
        known = {f.name for f in fields(cls)}
        for key, value in d.items():
            if key not in known:
                raise ValueError(f"unknown weight: {key!r}")
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value < 0):
                raise ValueError(f"weight {key!r} must be a non-negative number")
        return cls(**{key: float(value) for key, value in d.items()})


@dataclass
class Match:
    photo: PhotoHit
    score: float  # the final number the matches were sorted by
    reason: list[str]
    confidence: str  # "high" or "low"


def _photo_year(photo: PhotoHit) -> int | None:
    if photo.taken_at and re.match(r"\d{4}", photo.taken_at):
        return int(photo.taken_at[:4])
    return None


def _era_applies(song_year: int | None, album: str | None) -> bool:
    if song_year is None:
        return False
    is_compilation = (
        song_year > COMPILATION_AFTER_YEAR
        and album is not None
        and COMPILATION_ALBUM.search(album) is not None
    )
    return not is_compilation


def _song_words(tags: "SongTags") -> list[str]:
    """Imagery then themes, lowercase, deduplicated, original order kept."""
    seen: dict[str, None] = {}
    for tag in [*tags.imagery, *tags.themes]:
        word = tag.strip().lower()
        if word:
            seen.setdefault(word, None)
    return list(seen)


# Function words and generic filler that never make a useful reason on their own.
STOP_WORDS = frozenset("""
a an the and or but nor so yet of in on at to by for from with without into onto over under
through about above below between among during before after up down out off near
is are was were be been being am do does did has have had it its this that these those
i me my we our us you your he him his she her they them their who whom what which when where
how why not no all any some each every more most other such than too very can will just
there here as if then also
thing things something anything everything someone anyone everyone stuff kind lot
""".split())

_WORD = re.compile(r"\w+")
_SIBILANT_ENDINGS = ("ss", "us", "is", "x", "z", "ch", "sh")
_NO_PLURAL_ENDINGS = ("ss", "us", "is")


def _tokens(text: str) -> list[str]:
    return _WORD.findall(text.lower())


def _plain(word: str) -> str:
    """Lowercase with accents removed, so "Cafe" and "caf\u00e9" compare equal."""
    decomposed = unicodedata.normalize("NFKD", word.casefold())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


@lru_cache(maxsize=8192)
def _variants(word: str) -> frozenset[str]:
    """The word and its possible singular forms ("glasses" gives glasses and glass).

    Words ending in ss, us or is ("glass", "bus", "iris") and words of three
    letters or fewer are left whole. Both sides of a comparison are expanded, so
    "movie" meets "movies" and "story" meets "stories".
    """
    forms = {word}
    if len(word) <= 3 or word.endswith(_NO_PLURAL_ENDINGS):
        return frozenset(forms)
    if word.endswith("ies") and len(word) > 4:
        forms.add(word[:-3] + "y")
    if word.endswith("es") and word[:-2].endswith(_SIBILANT_ENDINGS):
        forms.add(word[:-2])
    if word.endswith("s"):
        forms.add(word[:-1])
    return frozenset(forms)


def _reason(words: list[str], photo: PhotoHit) -> list[str]:
    """Song tags (or the significant words of them) that the photo's text also holds."""
    if not words:
        return [FALLBACK_REASON]
    # One pass over the photo text per call. Each photo tag and the description are
    # separate segments, so a multi-word tag cannot match across two of them.
    segments = [" ".join(_plain(t) for t in _tokens(s)) for s in (*photo.tags, photo.description)]
    haystack = " " + " | ".join(segments) + " "
    raw_words = {token for segment in segments for token in segment.split()}
    photo_words: set[str] = set()  # the photo's words plus their singular forms
    for token in raw_words:
        photo_words |= _variants(token)

    found: dict[str, None] = {}
    for tag in words:
        tag_tokens = _tokens(tag)
        if not tag_tokens:
            continue
        phrase = " ".join(_plain(t) for t in tag_tokens)
        if f" {phrase} " in haystack:  # the whole tag is in the photo text
            found.setdefault(tag)
            continue
        for token in tag_tokens:
            if len(token) < MIN_REASON_WORD_LENGTH or token in STOP_WORDS:
                continue
            forms = [token, *sorted(_variants(token) - {token})]
            # Report the form the photo itself uses ("blankets" -> "blanket"), else the tag's.
            shown = next((f for f in forms if _plain(f) in raw_words), None)
            if shown is not None:
                found.setdefault(shown)
            elif any(_plain(f) in photo_words for f in forms):
                found.setdefault(token)
    return list(found)[:MAX_REASON_WORDS] or [FALLBACK_REASON]


def match_song(
    song_vector: list[float],
    tags: "SongTags",
    song_year: int | None,
    source: PhotoSource,
    *,
    album: str | None = None,
    weights: Weights = Weights(),
    k: int = DEFAULT_K,
    rng: random.Random | None = None,
    low_similarity: float = 0.5,
    skip: frozenset[str] = frozenset(),
    prefer: frozenset[str] = frozenset(),
) -> list[Match]:
    """Return up to k photos for a song, best score first; [] if the source has none.

    score = weights.similarity * similarity
          + weights.era * max(0, 1 - |photo_year - song_year| / 30)
          + weights.drift * rng.random()   (one draw per candidate, in candidate order)
          + weights.liked                  (only for a photo id in `prefer`)

    `skip` holds photo ids that must never be returned (hidden, thumbed down, or
    already shown). The source is asked for k * POOL_FACTOR + len(skip) candidates
    (at most MAX_POOL) so skipping some still leaves enough, and skipped ones are
    dropped before anything else: they take no drift draw and no part in the
    confidence. `prefer` holds photo ids the viewer liked; the default `liked`
    weight lifts them above every unliked candidate.

    The source returns one hit per text chunk, so after the skip filter only the
    best-similarity hit of each photo_id is kept (a tie keeps the earlier one), and
    each photo is returned at most once.

    The era bonus is 0 when song_year is None, when the photo has no usable
    year, or for a probable compilation (see COMPILATION_ALBUM).

    `confidence` is song-level: "low" when the best candidate's similarity
    (before bonuses) is under `low_similarity`, or when tags.tier is 3 or None;
    otherwise "high". Every returned match carries the same value, because it
    describes the quality of the song's tags plus the strength of the best hit,
    not each photo.

    Raises ValueError for a bad k and UnusableReply for a bad song vector (the
    source is not called). PhotoSourceUnavailable from the source propagates.
    """
    if isinstance(k, bool) or not isinstance(k, int) or k < 1:
        raise ValueError("k must be a positive integer")
    vector = validate_vector(song_vector)
    rng = rng or random.Random()

    candidates = source.nearest(vector, min(k * POOL_FACTOR + len(skip), MAX_POOL))
    if skip:
        candidates = [c for c in candidates if c.photo_id not in skip]
    # One hit per photo: the source returns one hit per text chunk, so a photo with a
    # long text can appear twice. Keep its best hit (a tie keeps the earlier one) in
    # the position that hit already had, so the drift draws stay in candidate order.
    best: dict[str, int] = {}
    for i, c in enumerate(candidates):
        j = best.get(c.photo_id)
        if j is None or c.similarity > candidates[j].similarity:
            best[c.photo_id] = i
    candidates = [c for i, c in enumerate(candidates) if best[c.photo_id] == i]
    if not candidates:
        return []

    use_era = _era_applies(song_year, album)
    words = _song_words(tags)
    low = (
        max(c.similarity for c in candidates) < low_similarity
        or tags.tier is None
        or tags.tier == 3
    )
    confidence = "low" if low else "high"

    matches = []
    for photo in candidates:  # candidate order matters: one drift draw each
        score = weights.similarity * photo.similarity
        photo_year = _photo_year(photo)
        if use_era and photo_year is not None:
            score += weights.era * max(0.0, 1 - abs(photo_year - song_year) / ERA_SPAN_YEARS)
        score += weights.drift * rng.random()
        if photo.photo_id in prefer:
            score += weights.liked
        matches.append(Match(photo, score, _reason(words, photo), confidence))
    matches.sort(key=lambda m: m.score, reverse=True)  # stable
    return matches[:k]
