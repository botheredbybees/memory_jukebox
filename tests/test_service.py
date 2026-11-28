"""Tests for the service layer. All data is invented; models and photos are fakes."""

import random
import re
import sqlite3

import pytest

from jukebox.llm import ModelUnavailable, UnusableReply
from jukebox.match import Weights
from jukebox.photos import FakePhotoSource, PhotoHit, PhotoSourceUnavailable
from jukebox.service import (
    EVENTS,
    EMBED_DOWN_NOTE,
    EMBED_MODEL_CHANGED_NOTE,
    NO_MATCHES_NOTE,
    NO_MORE_NOTE,
    PHOTO_DOWN_NOTE,
    TAGS_APPROXIMATE_NOTE,
    PickResult,
    UnknownSong,
    feedback_for_song,
    list_favourites,
    pick_song,
    record_event,
    search_songs,
)
from jukebox.store import blob_to_vector, tags_for, vector_to_blob


class FakeGen:
    """Stands in for GenerateClient."""

    model = "fake-gen"

    def __init__(self, down=False, unusable=False):
        self.down = down
        self.unusable = unusable
        self.prompts = []

    def generate_json(self, prompt):
        self.prompts.append(prompt)
        if self.down:
            raise ModelUnavailable("down")
        if self.unusable:
            raise UnusableReply("no tags")
        return {"imagery": ["harbour", "lamp"], "themes": ["longing"]}


class FakeEmb:
    """Stands in for EmbedClient."""

    model = "fake-embed"

    def __init__(self, down=False, unusable=False):
        self.down = down
        self.unusable = unusable
        self.texts = []

    def embed(self, text):
        self.texts.append(text)
        if self.down:
            raise ModelUnavailable("down")
        if self.unusable:
            raise UnusableReply("no embedding")
        return [0.1, 0.2, 0.3, 0.4]


class RecordingSource:
    """A photo source that records the requested candidate count."""

    def __init__(self, hits):
        self.inner = FakePhotoSource(hits)
        self.requested = []

    def nearest(self, vector, k):
        self.requested.append(k)
        return self.inner.nearest(vector, k)


class RaisingSource:
    def __init__(self, exc):
        self.exc = exc

    def nearest(self, vector, k):
        raise self.exc


def hit(pid, sim=0.9, year=None, tags=("harbour",), desc=""):
    return PhotoHit(
        photo_id=pid,
        rel_path=f"{pid}.jpg",
        taken_at=None if year is None else f"{year}-06-15T10:00:00",
        description=desc,
        tags=list(tags),
        similarity=sim,
    )


def photos(n=3):
    return FakePhotoSource([hit(f"p{i}", sim=0.9 - i * 0.1) for i in range(n)])


def pick(store, song_id=1, **kw):
    kw.setdefault("gen", FakeGen())
    kw.setdefault("emb", FakeEmb())
    kw.setdefault("source", photos())
    return pick_song(store, song_id, **kw)


def count(store, table):
    return store.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


# ---- record_event ----------------------------------------------------------

def test_record_event_rejects_unknown_event(store):
    with pytest.raises(ValueError):
        record_event(store, 1, "explode")
    assert count(store, "listen_log") == 0


def test_record_event_rejects_unknown_song(store):
    with pytest.raises(ValueError):
        record_event(store, 999, "play")
    assert count(store, "listen_log") == 0


def test_events_are_the_agreed_set():
    assert EVENTS == ("play", "star", "skip", "thumb_up", "thumb_down", "hide", "unhide")


def test_record_event_accepts_hide_and_unhide(store):
    record_event(store, 1, "hide", photo_id="p1")
    record_event(store, 1, "unhide", photo_id="p1")
    rows = store.execute("SELECT song_id, event, photo_id FROM listen_log ORDER BY id").fetchall()
    assert rows == [(1, "hide", "p1"), (1, "unhide", "p1")]


def test_record_event_stores_row_with_iso_timestamp(store):
    record_event(store, 1, "thumb_up", photo_id=42)
    record_event(store, 2, "play")
    rows = store.execute(
        "SELECT at, song_id, event, photo_id FROM listen_log ORDER BY id"
    ).fetchall()
    assert [(r[1], r[2], r[3]) for r in rows] == [(1, "thumb_up", "42"), (2, "play", None)]
    from datetime import datetime
    stamp = datetime.fromisoformat(rows[0][0])
    assert stamp.utcoffset().total_seconds() == 0


