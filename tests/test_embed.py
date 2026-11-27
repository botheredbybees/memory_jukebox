"""Tests for the embedder. All songs are invented and the model is always a fake."""

import pytest

from jukebox.__main__ import main
from jukebox.embed import DimensionMismatch, embed_pending, embed_song, song_text
from jukebox.llm import ModelUnavailable, UnusableReply
from jukebox.store import SongTags, blob_to_vector, tags_for
from jukebox.tagger import UNUSABLE_STREAK_LIMIT


BAD_VECTORS = [
    [1.0, float("nan")],
    [1.0, float("inf")],
    [1.0, float("-inf")],
    [1.0, "x"],
    [1.0, None],
    [1.0, True],
    [1.0, [2.0]],
    [1.0, 1e39],
    [1.0, 10**400],
    [1.0, -10**400],
    [1.0, 2**200],
    [],
]


class FakeEmbed:
    """Stands in for EmbedClient. Call numbers are 1-based.

    `fail_on` raises a plain outage, `unusable_on` raises UnusableReply.
    """

    model = "fake-embed"

    def __init__(self, dim=4, fail_on=(), unusable_on=(), always_fail=False,
                 always_unusable=False):
        self.dim = dim
        self.fail_on = set(fail_on)
        self.unusable_on = set(unusable_on)
        self.always_fail = always_fail
        self.always_unusable = always_unusable
        self.texts = []
        self.vector_on = {}  # 1-based call number -> vector to return instead

    def embed(self, text):
        self.texts.append(text)
        n = len(self.texts)
        if n in self.vector_on:
            return self.vector_on[n]
        if self.always_fail or n in self.fail_on:
            raise ModelUnavailable("down")
        if self.always_unusable or n in self.unusable_on:
            raise UnusableReply("no embedding")
        return [float(n)] * self.dim


def tag(conn, song_id, imagery=("harbour", "lamp"), themes=("longing",), tier=1):
    rows = [(song_id, "imagery", t, tier, "m", "2026-01-01") for t in imagery]
    rows += [(song_id, "theme", t, tier, "m", "2026-01-01") for t in themes]
    conn.executemany("INSERT INTO song_tags VALUES (?, ?, ?, ?, ?, ?)", rows)
    conn.commit()


def add_tagged_songs(conn, ids):
    for sid in ids:
        conn.execute(
            "INSERT INTO songs (song_id, title, artist, genre) VALUES (?, ?, ?, ?)",
            (sid, f"Song {sid}", f"Artist {sid}", "Folk"),
        )
        tag(conn, sid)
    conn.commit()


def vector_ids(conn):
    return {r[0] for r in conn.execute("SELECT song_id FROM song_vectors")}


# ---- song_text ---------------------------------------------------------------

def test_song_text_excludes_lyrics():
    song = {"title": "T", "genre": "Folk", "lyrics": "secret words about the quay"}
    text = song_text(song, SongTags(["harbour", "lamp"], ["longing"], 1))
    assert "secret" not in text and "quay" not in text
    assert text == "harbour, lamp, longing, Folk"


def test_song_text_orders_imagery_then_themes_then_genre():
    text = song_text({"genre": "Rock"}, SongTags(["a", "b"], ["c"], 2))
    assert text.index("a") < text.index("c") < text.index("Rock")


def test_song_text_without_genre_or_blank_genre():
    assert song_text({}, SongTags(["a"], ["b"], 1)) == "a, b"
    assert song_text({"genre": "  "}, SongTags(["a"], [], 1)) == "a"


# ---- embed_song --------------------------------------------------------------

def test_embed_song_stores_vector_with_dim_and_tier(store):
    tag(store, 2, tier=2)
    client = FakeEmbed(dim=4)
    embed_song(store, 2, client)
    row = store.execute(
        "SELECT song_id, model, dim, vector, tier, created_at FROM song_vectors"
    ).fetchone()
    assert row[0] == 2 and row[1] == "fake-embed" and row[2] == 4 and row[4] == 2
    assert blob_to_vector(row[3]) == [1.0] * 4
    assert row[5]  # created_at is always set
    assert client.texts == [song_text({"genre": None}, tags_for(store, 2))]


