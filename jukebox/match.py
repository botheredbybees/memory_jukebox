"""Match a song to photos: rank the photo source's nearest hits for a song.

A pure function module: no web, no database, no network. The caller supplies a
PhotoSource, so tests use FakePhotoSource and the service layer uses the real one.
"""

import math
import random
import re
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
POOL_FACTOR = 4  # candidates requested per match returned


@dataclass(frozen=True)
class Weights:
    similarity: float = 1.0
    era: float = 0.15
    drift: float = 0.05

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


def _reason(words: list[str], photo: PhotoHit) -> list[str]:
    # Newline between entries, so a multi-word tag cannot match across two tags.
    text = "\n".join([*photo.tags, photo.description]).lower()
    found = [w for w in words if re.search(rf"(?<!\w){re.escape(w)}(?!\w)", text)]
    return found[:MAX_REASON_WORDS] or [FALLBACK_REASON]


def match_song(
    song_vector: list[float],
    tags: "SongTags",
    song_year: int | None,
    source: PhotoSource,
    *,
    album: str | None = None,
    weights: Weights = Weights(),
    k: int = 12,
    rng: random.Random | None = None,
    low_similarity: float = 0.5,
) -> list[Match]:
    """Return up to k photos for a song, best score first; [] if the source has none.

    score = weights.similarity * similarity
          + weights.era * max(0, 1 - |photo_year - song_year| / 30)
          + weights.drift * rng.random()   (one draw per candidate, in candidate order)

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

    candidates = source.nearest(vector, k * POOL_FACTOR)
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
        matches.append(Match(photo, score, _reason(words, photo), confidence))
    matches.sort(key=lambda m: m.score, reverse=True)  # stable
    return matches[:k]
