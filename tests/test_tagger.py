"""Tests for the tagger. All songs are invented and the model is always a fake."""

import pytest

from jukebox.__main__ import main
from jukebox.llm import ModelUnavailable, UnusableReply
from jukebox.store import tags_for
from jukebox.tagger import (
    build_prompt,
    ensure_tags,
    fallback_tags,
    load_song,
    parse_tags,
    run_batch,
    tag_song,
    tier_for,
)


class FakeClient:
    """Stands in for GenerateClient. `fail_on` lists 1-based call numbers that raise."""

    model = "fake-model"

    def __init__(self, reply=None, fail_on=(), always_fail=False, empty_on=(),
                 always_empty=False):
        self.reply = reply or {"imagery": ["Harbour", "lamp"], "themes": ["longing"]}
        self.fail_on = set(fail_on)
        self.always_fail = always_fail
        self.empty_on = set(empty_on)  # 1-based call numbers that return empty tag lists
        self.always_empty = always_empty
        self.prompts = []

    def generate_json(self, prompt):
        self.prompts.append(prompt)
        n = len(self.prompts)
        if self.always_fail or n in self.fail_on:
            raise ModelUnavailable("down")
        if self.always_empty or n in self.empty_on:
            return {}
        return self.reply


def add_song(conn, song_id, *, lyrics=None, artist_bio=None, review=None,
             year=None, score=0.0, genre=None, title=None):
    """Insert an artist, a song and (optionally) an album review, all invented."""
    name = f"Artist {song_id}"
    folder = f"Artist {song_id}/Album {song_id}"
    conn.execute(
        "INSERT INTO artists (artist_id, name, biography) VALUES (?, ?, ?)",
        (song_id + 100, name, artist_bio),
    )
    conn.execute(
        "INSERT INTO songs (song_id, title, artist, artist_id, album, album_folder, "
        "release_year, lyrics, genre, significance_score) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (song_id, title or f"Song {song_id}", name, song_id + 100, f"Album {song_id}",
         folder, year, lyrics, genre, score),
    )
    if review is not None:
        conn.execute("INSERT INTO album_reviews VALUES (?, ?)", (folder, review))
    conn.commit()


# ---- tiers -------------------------------------------------------------------

def test_tier_for_song_with_lyrics_is_1(store):
    assert tier_for(load_song(store, 1)) == 1


def test_plain_text_lyrics_without_timestamps_are_tier_1(store):
    store.execute("UPDATE songs SET lyrics = 'just plain words' WHERE song_id = 3")
    assert tier_for(load_song(store, 3)) == 1


def test_blank_lyrics_fall_to_tier_2(store):
    store.execute(
        "UPDATE songs SET lyrics = '[00:01.00]\n[00:05.50]  \n[ti:Quiet Interlude]' "
        "WHERE song_id = 4"
    )
    store.execute("UPDATE artists SET biography = 'Wrote slow tunes.' WHERE artist_id = 2")
    assert tier_for(load_song(store, 4)) == 2


def test_album_review_alone_gives_tier_2(store):
    add_song(store, 10, review="A gentle record about rivers.")
    assert tier_for(load_song(store, 10)) == 2


def test_tier_for_title_only_is_3(store):
    assert tier_for(load_song(store, 3)) == 3


def test_load_song_joins_biography_and_review(store):
    add_song(store, 10, artist_bio="Bio text", review="Review text")
    song = load_song(store, 10)
    assert song["biography"] == "Bio text"
    assert song["album_review"] == "Review text"
    assert song["title"] == "Song 10"


# ---- prompts and parsing -----------------------------------------------------

def test_build_prompt_tier_1_has_lyrics_excerpt_capped_at_1200(store):
    add_song(store, 10, lyrics="[00:01.00]" + "a" * 1300 + "\nlast line")
    song = load_song(store, 10)
    prompt = build_prompt(song, 1)
    assert "a" * 1200 in prompt
    assert "a" * 1201 not in prompt
    assert "last line" not in prompt
    assert '"imagery"' in prompt and '"themes"' in prompt
    assert "[00:01.00]" not in prompt