def test_embed_song_sends_no_lyrics(store):
    tag(store, 1)
    client = FakeEmbed()
    embed_song(store, 1, client)
    assert "Boats come in" not in client.texts[0]


def test_embed_song_without_tags_raises_value_error(store):
    with pytest.raises(ValueError, match="no tags"):
        embed_song(store, 1, FakeEmbed())
    assert vector_ids(store) == set()


def test_embed_song_replaces_existing_row(store):
    tag(store, 1)
    embed_song(store, 1, FakeEmbed())
    tag(store, 1, imagery=("pier",), themes=(), tier=1)
    embed_song(store, 1, FakeEmbed())  # fresh client, so the vector is again [1.0] * 4
    assert store.execute("SELECT COUNT(*) FROM song_vectors").fetchone()[0] == 1
    client = FakeEmbed(dim=4)
    client.texts = [""] * 6  # next call number is 7
    embed_song(store, 1, client)
    vec = blob_to_vector(store.execute("SELECT vector FROM song_vectors").fetchone()[0])
    assert vec == [7.0] * 4


def test_embed_song_rejects_a_different_dim_before_writing(store):
    tag(store, 1)
    tag(store, 2)
    embed_song(store, 1, FakeEmbed(dim=4))
    with pytest.raises(DimensionMismatch, match="8.*4|4.*8") as info:
        embed_song(store, 2, FakeEmbed(dim=8))
    assert isinstance(info.value, ValueError)
    assert vector_ids(store) == {1}


def test_embed_song_may_replace_the_only_row_with_a_new_dim(store):
    tag(store, 1)
    embed_song(store, 1, FakeEmbed(dim=4))
    embed_song(store, 1, FakeEmbed(dim=8))
    assert store.execute("SELECT dim FROM song_vectors").fetchone()[0] == 8


def test_embed_song_empty_vector_is_unusable_and_stores_nothing(store):
    tag(store, 1)
    with pytest.raises(UnusableReply):
        embed_song(store, 1, FakeEmbed(dim=0))
    assert vector_ids(store) == set()


@pytest.mark.parametrize("bad", BAD_VECTORS)
def test_embed_song_rejects_a_bad_vector_and_writes_no_row(store, bad):
    tag(store, 1)
    client = FakeEmbed()
    client.vector_on = {1: bad}
    with pytest.raises(UnusableReply):
        embed_song(store, 1, client)
    assert vector_ids(store) == set()


def test_embed_song_accepts_a_small_int_entry(store):
    tag(store, 1)
    client = FakeEmbed()
    client.vector_on = {1: [1, 2, 3]}
    embed_song(store, 1, client)
    assert store.execute("SELECT dim FROM song_vectors").fetchone()[0] == 3


def test_embed_song_validates_before_the_dimension_check(store):
    tag(store, 1)
    tag(store, 2)
    embed_song(store, 1, FakeEmbed(dim=4))
    client = FakeEmbed()
    client.vector_on = {1: [1.0, float("nan")]}  # wrong dim and bad: unusable wins
    with pytest.raises(UnusableReply):
        embed_song(store, 2, client)


# ---- embed_pending -----------------------------------------------------------

def test_embed_pending_skips_embedded_and_untagged(store):
    tag(store, 1)
    tag(store, 2)
    embed_song(store, 1, FakeEmbed())
    client = FakeEmbed()
    stats = embed_pending(store, client)
    assert stats.embedded == 1
    assert len(client.texts) == 1
    assert vector_ids(store) == {1, 2}  # songs 3 to 5 have no tags


def test_embed_pending_limit_counts_embedded_songs(store):
    add_tagged_songs(store, (10, 11, 12))
    stats = embed_pending(store, FakeEmbed(), limit=2)
    assert stats.embedded == 2
    assert len(vector_ids(store)) == 2