def test_record_event_is_committed(store, tmp_path):
    record_event(store, 1, "star")
    other = sqlite3.connect(tmp_path / "music.db")
    try:
        assert other.execute("SELECT COUNT(*) FROM listen_log").fetchone()[0] == 1
    finally:
        other.close()


# ---- feedback_for_song -----------------------------------------------------

def test_feedback_with_no_events_is_empty(store):
    assert feedback_for_song(store, 1) == (set(), set())
    # Events that say nothing about a photo change nothing either.
    record_event(store, 1, "play")
    record_event(store, 1, "star")
    record_event(store, 1, "skip")
    record_event(store, 1, "thumb_up")  # no photo id
    record_event(store, 1, "hide")  # no photo id
    assert feedback_for_song(store, 1) == (set(), set())


def test_hide_is_global_and_latest_event_wins(store):
    record_event(store, 1, "hide", "p1")
    record_event(store, 1, "hide", "p2")
    # Hidden under song 1, so skipped for every song.
    assert feedback_for_song(store, 1)[0] == {"p1", "p2"}
    assert feedback_for_song(store, 2)[0] == {"p1", "p2"}
    assert feedback_for_song(store, 3)[0] == {"p1", "p2"}

    # An unhide, logged under another song, puts that one photo back for every song.
    record_event(store, 2, "unhide", "p1")
    assert feedback_for_song(store, 1)[0] == {"p2"}
    assert feedback_for_song(store, 2)[0] == {"p2"}
    assert feedback_for_song(store, 3)[0] == {"p2"}

    # A later hide excludes it again, and a second unhide in the other order does not stick.
    record_event(store, 3, "hide", "p1")
    assert feedback_for_song(store, 2)[0] == {"p1", "p2"}
    record_event(store, 1, "unhide", "p2")
    record_event(store, 1, "hide", "p2")
    record_event(store, 1, "unhide", "p2")
    assert feedback_for_song(store, 4)[0] == {"p1"}
    assert feedback_for_song(store, 1)[1] == set()  # a hide is not a preference


def test_thumb_down_is_per_song_and_latest_vote_wins(store):
    record_event(store, 1, "thumb_down", "p1")
    assert feedback_for_song(store, 1) == ({"p1"}, set())
    assert feedback_for_song(store, 2) == (set(), set())  # another song is not affected

    record_event(store, 1, "thumb_up", "p1")  # changed their mind
    assert feedback_for_song(store, 1) == (set(), {"p1"})

    record_event(store, 1, "thumb_down", "p1")  # and back again
    assert feedback_for_song(store, 1) == ({"p1"}, set())

    # A vote on another song, even a later one, does not touch song 1's vote.
    record_event(store, 2, "thumb_up", "p1")
    assert feedback_for_song(store, 1) == ({"p1"}, set())
    assert feedback_for_song(store, 2) == (set(), {"p1"})


def test_thumb_up_marks_liked_and_a_later_down_removes_it(store):
    record_event(store, 1, "thumb_up", "p1")
    record_event(store, 1, "thumb_up", "p2")
    assert feedback_for_song(store, 1) == (set(), {"p1", "p2"})
    assert feedback_for_song(store, 2) == (set(), set())

    record_event(store, 1, "thumb_down", "p1")
    skip, prefer = feedback_for_song(store, 1)
    assert prefer == {"p2"}
    assert skip == {"p1"}  # down means skipped for this song, not merely unliked


def test_hide_beats_a_thumb_up_and_votes_survive_an_unhide(store):
    record_event(store, 1, "thumb_up", "p1")
    record_event(store, 1, "hide", "p1")
    assert "p1" in feedback_for_song(store, 1)[0]  # hidden wins over liked
    record_event(store, 1, "unhide", "p1")
    assert feedback_for_song(store, 1) == (set(), {"p1"})  # the like was never undone


def test_feedback_reads_photo_ids_as_strings_and_ignores_other_events(store):
    record_event(store, 1, "hide", 42)  # record_event stores str(photo_id)
    record_event(store, 1, "play", "p9")
    record_event(store, 1, "skip", "p8")
    record_event(store, 1, "star", "p7")
    assert feedback_for_song(store, 2) == ({"42"}, set())


def test_feedback_is_one_query_however_many_photos(store):
    for i in range(50):
        record_event(store, 1, "hide", f"h{i}")
        record_event(store, 1, "thumb_down", f"d{i}")
        record_event(store, 1, "thumb_up", f"u{i}")
    seen = []
    store.set_trace_callback(seen.append)
    try:
        skip, prefer = feedback_for_song(store, 1)
    finally:
        store.set_trace_callback(None)
    assert len(skip) == 100 and len(prefer) == 50
    assert len([sql for sql in seen if "listen_log" in sql]) == 1