def test_build_prompt_tier_2_has_bio_and_review_but_no_lyrics(store):
    add_song(store, 10, lyrics="[00:01.00]", artist_bio="Bio about trains.",
             review="Review about rain.")
    song = load_song(store, 10)
    song["lyrics"] = "SECRET LYRIC WORDS"  # must not leak into a tier 2 prompt
    prompt = build_prompt(song, 2)
    assert "Bio about trains." in prompt
    assert "Review about rain." in prompt
    assert "SECRET LYRIC WORDS" not in prompt


def test_build_prompt_tier_3_has_metadata_only(store):
    add_song(store, 10, lyrics="LYRICWORDS", artist_bio="BIOWORDS", review="REVIEWWORDS",
             year=1985, genre="Folk", title="Lonely Pier")
    prompt = build_prompt(load_song(store, 10), 3)
    for kept in ("Lonely Pier", "Artist 10", "Album 10", "1985", "Folk"):
        assert kept in prompt
    for dropped in ("LYRICWORDS", "BIOWORDS", "REVIEWWORDS"):
        assert dropped not in prompt


def test_parse_tags_lowercases_dedupes_caps_and_drops_bad_tags():
    reply = {
        "imagery": ["  Sea ", "sea", "", "x" * 40, "y" * 39] + [f"t{i}" for i in range(10)],
        "themes": ["Longing", None, 5, "LONGING", "grief"],
    }
    imagery, themes = parse_tags(reply)
    assert imagery[:2] == ["sea", "y" * 39]
    assert len(imagery) == 8
    assert "x" * 40 not in imagery
    assert themes == ["longing", "grief"]


def test_parse_tags_tolerates_missing_or_malformed_keys():
    assert parse_tags({}) == ([], [])
    assert parse_tags({"imagery": "sea", "themes": None}) == ([], [])


# ---- fallback ----------------------------------------------------------------

def test_fallback_tags_use_genre_and_decade(store):
    add_song(store, 10, genre="Blues Rock", year=1984)
    imagery, themes = fallback_tags(load_song(store, 10))
    assert "smoke" in imagery and "road" in imagery
    assert "1980s" in themes
    assert imagery and themes


def test_fallback_tags_never_empty(store):
    imagery, themes = fallback_tags(load_song(store, 3))
    assert imagery and themes


# ---- tag_song and ensure_tags ------------------------------------------------

def test_tag_song_stores_tier_and_model(store):
    assert tag_song(store, 1, FakeClient()) == 1
    rows = store.execute(
        "SELECT kind, tag, tier, model, created_at FROM song_tags WHERE song_id = 1 "
        "ORDER BY kind, tag"
    ).fetchall()
    assert [(r[0], r[1]) for r in rows] == [
        ("imagery", "harbour"), ("imagery", "lamp"), ("theme", "longing"),
    ]
    assert all(r[2] == 1 and r[3] == "fake-model" and r[4] for r in rows)
    assert tags_for(store, 1).tier == 1


def test_tag_song_with_unusable_reply_raises_and_stores_nothing(store):
    with pytest.raises(UnusableReply) as excinfo:
        tag_song(store, 1, FakeClient(reply={"imagery": [], "themes": []}))
    assert isinstance(excinfo.value, ModelUnavailable)
    assert store.execute("SELECT COUNT(*) FROM song_tags").fetchone()[0] == 0


def test_tag_song_records_lower_tier_for_thin_songs(store):
    assert tag_song(store, 2, FakeClient()) == 2
    assert tag_song(store, 3, FakeClient()) == 3
    assert tags_for(store, 2).tier == 2
    assert tags_for(store, 3).tier == 3