def test_embed_pending_stops_on_model_unavailable_and_keeps_progress(store):
    add_tagged_songs(store, (10, 11, 12))
    client = FakeEmbed(fail_on={2})
    first = embed_pending(store, client)
    assert first.embedded == 1
    assert first.stopped_unavailable is True and first.stopped_unusable is False
    assert first.unusable == 0
    assert first.last_error and "down" in first.last_error
    assert len(client.texts) == 2  # stopped at once
    assert len(vector_ids(store)) == 1
    second = embed_pending(store, FakeEmbed())
    assert second.embedded == 2 and second.stopped_unavailable is False
    assert vector_ids(store) == {10, 11, 12}


def test_embed_pending_continues_past_an_unusable_reply(store):
    add_tagged_songs(store, (10, 11, 12))
    client = FakeEmbed(unusable_on={1})
    stats = embed_pending(store, client)
    assert stats.unusable == 1
    assert stats.embedded == 2
    assert stats.stopped_unavailable is False and stats.stopped_unusable is False
    assert stats.last_error and "UnusableReply" in stats.last_error
    assert vector_ids(store) == {11, 12}
    # the bad song is retried on the next run
    again = embed_pending(store, FakeEmbed())
    assert again.embedded == 1 and vector_ids(store) == {10, 11, 12}


def test_embed_pending_skips_a_song_whose_vector_has_a_nan(store):
    add_tagged_songs(store, (10, 11, 12))
    client = FakeEmbed()
    client.vector_on = {1: [1.0, float("nan"), 1.0, 1.0]}
    stats = embed_pending(store, client)
    assert stats.unusable == 1
    assert stats.embedded == 2
    assert stats.stopped_unavailable is False and stats.stopped_unusable is False
    assert vector_ids(store) == {11, 12}


def test_embed_pending_skips_a_song_whose_vector_has_a_huge_int(store):
    add_tagged_songs(store, (10, 11, 12))
    client = FakeEmbed()
    client.vector_on = {1: [1.0, 10**400, 1.0, 1.0]}
    stats = embed_pending(store, client)
    assert stats.unusable == 1 and stats.embedded == 2
    assert stats.stopped_unavailable is False and stats.stopped_unusable is False
    assert vector_ids(store) == {11, 12}


def test_embed_pending_stops_after_ten_consecutive_unusable_replies(store):
    add_tagged_songs(store, range(10, 22))
    client = FakeEmbed(always_unusable=True)
    stats = embed_pending(store, client)
    assert UNUSABLE_STREAK_LIMIT == 10
    assert stats.stopped_unusable is True and stats.stopped_unavailable is False
    assert stats.unusable == 10
    assert len(client.texts) == 10
    assert stats.embedded == 0


def test_embed_pending_streak_resets_after_a_success(store):
    add_tagged_songs(store, range(10, 40))
    bad = {n for n in range(1, 31) if n % 10 != 0}  # 9 bad, 1 good, repeating
    stats = embed_pending(store, FakeEmbed(unusable_on=bad))
    assert stats.stopped_unusable is False
    assert stats.embedded >= 2


def test_embed_pending_stops_immediately_on_a_real_outage(store):
    add_tagged_songs(store, (10, 11, 12))
    client = FakeEmbed(always_fail=True)
    stats = embed_pending(store, client)
    assert stats.stopped_unavailable is True and stats.stopped_unusable is False
    assert stats.unusable == 0
    assert len(client.texts) == 1


def test_embed_pending_propagates_a_dim_mismatch(store):
    tag(store, 1)
    tag(store, 2)
    embed_song(store, 1, FakeEmbed(dim=4))
    with pytest.raises(DimensionMismatch):
        embed_pending(store, FakeEmbed(dim=8))
    assert vector_ids(store) == {1}


# ---- CLI ---------------------------------------------------------------------

HOST = "http://embed.test"


@pytest.fixture
def cli_env(tmp_path, monkeypatch, store):
    monkeypatch.setenv("JUKEBOX_DB", str(tmp_path / "music.db"))
    monkeypatch.setenv("JUKEBOX_EMBED_HOST", HOST)
    monkeypatch.delenv("JUKEBOX_EMBED_MODEL", raising=False)
    return store


def use_client(monkeypatch, client):
    import jukebox.llm

    seen = {}

    def factory(host, model, **kw):
        seen["host"], seen["model"] = host, model
        return client

    monkeypatch.setattr(jukebox.llm, "EmbedClient", factory)
    return seen