# ---- search_songs ----------------------------------------------------------

def test_search_songs_matches_artist_case_insensitively(store):
    found = search_songs(store, "hOLLOW")
    assert {r["song_id"] for r in found} == {2, 4}
    assert set(found[0]) == {"song_id", "title", "artist", "album", "release_year", "has_lyrics",
                             "favourite"}


def test_search_songs_matches_title_and_album(store):
    assert [r["song_id"] for r in search_songs(store, "harbour")] == [1]
    assert [r["song_id"] for r in search_songs(store, "compilation")] == [5]


def test_search_empty_or_whitespace_returns_nothing(store):
    assert search_songs(store, "") == []
    assert search_songs(store, "   \t") == []


def test_search_like_characters_match_literally(store):
    store.executemany(
        "INSERT INTO songs (song_id, title, artist) VALUES (?, ?, ?)",
        [
            (10, "50% Off", "A"),
            (11, "500 Miles", "A"),
            (12, "a_b", "A"),
            (13, "axb", "A"),
            (14, "back\\slash", "A"),
            (15, "back slash", "A"),
            (16, "Don't Stop", "A"),
        ],
    )
    store.commit()
    ids = lambda q: [r["song_id"] for r in search_songs(store, q)]
    assert ids("50%") == [10]
    assert ids("%") == [10]
    assert ids("a_b") == [12]
    assert ids("_") == [12]
    assert ids("\\") == [14]
    assert ids("k\\s") == [14]
    assert ids("Don't") == [16]


def test_search_limit_is_clamped_and_validated(store):
    store.executemany(
        "INSERT INTO songs (song_id, title, artist) VALUES (?, ?, 'Many')",
        [(100 + i, f"Song {i:03d}") for i in range(130)],
    )
    store.commit()
    assert len(search_songs(store, "Many", limit=5)) == 5
    assert len(search_songs(store, "Many", limit=0)) == 1
    assert len(search_songs(store, "Many", limit=-7)) == 1
    assert len(search_songs(store, "Many", limit=10_000)) == 100
    assert len(search_songs(store, "Many")) == 20
    for bad in ("5", 2.5, None, True):
        with pytest.raises(ValueError):
            search_songs(store, "Many", limit=bad)


def test_search_orders_starred_first(store):
    # Without stars: artist then title. Hollow Pines songs 2 and 4 share an artist.
    plain = [r["song_id"] for r in search_songs(store, "e")]
    assert plain == sorted(
        plain,
        key=lambda i: tuple(store.execute(
            "SELECT artist, title FROM songs WHERE song_id = ?", (i,)).fetchone()),
    )
    record_event(store, 5, "star")
    record_event(store, 4, "star")
    record_event(store, 5, "skip")  # not a star: does not change the order
    ordered = [r["song_id"] for r in search_songs(store, "e")]
    assert ordered[:2] == [4, 5]  # most recently starred first
    assert ordered[2:] == [i for i in plain if i not in (4, 5)]
    record_event(store, 5, "star")  # starred again, now the most recent
    assert [r["song_id"] for r in search_songs(store, "e")][:2] == [5, 4]


def traced_search(store, q, limit):
    """Run search_songs and return (results, the SELECT statements it executed)."""
    statements = []
    store.set_trace_callback(statements.append)
    try:
        found = search_songs(store, q, limit=limit)
    finally:
        store.set_trace_callback(None)
    return found, [t for t in statements if t.lstrip().upper().startswith("SELECT")]


def add_many(store, n=50):
    store.executemany(
        "INSERT INTO songs (song_id, title, artist, lyrics) VALUES (?, ?, 'Many', 'a lyric line')",
        [(100 + i, f"Song {i:03d}") for i in range(n)],
    )
    store.commit()


def test_search_runs_two_statements_whatever_the_match_count(store):
    add_many(store, 50)
    record_event(store, 110, "star")
    for limit in (5, 100):
        found, selects = traced_search(store, "Many", limit)
        assert len(found) == min(limit, 50)
        assert len(selects) == 2


def test_search_first_statement_does_not_read_lyrics(store):
    add_many(store, 50)
    _, selects = traced_search(store, "Many", 5)
    assert "lyrics" not in selects[0].lower()
    assert "lyrics" in selects[1].lower()
    # no correlated MAX(...) subquery per row: the star lookup is a derived table
    assert "(select max" not in selects[0].lower()