def test_ensure_tags_returns_stored_tags_without_calling_model(store):
    tag_song(store, 1, FakeClient())
    client = FakeClient(always_fail=True)
    tags = ensure_tags(store, 1, client)
    assert tags.imagery == ["harbour", "lamp"]
    assert client.prompts == []


def test_ensure_tags_returns_fallback_and_stores_nothing_when_model_down(store):
    tags = ensure_tags(store, 1, FakeClient(always_fail=True))
    assert tags.tier == 3
    assert tags.imagery and tags.themes
    assert store.execute("SELECT COUNT(*) FROM song_tags").fetchone()[0] == 0


def test_ensure_tags_stores_when_model_up(store):
    tags = ensure_tags(store, 1, FakeClient())
    assert tags.tier == 1
    assert tags_for(store, 1).imagery == ["harbour", "lamp"]


# ---- batch -------------------------------------------------------------------

def test_batch_resumes_after_outage_without_duplicates(store):
    for sid in (10, 11, 12, 13):
        add_song(store, sid, lyrics=f"words {sid}")
    client = FakeClient(fail_on={3})
    first = run_batch(store, client)
    assert first.stopped_unavailable is True
    assert first.processed == 2
    second = run_batch(store, client)
    assert second.stopped_unavailable is False
    # fixture song 1 also has lyrics, so five tier 1 songs in all
    assert first.processed + second.processed == 5
    assert second.skipped == 2
    dupes = store.execute(
        "SELECT COUNT(*) FROM song_tags GROUP BY song_id, kind, tag HAVING COUNT(*) > 1"
    ).fetchall()
    assert dupes == []
    tagged = {r[0] for r in store.execute("SELECT DISTINCT song_id FROM song_tags")}
    assert tagged == {1, 10, 11, 12, 13}


def test_batch_orders_by_significance_then_prime_years(store):
    store.execute("UPDATE songs SET lyrics = NULL WHERE song_id = 1")
    add_song(store, 20, lyrics="x", year=2005, score=1.0)    # last: low score, outside years
    add_song(store, 21, lyrics="x", year=1980, score=1.0)    # low score, prime year
    add_song(store, 22, lyrics="x", year=2005, score=9.0)    # highest score
    add_song(store, 23, lyrics="x", year=1991, score=1.0)    # prime year edge
    add_song(store, 24, lyrics="x", year=1992, score=1.0)    # just outside
    add_song(store, 25, lyrics="x", year=1971, score=1.0)    # prime year edge
    client = FakeClient()
    run_batch(store, client)
    order = [
        r[0] for r in store.execute(
            "SELECT song_id FROM song_tags GROUP BY song_id ORDER BY MIN(rowid)"
        )
    ]
    assert order[0] == 22
    assert set(order[1:4]) == {21, 23, 25}
    assert set(order[4:]) == {20, 24}


def test_batch_limit_counts_processed_songs(store):
    for sid in (10, 11, 12):
        add_song(store, sid, lyrics="x", score=float(sid))
    stats = run_batch(store, FakeClient(), limit=2)
    assert stats.processed == 2
    done = {r[0] for r in store.execute("SELECT DISTINCT song_id FROM song_tags")}
    assert done == {12, 11}


def test_batch_only_tags_tier_1_and_skips_tagged_songs(store):
    tag_song(store, 1, FakeClient())
    stats = run_batch(store, FakeClient())
    assert stats.processed == 0
    assert stats.skipped == 1
    assert stats.stopped_unavailable is False
    # songs 2 to 5 are tier 2 or 3, so nothing else was written
    assert {r[0] for r in store.execute("SELECT DISTINCT song_id FROM song_tags")} == {1}


