import pytest

from jukebox.config import Config, ConfigError
from jukebox.store import (
    SongTags,
    blob_to_vector,
    open_store,
    tags_for,
    vector_to_blob,
)

ENV_NAMES = (
    "JUKEBOX_DB", "JUKEBOX_MUSIC_ROOT", "JUKEBOX_GEN_HOST", "JUKEBOX_GEN_MODEL",
    "JUKEBOX_EMBED_HOST", "JUKEBOX_EMBED_MODEL", "JUKEBOX_PG_DSN",
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)


def table_names(conn):
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
    return [r[0] for r in rows]


def test_open_store_is_idempotent(tmp_path):
    path = tmp_path / "m.db"
    first = open_store(path)
    before = table_names(first)
    first.close()
    second = open_store(path)
    assert table_names(second) == before
    for name in ("song_tags", "song_vectors", "listen_log", "album_reviews", "songs"):
        assert name in before
    second.close()


def test_vector_blob_roundtrip():
    assert blob_to_vector(vector_to_blob([0.5, -1.0])) == [0.5, -1.0]


def test_tags_for_returns_empty_for_untagged_song(store):
    assert tags_for(store, 1) == SongTags([], [], None)


def test_tags_for_groups_by_kind(store):
    store.executemany(
        "INSERT INTO song_tags (song_id, kind, tag, tier, model, created_at) "
        "VALUES (1, ?, ?, ?, 'm', '2026-01-01')",
        [("imagery", "harbour", 2), ("imagery", "dusk", 2), ("theme", "homecoming", 2)],
    )
    tags = tags_for(store, 1)
    assert sorted(tags.imagery) == ["dusk", "harbour"]
    assert tags.themes == ["homecoming"]
    assert tags.tier == 2


def test_song_tags_rejects_unknown_kind(store):
    with pytest.raises(Exception):
        store.execute(
            "INSERT INTO song_tags (song_id, kind, tag) VALUES (1, 'mood', 'x')"
        )


def test_store_fixture_has_five_songs(store):
    assert [r[0] for r in store.execute("SELECT song_id FROM songs ORDER BY song_id")] == [1, 2, 3, 4, 5]
    assert store.execute("SELECT release_year FROM songs WHERE song_id=5").fetchone()[0] == 1992


def test_config_names_missing_variable():
    with pytest.raises(ConfigError) as exc:
        Config.from_env()
    assert "JUKEBOX_DB" in str(exc.value)


def test_from_env_reads_optional_fields(monkeypatch, tmp_path):
    monkeypatch.setenv("JUKEBOX_DB", str(tmp_path / "m.db"))
    monkeypatch.setenv("JUKEBOX_GEN_HOST", "http://gen.invalid:1")
    cfg = Config.from_env()
    assert cfg.db_path == tmp_path / "m.db"
    assert cfg.gen_host == "http://gen.invalid:1"
    assert cfg.music_root is None
    assert cfg.embed_model == "nomic-embed-text"


def test_need_names_the_missing_env_variable(monkeypatch, tmp_path):
    monkeypatch.setenv("JUKEBOX_DB", str(tmp_path / "m.db"))
    cfg = Config.from_env()
    with pytest.raises(ConfigError) as exc:
        cfg.need("gen_host")
    assert "JUKEBOX_GEN_HOST" in str(exc.value)


def test_need_returns_value_when_set(monkeypatch, tmp_path):
    monkeypatch.setenv("JUKEBOX_DB", str(tmp_path / "m.db"))
    monkeypatch.setenv("JUKEBOX_GEN_MODEL", "tiny")
    assert Config.from_env().need("gen_model") == "tiny"


def test_music_ingest_importable_alongside_package():
    import jukebox.store  # noqa: F401
    import music_ingest  # noqa: F401


def test_listen_log_index_exists_and_reopening_is_idempotent(tmp_path):
    path = tmp_path / "music.db"
    open_store(path).close()
    conn = open_store(path)  # second open must not fail on the existing index
    try:
        rows = conn.execute(
            "SELECT tbl_name, sql FROM sqlite_master "
            "WHERE type = 'index' AND name = 'idx_listen_log_event_song'"
        ).fetchall()
    finally:
        conn.close()
    assert len(rows) == 1
    assert rows[0][0] == "listen_log"
    assert "(event, song_id)" in rows[0][1]


def test_open_store_creates_favourites_table(tmp_path):
    conn = open_store(tmp_path / "m.db")
    assert "favourites" in table_names(conn)
    cols = {r[1]: r for r in conn.execute("PRAGMA table_info(favourites)")}
    assert set(cols) == {"song_id", "source"}
    assert cols["song_id"][5] == 1 and cols["source"][5] == 2  # composite primary key
    conn.close()