def test_search_fetches_lyrics_only_for_the_returned_songs(store):
    add_many(store, 50)
    found, selects = traced_search(store, "Many", 5)
    assert len(found) == 5
    second = selects[1]
    in_list = second[second.upper().index(" IN ("):]
    if "?" in in_list:  # the driver did not expand the parameters
        assert in_list.count("?") == len(found)
    else:
        ids = [int(n) for n in re.findall(r"\d+", in_list)]
        assert sorted(ids) == sorted(r["song_id"] for r in found)
    assert all(r["has_lyrics"] for r in found)


def test_search_with_no_match_runs_one_statement(store):
    _, selects = traced_search(store, "zzzz-no-such", 5)
    assert len(selects) == 1


def test_search_has_lyrics_only_for_real_lines(store):
    store.execute(
        "UPDATE songs SET lyrics = '[00:01.00]\n[00:05.50]' WHERE song_id = 2"
    )
    store.execute(
        "UPDATE songs SET lyrics = '[00:01.00]First line\n[00:05.50]' WHERE song_id = 5"
    )
    store.commit()
    flags = {r["song_id"]: r["has_lyrics"] for r in search_songs(store, "e", limit=100)}
    assert flags == {1: True, 2: False, 3: False, 4: False, 5: True}
    assert all(isinstance(v, bool) for v in flags.values())


# ---- favourites ------------------------------------------------------------

SONG_KEYS = {"song_id", "title", "artist", "album", "release_year", "has_lyrics", "favourite"}


def add_favourites(store, *pairs):
    store.executemany("INSERT INTO favourites (song_id, source) VALUES (?, ?)", pairs)
    store.commit()


def add_album_songs(store):
    """Songs 20 to 24: one artist, two albums, a track order that differs from title order."""
    store.executemany(
        "INSERT INTO songs (song_id, title, artist, album, track_position, lyrics) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        [
            (20, "zebra walk", "Fern Quay", "Beta", 1, "a line"),
            (21, "Apple Row", "Fern Quay", "Beta", 2, None),
            (22, "Mid Tide", "fern quay", "alpha", 5, None),
            (23, "Early Bird", "Fern Quay", "alpha", 3, None),
            (24, "Tie One", "Fern Quay", "alpha", 3, None),
        ],
    )
    store.commit()


def test_search_flags_favourites_and_orders_them_after_starred(store):
    add_favourites(store, (2, "list"), (2, "folder"), (5, "list"))  # song 2 is in two sources
    found = search_songs(store, "e")
    assert [r["song_id"] for r in found].count(2) == 1  # not duplicated by the join
    assert {r["song_id"]: r["favourite"] for r in found} == {
        1: False, 2: True, 3: False, 4: False, 5: True}
    assert all(isinstance(r["favourite"], bool) for r in found)
    assert all(set(r) == SONG_KEYS for r in found)
    # no star: favourites first (artist order inside), then the rest
    assert [r["song_id"] for r in found] == [2, 5, 4, 1, 3]
    record_event(store, 3, "star")  # a star outranks a favourite
    assert [r["song_id"] for r in search_songs(store, "e")][:3] == [3, 2, 5]


def test_search_with_favourites_still_runs_two_statements(store):
    add_many(store, 50)
    add_favourites(store, (110, "a"), (110, "b"), (111, "a"))
    found, selects = traced_search(store, "Many", 100)
    assert len(found) == 50
    assert len(selects) == 2
    assert [r["song_id"] for r in found][:2] == [110, 111]


def test_list_favourites_orders_and_pages(store):
    add_album_songs(store)
    add_favourites(store, *[(i, "list") for i in (20, 21, 22, 23, 24)], (21, "folder"))
    out = list_favourites(store)
    # artist NOCASE (all equal), album NOCASE alpha < Beta, track_position, title, song_id
    assert [s["song_id"] for s in out["songs"]] == [23, 24, 22, 20, 21]
    assert out["total"] == 5
    assert all(set(s) == SONG_KEYS and s["favourite"] is True for s in out["songs"])
    assert out["songs"][3]["has_lyrics"] is True
    assert out["songs"][0]["has_lyrics"] is False
    first = list_favourites(store, limit=2)
    second = list_favourites(store, limit=2, offset=2)
    third = list_favourites(store, limit=2, offset=4)
    assert [s["song_id"] for s in first["songs"] + second["songs"] + third["songs"]] == [
        23, 24, 22, 20, 21]
    assert first["total"] == second["total"] == third["total"] == 5
    assert list_favourites(store, offset=99)["songs"] == []
    assert list_favourites(store, offset=99)["total"] == 5