def test_batch_continues_past_an_unusable_reply_and_does_not_wedge(store):
    for sid in (10, 11, 12):
        add_song(store, sid, lyrics="x", score=float(sid))
    client = FakeClient(empty_on={2})  # second song tried (11) gets {}
    first = run_batch(store, client)
    assert first.unusable == 1
    assert first.processed == 3  # 12, 10 and the fixture's song 1
    assert first.stopped_unavailable is False and first.stopped_unusable is False
    assert first.last_error and "UnusableReply" in first.last_error
    tagged = {r[0] for r in store.execute("SELECT DISTINCT song_id FROM song_tags")}
    assert tagged == {1, 10, 12}
    # A second run retries the bad song once, it fails again, and nothing else is blocked.
    second = run_batch(store, FakeClient(always_empty=True))
    assert second.unusable == 1
    assert second.processed == 0
    assert second.stopped_unusable is False
    # And once the model answers properly the bad song is finally tagged.
    third = run_batch(store, FakeClient())
    assert third.processed == 1 and third.unusable == 0
    assert 11 in {r[0] for r in store.execute("SELECT DISTINCT song_id FROM song_tags")}


def test_batch_stops_after_ten_consecutive_unusable_replies(store):
    for sid in range(10, 22):
        add_song(store, sid, lyrics="x", score=float(sid))
    client = FakeClient(always_empty=True)
    stats = run_batch(store, client)
    assert stats.stopped_unusable is True
    assert stats.stopped_unavailable is False
    assert stats.unusable == 10
    assert len(client.prompts) == 10
    assert stats.processed == 0


def test_unusable_streak_resets_after_a_success(store):
    for sid in range(10, 30):
        add_song(store, sid, lyrics="x", score=float(sid))
    bad = {n for n in range(1, 21) if n % 10 != 0}  # 9 bad, 1 good, repeating
    stats = run_batch(store, FakeClient(empty_on=bad))
    assert stats.stopped_unusable is False
    assert stats.processed >= 2


def test_batch_stops_immediately_on_a_real_outage(store):
    for sid in (10, 11, 12):
        add_song(store, sid, lyrics="x", score=float(sid))
    client = FakeClient(always_fail=True)
    stats = run_batch(store, client)
    assert stats.stopped_unavailable is True
    assert stats.stopped_unusable is False
    assert stats.unusable == 0
    assert len(client.prompts) == 1
    assert stats.last_error and "down" in stats.last_error


# ---- favourites mode ---------------------------------------------------------

def add_favourites(conn, *song_ids, source="list"):
    conn.executemany(
        "INSERT INTO favourites (song_id, source) VALUES (?, ?)",
        [(sid, source) for sid in song_ids],
    )
    conn.commit()


def tagged_ids(conn):
    return {r[0] for r in conn.execute("SELECT DISTINCT song_id FROM song_tags")}


def test_favourites_mode_tags_only_favourites_in_every_tier(store):
    add_song(store, 10, lyrics="words ten")                    # favourite, tier 1
    add_song(store, 11, artist_bio="Wrote slow tunes.")       # favourite, tier 2
    add_song(store, 12)                                        # favourite, tier 3
    add_song(store, 13, lyrics="not a favourite")              # tier 1, not a favourite
    add_favourites(store, 10, 11, 12)
    stats = run_batch(store, FakeClient(), favourites_only=True)
    assert stats.processed == 3
    assert tagged_ids(store) == {10, 11, 12}
    tiers = dict(store.execute("SELECT song_id, MIN(tier) FROM song_tags GROUP BY song_id"))
    assert tiers == {10: 1, 11: 2, 12: 3}


def test_favourites_mode_orders_by_tier_then_id(store):
    add_song(store, 20)                                        # tier 3
    add_song(store, 21, lyrics="x")                            # tier 1
    add_song(store, 22, artist_bio="Bio.")                     # tier 2
    add_song(store, 23, lyrics="x")                            # tier 1
    add_song(store, 24)                                        # tier 3
    add_favourites(store, 24, 22, 20, 23, 21)
    run_batch(store, FakeClient(), favourites_only=True)
    order = [
        r[0] for r in store.execute(
            "SELECT song_id FROM song_tags GROUP BY song_id ORDER BY MIN(rowid)"
        )
    ]
    assert order == [21, 23, 22, 20, 24]