def test_embed_command_reports_counts_and_returns_0(cli_env, monkeypatch, capsys):
    tag(cli_env, 1)
    tag(cli_env, 2)
    seen = use_client(monkeypatch, FakeEmbed())
    assert main(["embed", "--limit", "1"]) == 0
    out = capsys.readouterr().out
    assert "embedded 1" in out and "unusable 0" in out
    assert seen == {"host": HOST, "model": "nomic-embed-text"}


def test_embed_command_exits_3_when_model_unavailable(cli_env, monkeypatch, capsys):
    tag(cli_env, 1)
    use_client(monkeypatch, FakeEmbed(always_fail=True))
    assert main(["embed"]) == 3
    captured = capsys.readouterr()
    assert "model server unavailable" in captured.err
    assert "ModelUnavailable: down" in captured.err
    assert "run it again" in captured.err
    assert "http" not in captured.err and "http" not in captured.out


def test_embed_command_exits_3_after_ten_unusable_replies_with_distinct_message(
        cli_env, monkeypatch, capsys):
    add_tagged_songs(cli_env, range(10, 22))
    use_client(monkeypatch, FakeEmbed(always_unusable=True))
    assert main(["embed"]) == 3
    captured = capsys.readouterr()
    assert "10 unusable replies in a row" in captured.err
    assert "model server unavailable" not in captured.err
    assert "unusable 10" in captured.out
    assert "http" not in captured.err and "http" not in captured.out


def test_embed_command_reports_unusable_count_and_returns_0(cli_env, monkeypatch, capsys):
    tag(cli_env, 1)
    use_client(monkeypatch, FakeEmbed(unusable_on={1}))
    assert main(["embed"]) == 0
    assert "unusable 1" in capsys.readouterr().out


def test_embed_command_exits_2_on_a_dim_mismatch(cli_env, monkeypatch, capsys):
    tag(cli_env, 1)
    tag(cli_env, 2)
    embed_song(cli_env, 1, FakeEmbed(dim=4))
    use_client(monkeypatch, FakeEmbed(dim=8))
    assert main(["embed"]) == 2
    err = capsys.readouterr().err
    assert "4" in err and "8" in err and "http" not in err


def test_embed_command_exits_2_when_host_missing(cli_env, monkeypatch, capsys):
    monkeypatch.delenv("JUKEBOX_EMBED_HOST")
    assert main(["embed"]) == 2
    assert "JUKEBOX_EMBED_HOST" in capsys.readouterr().err


def test_embed_reset_without_yes_deletes_nothing_and_exits_2(cli_env, monkeypatch, capsys):
    tag(cli_env, 1)
    embed_song(cli_env, 1, FakeEmbed())
    seen = use_client(monkeypatch, FakeEmbed())
    assert main(["embed", "--reset"]) == 2
    captured = capsys.readouterr()
    assert "--yes" in captured.err and "http" not in captured.err
    assert captured.out == "" and len(captured.err.strip().splitlines()) == 1
    assert vector_ids(cli_env) == {1}
    assert seen == {}  # no client was even built


def test_embed_reset_yes_deletes_every_vector_and_does_not_embed(cli_env, monkeypatch, capsys):
    tag(cli_env, 1)
    tag(cli_env, 2)
    embed_song(cli_env, 1, FakeEmbed())
    embed_song(cli_env, 2, FakeEmbed())
    client = FakeEmbed()
    use_client(monkeypatch, client)
    assert main(["embed", "--reset", "--yes"]) == 0
    assert "removed 2" in capsys.readouterr().out
    assert vector_ids(cli_env) == set()
    assert client.texts == []  # it only deletes; embedding is a separate run
    assert cli_env.execute("SELECT COUNT(*) FROM song_tags").fetchone()[0] > 0  # tags stay


def test_embed_reset_yes_needs_no_embed_host(cli_env, monkeypatch, capsys):
    monkeypatch.delenv("JUKEBOX_EMBED_HOST")
    assert main(["embed", "--reset", "--yes"]) == 0
    assert "removed 0" in capsys.readouterr().out