def test_list_favourites_ties_break_on_song_id(store):
    store.executemany(
        "INSERT INTO songs (song_id, title, artist, album, track_position) "
        "VALUES (?, 'Same', 'Same', 'Same', 1)", [(31,), (30,), (32,)])
    store.commit()
    add_favourites(store, (31, "a"), (30, "a"), (32, "a"))
    assert [s["song_id"] for s in list_favourites(store)["songs"]] == [30, 31, 32]


def test_list_favourites_total_counts_all_matches(store):
    add_many(store, 60)
    add_favourites(store, *[(100 + i, "a") for i in range(60)], *[(100 + i, "b") for i in range(10)])
    out = list_favourites(store, q="Many", limit=10)
    assert len(out["songs"]) == 10
    assert out["total"] == 60  # a song in two sources counts once
    assert list_favourites(store, q="Song 05")["total"] == 10
    assert list_favourites(store, q="zzzz")["total"] == 0


def test_list_favourites_q_is_literal(store):
    store.executemany(
        "INSERT INTO songs (song_id, title, artist) VALUES (?, ?, 'A')",
        [(10, "50% Off"), (11, "500 Miles"), (12, "a_b"), (13, "axb")])
    store.commit()
    add_favourites(store, *[(i, "x") for i in (10, 11, 12, 13)])
    ids = lambda q: [s["song_id"] for s in list_favourites(store, q=q)["songs"]]
    assert ids("%") == [10]
    assert ids("_") == [12]
    assert list_favourites(store, q="%")["total"] == 1


def test_list_favourites_skips_songs_that_are_not_favourites(store):
    add_favourites(store, (1, "a"))
    assert [s["song_id"] for s in list_favourites(store)["songs"]] == [1]


def test_list_favourites_empty_table(store):
    assert list_favourites(store) == {"songs": [], "total": 0}
    assert list_favourites(store, q="harbour") == {"songs": [], "total": 0}


def test_list_favourites_limit_is_clamped(store):
    add_many(store, 210)
    add_favourites(store, *[(100 + i, "a") for i in range(210)])
    assert len(list_favourites(store, limit=10_000)["songs"]) == 200
    assert len(list_favourites(store, limit=0)["songs"]) == 1
    assert len(list_favourites(store, limit=-3)["songs"]) == 1
    assert len(list_favourites(store)["songs"]) == 50


def test_list_favourites_rejects_bad_limit_and_offset(store):
    for bad in ("5", 2.5, None, True):
        with pytest.raises(ValueError):
            list_favourites(store, limit=bad)
        with pytest.raises(ValueError):
            list_favourites(store, offset=bad)
    with pytest.raises(ValueError):
        list_favourites(store, offset=-1)


def test_list_favourites_huge_offset_does_not_crash(store):
    add_favourites(store, (1, "a"))
    assert list_favourites(store, offset=10 ** 30) == {"songs": [], "total": 1}
    assert list_favourites(store, offset=2 ** 63 - 1)["songs"] == []


def test_list_favourites_fetches_lyrics_only_for_the_page(store):
    add_many(store, 50)
    add_favourites(store, *[(100 + i, "a") for i in range(50)])
    statements = []
    store.set_trace_callback(statements.append)
    try:
        out = list_favourites(store, limit=5)
    finally:
        store.set_trace_callback(None)
    selects = [t for t in statements if t.lstrip().upper().startswith("SELECT")]
    assert len(out["songs"]) == 5
    assert not any("lyrics" in t.lower() for t in selects[:-1])
    assert "lyrics" in selects[-1].lower()


# ---- pick_song -------------------------------------------------------------

def test_pick_song_tags_and_embeds_on_first_pick_and_caches(store):
    gen, emb = FakeGen(), FakeEmb()
    first = pick(store, gen=gen, emb=emb)
    assert isinstance(first, PickResult)
    assert first.song == {
        "song_id": 1, "title": "Harbour Lights", "artist": "The Paper Lanterns",
        "album": "Slow Tide", "release_year": 1987,
    }
    assert first.tier == 1
    assert first.matches and first.note is None
    assert (len(gen.prompts), len(emb.texts)) == (1, 1)
    assert tags_for(store, 1).tier == 1
    row = store.execute("SELECT vector FROM song_vectors WHERE song_id = 1").fetchone()
    assert blob_to_vector(row[0]) == pytest.approx([0.1, 0.2, 0.3, 0.4])

    second = pick(store, gen=gen, emb=emb)
    assert (len(gen.prompts), len(emb.texts)) == (1, 1)  # no new calls
    assert second.matches and second.tier == 1 and second.note is None