def test_favourites_mode_skips_already_tagged(store):
    add_song(store, 10, lyrics="x")
    add_song(store, 11, lyrics="x")
    add_favourites(store, 10, 11)
    tag_song(store, 10, FakeClient())
    client = FakeClient()
    stats = run_batch(store, client, favourites_only=True)
    assert stats.skipped == 1
    assert stats.processed == 1
    assert len(client.prompts) == 1
    assert tagged_ids(store) == {10, 11}


def test_favourites_mode_respects_limit(store):
    add_song(store, 10, lyrics="x")
    add_song(store, 11, lyrics="x")
    add_song(store, 12)
    add_favourites(store, 10, 11, 12)
    stats = run_batch(store, FakeClient(), limit=2, favourites_only=True)
    assert stats.processed == 2
    assert tagged_ids(store) == {10, 11}


def test_favourites_mode_ignores_a_favourite_row_for_a_missing_song(store):
    add_song(store, 10, lyrics="x")
    add_favourites(store, 10, 999)
    stats = run_batch(store, FakeClient(), favourites_only=True)
    assert stats.processed == 1
    assert tagged_ids(store) == {10}


def test_default_mode_unchanged_for_non_favourites(store):
    add_song(store, 10, lyrics="x", score=5.0)   # tier 1 favourite
    add_song(store, 11, lyrics="x", score=9.0)   # tier 1 non-favourite, higher score
    add_song(store, 12)                          # tier 3 favourite
    add_favourites(store, 10, 12)
    stats = run_batch(store, FakeClient())
    assert stats.processed == 3                  # songs 11, 10 and the fixture's song 1
    assert tagged_ids(store) == {1, 10, 11}      # the tier 3 favourite is still left alone
    order = [
        r[0] for r in store.execute(
            "SELECT song_id FROM song_tags GROUP BY song_id ORDER BY MIN(rowid)"
        )
    ]
    assert order[0] == 11


def test_favourites_mode_stops_when_model_unavailable(store):
    add_song(store, 10, lyrics="x")
    add_song(store, 11, lyrics="x")
    add_song(store, 12)
    add_favourites(store, 10, 11, 12)
    client = FakeClient(fail_on={2})
    stats = run_batch(store, client, favourites_only=True)
    assert stats.stopped_unavailable is True
    assert stats.processed == 1
    assert len(client.prompts) == 2
    assert tagged_ids(store) == {10}
    assert stats.last_error and "down" in stats.last_error


def test_favourites_mode_stops_after_ten_unusable_replies(store):
    for sid in range(10, 22):
        add_song(store, sid)
    add_favourites(store, *range(10, 22))
    client = FakeClient(always_empty=True)
    stats = run_batch(store, client, favourites_only=True)
    assert stats.stopped_unusable is True
    assert stats.unusable == 10
    assert len(client.prompts) == 10


# ---- CLI ---------------------------------------------------------------------

@pytest.fixture
def cli_env(tmp_path, monkeypatch, store):
    monkeypatch.setenv("JUKEBOX_DB", str(tmp_path / "music.db"))
    monkeypatch.setenv("JUKEBOX_GEN_HOST", "http://model.test")
    monkeypatch.setenv("JUKEBOX_GEN_MODEL", "fake-model")
    return store


def test_tag_command_reports_counts_and_returns_0(cli_env, monkeypatch, capsys):
    import jukebox.llm

    monkeypatch.setattr(jukebox.llm, "GenerateClient", lambda host, model, **kw: FakeClient())
    assert main(["tag", "--limit", "1"]) == 0
    assert "processed 1" in capsys.readouterr().out