def test_pick_song_embeds_when_tags_are_stored_but_no_vector(store):
    gen, emb = FakeGen(), FakeEmb()
    pick(store, gen=gen, emb=emb)
    store.execute("DELETE FROM song_vectors")
    store.commit()
    result = pick(store, gen=gen, emb=emb)
    assert (len(gen.prompts), len(emb.texts)) == (1, 2)
    assert result.matches
    assert count(store, "song_vectors") == 1


def test_pick_with_no_photos_reports_no_matches(store):
    result = pick(store, source=FakePhotoSource([]))
    assert result.matches == []
    assert result.note == NO_MATCHES_NOTE
    assert result.note


def test_pick_when_model_down_uses_fallback_and_low_confidence(store):
    emb = FakeEmb()
    result = pick(store, gen=FakeGen(down=True), emb=emb)
    assert result.tier == 3
    assert result.matches
    assert all(m.confidence == "low" for m in result.matches)
    assert result.note == TAGS_APPROXIMATE_NOTE
    assert count(store, "song_tags") == 0
    assert count(store, "song_vectors") == 0
    assert len(emb.texts) == 1  # the vector was computed, just not stored


def test_pick_when_tag_reply_unusable_also_falls_back(store):
    result = pick(store, gen=FakeGen(unusable=True))
    assert result.tier == 3 and result.note == TAGS_APPROXIMATE_NOTE
    assert count(store, "song_tags") == 0


def test_pick_with_stored_tags_has_no_approximate_note(store):
    pick(store)
    gen = FakeGen(down=True)
    result = pick(store, gen=gen)
    assert gen.prompts == []
    assert result.note is None


@pytest.mark.parametrize("kind", ["down", "unusable"])
def test_pick_when_embedder_down_returns_note_without_raising(store, kind):
    result = pick(store, emb=FakeEmb(**{kind: True}))
    assert result.matches == []
    assert result.note == EMBED_DOWN_NOTE
    assert count(store, "song_vectors") == 0


def test_pick_when_embedder_down_and_model_down(store):
    result = pick(store, gen=FakeGen(down=True), emb=FakeEmb(down=True))
    assert result.matches == [] and result.note == EMBED_DOWN_NOTE
    assert count(store, "song_tags") == 0


def test_pick_with_unreadable_stored_vector_reports_embedder_note(store):
    pick(store)
    store.execute("UPDATE song_vectors SET vector = ? WHERE song_id = 1", (b"abc",))
    store.commit()
    result = pick(store)
    assert result.matches == [] and result.note == EMBED_DOWN_NOTE


def test_pick_with_non_finite_stored_vector_reports_embedder_note(store):
    pick(store)
    store.execute(
        "UPDATE song_vectors SET vector = ? WHERE song_id = 1",
        (vector_to_blob([0.1, float("nan")]),),
    )
    store.commit()
    result = pick(store)
    assert result.matches == [] and result.note == EMBED_DOWN_NOTE


def test_pick_when_embedding_model_changed_returns_distinct_note(store):
    store.execute(
        "INSERT INTO song_vectors (song_id, model, dim, vector, tier, created_at) "
        "VALUES (2, 'old-model', 2, ?, 1, '2026-01-01')",
        (vector_to_blob([0.5, 0.5]),),
    )
    store.commit()
    result = pick(store)  # the fake embedder returns 4 dimensions
    assert result.matches == []
    assert result.note == EMBED_MODEL_CHANGED_NOTE
    assert result.note == EMBED_MODEL_CHANGED_NOTE
    assert "`python -m jukebox embed --reset --yes`" in result.note
    assert "then `python -m jukebox embed`" in result.note
    assert result.note != EMBED_DOWN_NOTE
    assert result.tier == 1
    assert store.execute("SELECT COUNT(*) FROM song_vectors WHERE song_id = 1").fetchone()[0] == 0


def test_pick_propagates_other_errors_from_embed_song(store, monkeypatch):
    def boom(conn, song_id, client):
        raise RuntimeError("bug")

    monkeypatch.setattr("jukebox.service.embed_song", boom)
    with pytest.raises(RuntimeError):
        pick(store)


def test_pick_when_photo_source_down_returns_photo_note(store):
    secret = "host=db.invalid password=hunter2"
    result = pick(store, source=RaisingSource(PhotoSourceUnavailable(secret)))
    assert result.matches == []
    assert result.note == PHOTO_DOWN_NOTE
    assert "invalid" not in result.note and "hunter2" not in result.note
    assert "://" not in result.note


def test_pick_propagates_programming_errors(store):
    with pytest.raises(RuntimeError):
        pick(store, source=RaisingSource(RuntimeError("bug")))


def test_pick_unknown_song_raises_unknown_song(store):
    with pytest.raises(UnknownSong, match="unknown song 999"):
        pick(store, 999)
    assert issubclass(UnknownSong, LookupError)


@pytest.mark.parametrize("exc", [KeyError("stray"), IndexError("stray"), LookupError("stray")])
def test_pick_does_not_turn_a_stray_lookup_error_into_unknown_song(store, monkeypatch, exc):
    def boom(*a, **kw):
        raise exc

    monkeypatch.setattr("jukebox.service.ensure_tags", boom)
    with pytest.raises(type(exc)) as info:
        pick(store)
    assert not isinstance(info.value, UnknownSong)


def test_pick_replaces_a_vector_made_by_another_model_of_the_same_size(store):
    pick(store)
    store.execute("UPDATE song_vectors SET model = 'older-embed', vector = ? WHERE song_id = 1",
                  (vector_to_blob([9.0, 9.0, 9.0, 9.0]),))
    store.commit()
    emb = FakeEmb()
    result = pick(store, emb=emb)
    assert len(emb.texts) == 1  # embedded again, not matched against the old space
    assert result.matches and result.note is None
    model, vector = store.execute(
        "SELECT model, vector FROM song_vectors WHERE song_id = 1").fetchone()
    assert model == "fake-embed"
    assert blob_to_vector(vector) == pytest.approx([0.1, 0.2, 0.3, 0.4])
    assert count(store, "song_vectors") == 1


def test_pick_keeps_a_vector_made_by_the_current_model(store):
    pick(store)
    emb = FakeEmb()
    pick(store, emb=emb)
    assert emb.texts == []


def test_notes_carry_no_url_host_or_driver_text():
    for note in (EMBED_DOWN_NOTE, EMBED_MODEL_CHANGED_NOTE, PHOTO_DOWN_NOTE, NO_MATCHES_NOTE,
                 NO_MORE_NOTE, TAGS_APPROXIMATE_NOTE):
        assert "://" not in note and "psycopg" not in note.lower()


def test_pick_passes_k_and_weights_to_the_matcher(store):
    source = RecordingSource([hit(f"p{i}", sim=0.5, year=1987) for i in range(10)])
    result = pick(store, source=source, k=3)
    assert source.requested == [12]  # k * 4
    assert len(result.matches) == 3

    # Era weight 0 vs a heavy era weight: same photo, different score.
    src = FakePhotoSource([hit("a", sim=0.5, year=1987)])
    no_era = pick(store, source=src, weights=Weights(era=0.0, drift=0.0))
    big_era = pick(store, source=src, weights=Weights(era=1.0, drift=0.0))
    assert no_era.matches[0].score == pytest.approx(0.5)
    assert big_era.matches[0].score == pytest.approx(1.5)


def test_pick_passes_rng_to_the_matcher(store):
    src = FakePhotoSource([hit("a", sim=0.5)])
    w = Weights(drift=1.0, era=0.0)
    one = pick(store, source=src, weights=w, rng=random.Random(7)).matches[0].score
    two = pick(store, source=src, weights=w, rng=random.Random(7)).matches[0].score
    assert one == two == pytest.approx(0.5 + random.Random(7).random())


def test_pick_passes_release_year_and_album_to_the_matcher(store):
    w = Weights(similarity=0.0, era=1.0, drift=0.0)
    src = FakePhotoSource([hit("a", sim=0.5, year=1992)])
    # Song 5: year 1992 on "Now Hits Compilation": probable compilation, no era bonus.
    assert pick(store, 5, source=src, weights=w).matches[0].score == pytest.approx(0.0)
    # Song 2: year 1994, a normal album: the era bonus applies.
    assert pick(store, 2, source=src, weights=w).matches[0].score > 0.9
    # Song 3: no release year: no era bonus.
    assert pick(store, 3, source=src, weights=w).matches[0].score == pytest.approx(0.0)