def test_tag_command_exits_3_when_model_unavailable(cli_env, monkeypatch, capsys):
    import jukebox.llm

    monkeypatch.setattr(
        jukebox.llm, "GenerateClient", lambda host, model, **kw: FakeClient(always_fail=True)
    )
    assert main(["tag"]) == 3
    captured = capsys.readouterr()
    assert "model server unavailable" in captured.err
    assert "ModelUnavailable: down" in captured.err
    assert "run it again" in captured.err


def test_tag_command_exits_3_after_ten_unusable_replies_with_distinct_message(
        cli_env, monkeypatch, capsys):
    import jukebox.llm

    for sid in range(10, 22):
        add_song(cli_env, sid, lyrics="x")
    monkeypatch.setattr(
        jukebox.llm, "GenerateClient", lambda host, model, **kw: FakeClient(always_empty=True)
    )
    assert main(["tag"]) == 3
    captured = capsys.readouterr()
    assert "10 unusable replies in a row" in captured.err
    assert "model server unavailable" not in captured.err
    assert "unusable 10" in captured.out


def test_tag_command_reports_unusable_count_and_returns_0(cli_env, monkeypatch, capsys):
    import jukebox.llm

    clients = FakeClient(empty_on={1})
    monkeypatch.setattr(jukebox.llm, "GenerateClient", lambda host, model, **kw: clients)
    add_song(cli_env, 10, lyrics="x", score=5.0)
    assert main(["tag"]) == 0
    assert "unusable 1" in capsys.readouterr().out


@pytest.mark.parametrize("missing", ["JUKEBOX_GEN_HOST", "JUKEBOX_GEN_MODEL"])
def test_tag_command_exits_2_when_model_setting_missing(cli_env, monkeypatch, capsys, missing):
    monkeypatch.delenv(missing)
    assert main(["tag"]) == 2
    assert missing in capsys.readouterr().err


def test_tag_favourites_with_empty_table_makes_no_model_call(
        cli_env, monkeypatch, capsys):
    import jukebox.llm

    def boom(*args, **kwargs):
        raise AssertionError("the model client must not be built")

    monkeypatch.setattr(jukebox.llm, "GenerateClient", boom)
    monkeypatch.delenv("JUKEBOX_GEN_HOST")
    monkeypatch.delenv("JUKEBOX_GEN_MODEL")
    assert main(["tag", "--favourites"]) == 0
    assert 'no favourites imported; run "favourites import" first' in capsys.readouterr().out


def test_tag_favourites_tags_favourites_and_reports_counts(cli_env, monkeypatch, capsys):
    import jukebox.llm

    add_song(cli_env, 10)  # tier 3
    add_favourites(cli_env, 10)
    monkeypatch.setattr(jukebox.llm, "GenerateClient", lambda host, model, **kw: FakeClient())
    assert main(["tag", "--favourites"]) == 0
    assert "processed 1" in capsys.readouterr().out
    assert tagged_ids(cli_env) == {10}


def test_tag_favourites_exits_3_when_model_unavailable(cli_env, monkeypatch, capsys):
    import jukebox.llm

    add_song(cli_env, 10)
    add_favourites(cli_env, 10)
    monkeypatch.setattr(
        jukebox.llm, "GenerateClient", lambda host, model, **kw: FakeClient(always_fail=True)
    )
    assert main(["tag", "--favourites"]) == 3
    assert "model server unavailable" in capsys.readouterr().err


@pytest.mark.parametrize("missing", ["JUKEBOX_GEN_HOST", "JUKEBOX_GEN_MODEL"])
def test_tag_favourites_exits_2_when_model_setting_missing_and_table_not_empty(
        cli_env, monkeypatch, capsys, missing):
    add_song(cli_env, 10)
    add_favourites(cli_env, 10)
    monkeypatch.delenv(missing)
    assert main(["tag", "--favourites"]) == 2
    assert missing in capsys.readouterr().err