# ---- feedback in pick_song --------------------------------------------------

def ids(result):
    return [m.photo.photo_id for m in result.matches]


def test_no_more_note_wording():
    assert NO_MORE_NOTE == "No more photos for this song."


def test_pick_song_default_k_is_24(store):
    source = RecordingSource([hit(f"p{i}", sim=0.9 - i * 0.01) for i in range(40)])
    result = pick(store, source=source)
    assert len(result.matches) == 24
    assert source.requested == [24 * 4]


def test_pick_song_skips_excluded_and_passes_exclude_through(store):
    source = RecordingSource([hit(f"p{i}", sim=0.9 - i * 0.1) for i in range(4)])
    result = pick(store, source=source, exclude=["p0", "p2"])
    assert ids(result) == ["p1", "p3"]
    assert result.note is None
    assert source.requested == [24 * 4 + 2]  # the pool grows by what is excluded

    # Any iterable works, and duplicates count once.
    source.requested.clear()
    result = pick(store, source=source, exclude=(x for x in ["p0", "p0", "p1"]))
    assert ids(result) == ["p2", "p3"]
    assert source.requested == [24 * 4 + 2]


def test_pick_song_applies_logged_feedback_with_the_callers_exclude(store):
    source = RecordingSource([hit(f"p{i}", sim=0.9 - i * 0.1) for i in range(6)])
    record_event(store, 2, "hide", "p0")          # hidden under another song: global
    record_event(store, 1, "thumb_down", "p1")    # this song only
    record_event(store, 2, "thumb_down", "p2")    # another song's vote: does not apply
    result = pick(store, 1, source=source, exclude=["p3"])
    assert ids(result) == ["p2", "p4", "p5"]
    assert source.requested == [24 * 4 + 3]
    # The same photo is still allowed for the song that did not vote it down.
    assert "p1" in ids(pick(store, 2, source=source))


def test_pick_song_ranks_a_liked_photo_first(store):
    source = FakePhotoSource([hit("p0", sim=0.9), hit("p1", sim=0.8), hit("p2", sim=0.2)])
    w = Weights(era=0.0, drift=0.0)
    assert ids(pick(store, 1, source=source, weights=w)) == ["p0", "p1", "p2"]
    record_event(store, 1, "thumb_up", "p2")
    result = pick(store, 1, source=source, weights=w)
    assert ids(result) == ["p2", "p0", "p1"]
    assert result.matches[0].score == pytest.approx(0.2 + 1.0)
    # Liked for song 1 only.
    assert ids(pick(store, 2, source=source, weights=w)) == ["p0", "p1", "p2"]


def test_pick_song_says_no_more_photos_when_exclude_leaves_nothing(store):
    result = pick(store, source=photos(2), exclude=["p0", "p1"])
    assert result.matches == []
    assert result.note == NO_MORE_NOTE
    assert result.tier is not None and result.song["song_id"] == 1


def test_pick_song_keeps_its_other_notes_when_exclude_is_given(store):
    down = RaisingSource(PhotoSourceUnavailable("down"))
    assert pick(store, source=down, exclude=["p0"]).note == PHOTO_DOWN_NOTE
    # Song 2 has no stored vector yet, so a down embedder is what stops it.
    result = pick(store, 2, emb=FakeEmb(down=True), exclude=["p0"])
    assert result.matches == [] and result.note == EMBED_DOWN_NOTE


def test_pick_song_without_exclude_keeps_the_no_matches_note(store):
    assert pick(store, source=FakePhotoSource([])).note == NO_MATCHES_NOTE
    assert pick(store, source=FakePhotoSource([]), exclude=[]).note == NO_MATCHES_NOTE
    # Everything hidden by earlier feedback, nothing passed in: still the old note.
    record_event(store, 1, "hide", "p0")
    result = pick(store, source=FakePhotoSource([hit("p0")]))
    assert result.matches == [] and result.note == NO_MATCHES_NOTE


def test_pick_song_with_a_transient_tag_note_still_reports_it_with_exclude(store):
    result = pick(store, gen=FakeGen(down=True), exclude=["p0"])
    assert ids(result) == ["p1", "p2"]
    assert result.note == TAGS_APPROXIMATE_NOTE


def test_pick_song_rejects_a_bare_string_exclude(store):
    with pytest.raises(ValueError):
        pick(store, exclude="p0")  # it would be read as the ids "p" and "0"
