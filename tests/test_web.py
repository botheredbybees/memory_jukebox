"""Tests for the Flask blueprint. All data is invented; models, photos and audio are fakes."""

import re
from pathlib import Path

import pytest
from flask import Flask
from flask.testing import FlaskClient

from jukebox import web
from jukebox.llm import ModelUnavailable
from jukebox.match import Weights
from jukebox.photos import FakePhotoSource, PhotoHit, PhotoSourceUnavailable
from jukebox.service import EMBED_DOWN_NOTE, NO_MORE_NOTE, PHOTO_DOWN_NOTE

STATIC = "/jukebox-static"  # the blueprint's static URL; never the host's own /static
AUDIO = b"ID3" + bytes(range(200))  # 203 bytes of pretend mp3


class FakeGen:
    model = "fake-gen"

    def generate_json(self, prompt):
        return {"imagery": ["harbour", "lamp"], "themes": ["longing"]}


class FakeEmb:
    model = "fake-embed"

    def __init__(self, down=False):
        self.down = down

    def embed(self, text):
        if self.down:
            raise ModelUnavailable("down")
        return [0.1, 0.2, 0.3, 0.4]


class DownSource:
    def nearest(self, vector, k):
        raise PhotoSourceUnavailable("down")


def hit(pid, sim=0.9, year=1987, tags=("harbour",), desc="A quay at dusk."):
    return PhotoHit(photo_id=pid, rel_path=f"2019/{pid}.jpg",
                    taken_at=f"{year}-06-15T10:00:00", description=desc,
                    tags=list(tags), similarity=sim)


def photos():
    return FakePhotoSource([hit("p1", 0.9), hit("p2", 0.8)])


def host_photo_url(rel_path):
    return "/photos/" + rel_path


@pytest.fixture
def music_root(tmp_path):
    root = tmp_path / "music"
    root.mkdir()
    return root


class BufferedClient(FlaskClient):
    """Reads each response fully, which also closes the audio file it streams."""

    def open(self, *args, **kwargs):
        kwargs.setdefault("buffered", True)
        return super().open(*args, **kwargs)


def build_app(tmp_path, music_root, *, prefix="", testing=True, **kw):
    kw.setdefault("gen", FakeGen())
    kw.setdefault("emb", FakeEmb())
    kw.setdefault("source", photos())
    kw.setdefault("photo_url", host_photo_url)
    bp = web.make_blueprint(db_path=tmp_path / "music.db", music_root=music_root, **kw)
    app = Flask("host")  # a default host: it has its own /static route
    app.test_client_class = BufferedClient
    app.config.update(TESTING=testing, PROPAGATE_EXCEPTIONS=False)
    app.register_blueprint(bp, url_prefix=prefix or None)
    return app


@pytest.fixture
def client(store, tmp_path, music_root):
    # `store` first: it creates the database the blueprint will open.
    return build_app(tmp_path, music_root).test_client()


def set_audio(store, song_id, value):
    store.execute("UPDATE songs SET audio_path = ? WHERE song_id = ?", (value, song_id))
    store.commit()


def put_audio(music_root, name="a.mp3", data=AUDIO):
    path = music_root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def leaks(resp, *secrets):
    text = resp.get_data().decode("latin-1") + "\n".join(f"{k}: {v}" for k, v in resp.headers)
    return [s for s in secrets if str(s) in text]


# ---- blueprint shape --------------------------------------------------------

def test_blueprint_is_named_jukebox(store, tmp_path, music_root):
    bp = web.make_blueprint(db_path=tmp_path / "music.db", music_root=music_root, gen=FakeGen(),
                            emb=FakeEmb(), source=photos(), photo_url=host_photo_url)
    assert bp.name == "jukebox"


def test_missing_database_stops_registration_and_creates_nothing(tmp_path, music_root):
    missing = tmp_path / "typo" / "music.db"
    with pytest.raises(FileNotFoundError) as info:
        web.make_blueprint(db_path=missing, music_root=music_root, gen=FakeGen(),
                           emb=FakeEmb(), source=photos(), photo_url=host_photo_url)
    assert str(info.value) == "jukebox database not found"  # fixed text: no path in it
    assert not missing.exists() and not missing.parent.exists()


def test_a_directory_is_not_a_database(tmp_path, music_root):
    with pytest.raises(FileNotFoundError):
        web.make_blueprint(db_path=music_root, music_root=music_root, gen=FakeGen(),
                           emb=FakeEmb(), source=photos(), photo_url=host_photo_url)


# ---- /api/songs -------------------------------------------------------------

def test_songs_endpoint_returns_matches(store, client):
    resp = client.get("/api/songs?q=harbour")
    assert resp.status_code == 200
    assert resp.is_json
    songs = resp.get_json()["songs"]
    assert [s["song_id"] for s in songs] == [1]
    assert set(songs[0]) == {"song_id", "title", "artist", "album", "release_year", "has_lyrics",
                             "favourite"}
    assert songs[0]["title"] == "Harbour Lights"


def test_songs_empty_query_is_empty_list(store, client):
    assert client.get("/api/songs?q=").get_json() == {"songs": []}
    assert client.get("/api/songs").get_json() == {"songs": []}


def test_songs_limit_applies(store, client):
    songs = client.get("/api/songs?q=a&limit=2").get_json()["songs"]
    assert len(songs) == 2


@pytest.mark.parametrize("limit", ["abc", "1.5", "", "1e3"])
def test_songs_bad_limit_is_400(store, client, limit):
    resp = client.get(f"/api/songs?q=a&limit={limit}")
    assert resp.status_code == 400
    assert "error" in resp.get_json()


# ---- /api/favourites --------------------------------------------------------

def add_favourites(store, *ids):
    store.executemany("INSERT INTO favourites (song_id, source) VALUES (?, 'list')",
                      [(i,) for i in ids])
    store.commit()


def test_favourites_endpoint_returns_songs_and_total(store, client):
    add_favourites(store, 1, 2, 5)
    resp = client.get("/api/favourites")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["total"] == 3
    assert [s["song_id"] for s in body["songs"]] == [2, 1, 5]
    assert all(s["favourite"] is True for s in body["songs"])
    page = client.get("/api/favourites?limit=1&offset=1").get_json()
    assert len(page["songs"]) == 1 and page["total"] == 3
    assert page["songs"][0]["song_id"] == body["songs"][1]["song_id"]
    found = client.get("/api/favourites?q=harbour").get_json()
    assert [s["song_id"] for s in found["songs"]] == [1] and found["total"] == 1


def test_favourites_endpoint_empty(store, client):
    assert client.get("/api/favourites").get_json() == {"songs": [], "total": 0}


@pytest.mark.parametrize("query", [
    "limit=abc", "limit=1.5", "limit=", "limit=1e3", "offset=abc", "offset=-1", "offset=",
    "offset=1.5", "limit=-1", "limit=%2B5", "limit=%205", "offset=1_0", "limit=%D9%A5",
])
def test_favourites_endpoint_rejects_bad_numbers_with_400(store, client, query):
    resp = client.get(f"/api/favourites?{query}")
    assert resp.status_code == 400
    assert "error" in resp.get_json()


def test_favourites_endpoint_huge_offset_is_an_empty_page(store, client):
    add_favourites(store, 1)
    resp = client.get("/api/favourites?offset=" + "9" * 40)
    assert resp.status_code == 200
    assert resp.get_json() == {"songs": [], "total": 1}


@pytest.mark.parametrize("query", [
    "offset=0", "limit=0", "offset=000", "limit=50&offset=0", "limit=000&offset=000",
])
def test_favourites_endpoint_accepts_zero(store, client, query):
    add_favourites(store, 1, 2)
    resp = client.get(f"/api/favourites?{query}")
    assert resp.status_code == 200
    assert resp.get_json()["total"] == 2
    if query.startswith("limit=0") or query.startswith("limit=000"):
        assert len(resp.get_json()["songs"]) == 1  # clamped to 1


def test_favourites_endpoint_serves_the_urls_the_page_builds(store, client):
    add_favourites(store, 1, 2, 5)
    first = client.get("/api/favourites?limit=50&offset=0")  # first click of My favourites
    assert first.status_code == 200
    assert len(first.get_json()["songs"]) == 3
    second = client.get("/api/favourites?limit=50&offset=50")  # "Show more" after 50 rows
    assert second.status_code == 200
    assert second.get_json() == {"songs": [], "total": 3}


def test_favourites_endpoint_huge_numbers_are_capped_not_errors(store, client):
    add_favourites(store, 1)
    for query in ("offset=99999999999999999999999", "offset=" + "9" * 5000,
                  "limit=99999999999999999999999&offset=0"):
        resp = client.get(f"/api/favourites?{query}")
        assert resp.status_code == 200, query
        assert resp.get_json()["total"] == 1


def test_favourites_endpoint_is_no_store(store, client):
    resp = client.get("/api/favourites")
    assert resp.headers["Cache-Control"] == "no-store"
    assert resp.headers["X-Content-Type-Options"] == "nosniff"


def test_page_has_favourites_button(store, client):
    html = client.get("/").get_data(as_text=True)
    assert 'id="favourites-button"' in html
    assert "My favourites" in html
    assert 'id="more-button"' in html


def test_script_calls_the_favourites_endpoint():
    script = (Path(web.__file__).parent / "static" / "jukebox.js").read_text()
    assert "api/favourites" in script
    assert "innerHTML" not in script


# ---- /api/pick --------------------------------------------------------------

def post(client, path, body, **kw):
    return client.post(path, json=body, **kw)


def test_pick_returns_photo_urls_reasons_and_confidence(store, client):
    resp = post(client, "/api/pick", {"song_id": 1})
    assert resp.status_code == 200
    data = resp.get_json()
    assert set(data) == {"song", "tier", "note", "matches"}
    assert data["song"]["title"] == "Harbour Lights"
    assert data["note"] is None
    assert len(data["matches"]) == 2
    for m in data["matches"]:
        assert set(m) == {"photo_url", "photo_id", "taken_at", "description", "score",
                          "reason", "confidence", "edit_url"}
        assert m["photo_url"] == f"/photos/2019/{m['photo_id']}.jpg"
        assert m["confidence"] in ("high", "low")
        assert isinstance(m["reason"], list) and all(isinstance(w, str) for w in m["reason"])
        assert isinstance(m["score"], float)
        assert m["score"] == round(m["score"], 4)
        assert m["description"] == "A quay at dusk."
        assert m["taken_at"].startswith("1987-06-15")
    assert {m["photo_id"] for m in data["matches"]} == {"p1", "p2"}


def test_pick_uses_the_host_photo_url_callable(store, tmp_path, music_root):
    seen = []

    def url(rel):
        seen.append(rel)
        return "https://cdn.invalid/" + rel.upper()  # a host may return anything

    app = build_app(tmp_path, music_root, photo_url=url)
    data = post(app.test_client(), "/api/pick", {"song_id": 1}).get_json()
    assert sorted(seen) == ["2019/p1.jpg", "2019/p2.jpg"]
    assert {m["photo_url"] for m in data["matches"]} == {
        "https://cdn.invalid/2019/P1.JPG", "https://cdn.invalid/2019/P2.JPG"}


def test_pick_photo_url_failure_is_502_without_detail(store, tmp_path, music_root):
    def url(rel):
        raise RuntimeError("signing key at /secret/place")

    resp = post(build_app(tmp_path, music_root, photo_url=url).test_client(),
                "/api/pick", {"song_id": 1})
    assert resp.status_code == 502
    assert resp.get_json() == {"error": "photo link unavailable"}


def seven_hits_source():
    return FakePhotoSource([hit("p1", 0.9), hit("p2", 0.8), hit("p3", 0.7)])


def test_pick_drops_only_the_photo_whose_link_fails(store, tmp_path, music_root):
    def url(rel):
        if rel.endswith("p2.jpg"):
            raise RuntimeError("signing key at /secret/place")
        return "/photos/" + rel

    app = build_app(tmp_path, music_root, photo_url=url, source=seven_hits_source())
    resp = post(app.test_client(), "/api/pick", {"song_id": 1})
    assert resp.status_code == 200
    ids = [m["photo_id"] for m in resp.get_json()["matches"]]
    assert sorted(ids) == ["p1", "p3"]
    assert leaks(resp, "secret", "RuntimeError") == []


def test_pick_with_every_link_failing_is_still_502(store, tmp_path, music_root):
    def url(rel):
        raise RuntimeError("signing key at /secret/place")

    resp = post(build_app(tmp_path, music_root, photo_url=url,
                          source=seven_hits_source()).test_client(), "/api/pick", {"song_id": 1})
    assert resp.status_code == 502
    assert resp.get_json() == {"error": "photo link unavailable"}


def test_pick_with_an_empty_rel_path_sends_a_null_url_and_does_not_ask_the_host(
        store, tmp_path, music_root):
    seen = []

    def url(rel):
        seen.append(rel)
        return "/photos/" + rel

    nameless = PhotoHit(photo_id="p9", rel_path="", taken_at="1987-06-15T10:00:00",
                        description="No file name.", tags=["harbour"], similarity=0.95)
    source = FakePhotoSource([nameless, hit("p1", 0.9)])
    resp = post(build_app(tmp_path, music_root, photo_url=url, source=source).test_client(),
                "/api/pick", {"song_id": 1})
    assert resp.status_code == 200
    by_id = {m["photo_id"]: m for m in resp.get_json()["matches"]}
    assert set(by_id) == {"p9", "p1"}
    assert by_id["p9"]["photo_url"] is None and by_id["p9"]["description"] == "No file name."
    assert by_id["p1"]["photo_url"] == "/photos/2019/p1.jpg"
    assert "" not in seen


def test_pick_with_only_an_empty_rel_path_is_not_a_502(store, tmp_path, music_root):
    nameless = PhotoHit(photo_id="p9", rel_path="", taken_at=None, description="x",
                        tags=["harbour"], similarity=0.95)
    resp = post(build_app(tmp_path, music_root, source=FakePhotoSource([nameless])).test_client(),
                "/api/pick", {"song_id": 1})
    assert resp.status_code == 200
    assert resp.get_json()["matches"][0]["photo_url"] is None


# ---- the edit link (edit_url) -----------------------------------------------

def host_edit_url(rel_path):
    return "/open-in-photos?path=" + rel_path


def test_pick_includes_edit_url_from_the_host_function(store, tmp_path, music_root):
    app = build_app(tmp_path, music_root, edit_url=host_edit_url)
    resp = post(app.test_client(), "/api/pick", {"song_id": 1})
    assert resp.status_code == 200
    by_id = {m["photo_id"]: m for m in resp.get_json()["matches"]}
    assert by_id["p1"]["edit_url"] == "/open-in-photos?path=2019/p1.jpg"
    assert by_id["p2"]["edit_url"] == "/open-in-photos?path=2019/p2.jpg"


def test_edit_url_is_null_when_no_function_is_given(store, client):
    matches = post(client, "/api/pick", {"song_id": 1}).get_json()["matches"]
    assert len(matches) == 2
    assert all("edit_url" in m and m["edit_url"] is None for m in matches)


@pytest.mark.parametrize("outcome", ["raises", "none", "int", "bytes", "list", "empty"])
def test_edit_url_failure_keeps_the_photo_and_gives_null(store, tmp_path, music_root, outcome):
    def edit(rel):
        if outcome == "raises":
            raise RuntimeError("immich key at /secret/place")
        return {"none": None, "int": 7, "bytes": b"/x", "list": ["/x"], "empty": ""}[outcome]

    app = build_app(tmp_path, music_root, edit_url=edit)
    resp = post(app.test_client(), "/api/pick", {"song_id": 1})
    assert resp.status_code == 200
    matches = resp.get_json()["matches"]
    assert sorted(m["photo_id"] for m in matches) == ["p1", "p2"]  # nothing dropped
    assert all(m["edit_url"] is None for m in matches)
    assert all(m["photo_url"] for m in matches)
    assert leaks(resp, "secret", "RuntimeError", "immich") == []


def test_edit_url_failure_for_one_photo_leaves_the_others_alone(store, tmp_path, music_root):
    def edit(rel):
        if rel.endswith("p2.jpg"):
            raise RuntimeError("boom")
        return "/open-in-photos?path=" + rel

    app = build_app(tmp_path, music_root, edit_url=edit, source=seven_hits_source())
    by_id = {m["photo_id"]: m for m in
             post(app.test_client(), "/api/pick", {"song_id": 1}).get_json()["matches"]}
    assert set(by_id) == {"p1", "p2", "p3"}
    assert by_id["p2"]["edit_url"] is None
    assert by_id["p1"]["edit_url"] == "/open-in-photos?path=2019/p1.jpg"
    assert by_id["p3"]["edit_url"] == "/open-in-photos?path=2019/p3.jpg"


def test_edit_url_is_called_with_the_photos_rel_path(store, tmp_path, music_root):
    seen = []

    def edit(rel):
        seen.append(rel)
        return "/o?p=" + rel

    nameless = PhotoHit(photo_id="p9", rel_path="", taken_at=None, description="No file name.",
                        tags=["harbour"], similarity=0.95)
    source = FakePhotoSource([nameless, hit("p1", 0.9), hit("p2", 0.8)])
    resp = post(build_app(tmp_path, music_root, edit_url=edit, source=source).test_client(),
                "/api/pick", {"song_id": 1})
    assert resp.status_code == 200
    by_id = {m["photo_id"]: m for m in resp.get_json()["matches"]}
    assert sorted(seen) == ["2019/p1.jpg", "2019/p2.jpg"]  # never called for the empty rel_path
    assert by_id["p9"]["edit_url"] is None and by_id["p9"]["photo_url"] is None
    assert by_id["p1"]["edit_url"] == "/o?p=2019/p1.jpg"


def test_edit_url_failure_does_not_rescue_a_failing_photo_url(store, tmp_path, music_root):
    # photo_url still drops its photo; edit_url is independent of it
    def url(rel):
        raise RuntimeError("signing key at /secret/place")

    app = build_app(tmp_path, music_root, photo_url=url, edit_url=host_edit_url)
    resp = post(app.test_client(), "/api/pick", {"song_id": 1})
    assert resp.status_code == 502 and resp.get_json() == {"error": "photo link unavailable"}


def test_pick_photo_source_down_gives_note_and_empty_matches(store, tmp_path, music_root):
    resp = post(build_app(tmp_path, music_root, source=DownSource()).test_client(),
                "/api/pick", {"song_id": 1})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["matches"] == []
    assert data["note"] == PHOTO_DOWN_NOTE


def test_pick_embedder_down_gives_note_and_empty_matches(store, tmp_path, music_root):
    resp = post(build_app(tmp_path, music_root, emb=FakeEmb(down=True)).test_client(),
                "/api/pick", {"song_id": 1})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["matches"] == []
    assert data["note"] == EMBED_DOWN_NOTE


def test_pick_unknown_song_is_404(store, client):
    resp = post(client, "/api/pick", {"song_id": 999})
    assert resp.status_code == 404
    assert resp.get_json() == {"error": "unknown song"}


def test_pick_passes_weights_through(store, tmp_path, music_root):
    app = build_app(tmp_path, music_root, weights=Weights(similarity=0.0, era=0.0, drift=0.0))
    data = post(app.test_client(), "/api/pick", {"song_id": 1}).get_json()
    assert all(m["score"] == 0.0 for m in data["matches"])


# ---- /api/pick: exclude, k and feedback ---------------------------------------

def five_photo_app(tmp_path, music_root, **kw):
    """Five photos, similarity 0.9 down to 0.5; no drift, so the order is fixed."""
    source = FakePhotoSource([hit(f"p{i}", 0.9 - 0.1 * (i - 1)) for i in range(1, 6)])
    return build_app(tmp_path, music_root, source=source, weights=Weights(drift=0.0), **kw)


def pick_ids(client, body):
    resp = post(client, "/api/pick", body)
    assert resp.status_code == 200
    return [m["photo_id"] for m in resp.get_json()["matches"]]


def test_pick_accepts_exclude_and_k(store, tmp_path, music_root):
    client = five_photo_app(tmp_path, music_root).test_client()
    assert pick_ids(client, {"song_id": 1}) == ["p1", "p2", "p3", "p4", "p5"]
    assert pick_ids(client, {"song_id": 1, "exclude": ["p1", "p3"]}) == ["p2", "p4", "p5"]
    assert pick_ids(client, {"song_id": 1, "k": 2}) == ["p1", "p2"]
    assert pick_ids(client, {"song_id": 1, "exclude": ["p1"], "k": 2}) == ["p2", "p3"]
    # Ids that match nothing, and an empty or null exclude, change nothing.
    assert pick_ids(client, {"song_id": 1, "exclude": ["nope"], "k": 1}) == ["p1"]
    assert pick_ids(client, {"song_id": 1, "exclude": []}) == ["p1", "p2", "p3", "p4", "p5"]
    assert pick_ids(client, {"song_id": 1, "exclude": None}) == ["p1", "p2", "p3", "p4", "p5"]


@pytest.mark.parametrize("k", [1, 48])
def test_pick_accepts_the_k_limits(store, client, k):
    assert post(client, "/api/pick", {"song_id": 1, "k": k}).status_code == 200


def test_pick_accepts_the_largest_allowed_exclude(store, client):
    exclude = ["x" * 200] + [f"id{i}" for i in range(999)]
    assert len(exclude) == 1000
    assert post(client, "/api/pick", {"song_id": 1, "exclude": exclude}).status_code == 200


def test_pick_says_no_more_photos_when_exclude_leaves_nothing(store, client):
    resp = post(client, "/api/pick", {"song_id": 1, "exclude": ["p1", "p2"]})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["matches"] == []
    assert data["note"] == NO_MORE_NOTE == "No more photos for this song."


@pytest.mark.parametrize("extra", [
    {"exclude": "p1"}, {"exclude": 5}, {"exclude": True}, {"exclude": {"a": "b"}},
    {"exclude": [1]}, {"exclude": ["a", None]}, {"exclude": [["a"]]}, {"exclude": [True]},
    {"exclude": ["a", {"id": "b"}]},
    {"exclude": ["x" * 201]},
    {"exclude": [f"id{i}" for i in range(1001)]},
    {"k": True}, {"k": False}, {"k": "5"}, {"k": 0}, {"k": 49}, {"k": -1}, {"k": 1.5},
    {"k": 2.0}, {"k": None}, {"k": [3]},
    {"exclude": ["p1"], "k": 49},
    {"exclude": 7, "k": 3},
])
def test_pick_rejects_bad_exclude_and_bad_k_with_400(store, client, extra):
    resp = post(client, "/api/pick", {"song_id": 1, **extra})
    assert resp.status_code == 400
    error = resp.get_json()["error"]
    assert isinstance(error, str) and ("exclude" in error or "k " in error)


def test_pick_with_a_bad_exclude_does_not_reach_the_matcher(store, tmp_path, music_root,
                                                            monkeypatch):
    def boom(*a, **kw):
        raise AssertionError("pick_song must not be called")

    monkeypatch.setattr(web, "pick_song", boom)
    app = build_app(tmp_path, music_root, testing=False)
    assert post(app.test_client(), "/api/pick",
                {"song_id": 1, "exclude": [1]}).status_code == 400


def test_pick_default_k_is_24(store, tmp_path, music_root):
    source = FakePhotoSource([hit(f"p{i}", 0.9 - 0.01 * i) for i in range(40)])
    app = build_app(tmp_path, music_root, source=source)
    assert len(pick_ids(app.test_client(), {"song_id": 1})) == 24
    assert len(pick_ids(app.test_client(), {"song_id": 1, "k": 48})) == 40
    assert len(pick_ids(app.test_client(), {"song_id": 1, "k": 5})) == 5


def test_pick_honours_hides_and_votes_logged_through_the_api(store, tmp_path, music_root):
    client = five_photo_app(tmp_path, music_root).test_client()

    post(client, "/api/log", {"song_id": 2, "event": "hide", "photo_id": "p1"})
    assert pick_ids(client, {"song_id": 1})[0] == "p2"  # hidden under song 2, gone for song 1
    assert "p1" not in pick_ids(client, {"song_id": 3, "k": 48})

    post(client, "/api/log", {"song_id": 1, "event": "unhide", "photo_id": "p1"})
    assert pick_ids(client, {"song_id": 3})[0] == "p1"

    post(client, "/api/log", {"song_id": 1, "event": "thumb_down", "photo_id": "p2"})
    assert "p2" not in pick_ids(client, {"song_id": 1})
    assert "p2" in pick_ids(client, {"song_id": 3})  # a thumb down belongs to one song

    post(client, "/api/log", {"song_id": 1, "event": "thumb_up", "photo_id": "p5"})
    assert pick_ids(client, {"song_id": 1})[0] == "p5"  # liked: first next time
    assert pick_ids(client, {"song_id": 3})[0] == "p1"


def test_programming_errors_are_not_swallowed_or_leaked(store, tmp_path, music_root, monkeypatch):
    def boom(*a, **kw):
        raise RuntimeError(f"secret detail {music_root}")

    monkeypatch.setattr(web, "pick_song", boom)
    app = build_app(tmp_path, music_root, testing=False)
    resp = post(app.test_client(), "/api/pick", {"song_id": 1})
    assert resp.status_code == 500
    assert leaks(resp, "secret detail", music_root, tmp_path, "Traceback", "RuntimeError") == []


@pytest.mark.parametrize("exc", [KeyError("x"), IndexError("x"), LookupError("x")])
def test_stray_lookup_errors_are_not_a_404(store, tmp_path, monkeypatch, music_root, exc):
    def boom(*a, **kw):
        raise exc

    monkeypatch.setattr(web, "pick_song", boom)
    app = build_app(tmp_path, music_root, testing=False)
    resp = post(app.test_client(), "/api/pick", {"song_id": 1})
    assert resp.status_code == 500


# ---- bad request bodies -----------------------------------------------------

@pytest.mark.parametrize("path", ["/api/pick", "/api/log"])
def test_post_without_json_content_type_is_415(store, client, path):
    for kwargs in ({"data": '{"song_id": 1, "event": "play"}'},
                   {"data": {"song_id": "1", "event": "play"}},
                   {"data": '{"song_id": 1}', "content_type": "text/plain"}):
        resp = client.post(path, **kwargs)
        assert resp.status_code == 415
        assert resp.get_json() == {"error": "JSON body required"}
    assert store.execute("SELECT COUNT(*) FROM listen_log").fetchone()[0] == 0


@pytest.mark.parametrize("path", ["/api/pick", "/api/log"])
@pytest.mark.parametrize("body", [
    {}, {"song_id": "1"}, {"song_id": True}, {"song_id": False}, {"song_id": None},
    {"song_id": 1.0}, {"song_id": 1.5}, {"song_id": [1]}, {"song_id": 2 ** 70},
    [1], "text", 5,
])
def test_bad_song_id_is_400(store, client, path, body):
    if path == "/api/log" and isinstance(body, dict):
        body = {**body, "event": "play"}
    resp = post(client, path, body)
    assert resp.status_code == 400
    assert isinstance(resp.get_json()["error"], str)
    assert store.execute("SELECT COUNT(*) FROM listen_log").fetchone()[0] == 0


@pytest.mark.parametrize("path", ["/api/pick", "/api/log"])
@pytest.mark.parametrize("raw", ["{not json", "null", "", "\xff"])
def test_malformed_json_is_400(client, path, raw):
    resp = client.post(path, data=raw, content_type="application/json")
    assert resp.status_code == 400
    assert isinstance(resp.get_json()["error"], str)


# ---- /api/log ---------------------------------------------------------------

def test_log_records_event(store, client):
    resp = post(client, "/api/log", {"song_id": 1, "event": "thumb_up", "photo_id": "p1"})
    assert resp.status_code == 200
    assert resp.get_json() == {"ok": True}
    post(client, "/api/log", {"song_id": 2, "event": "play"})
    rows = store.execute("SELECT song_id, event, photo_id FROM listen_log ORDER BY id").fetchall()
    assert rows == [(1, "thumb_up", "p1"), (2, "play", None)]


def test_log_accepts_hide_and_unhide(store, client):
    for event in ("hide", "unhide"):
        resp = post(client, "/api/log", {"song_id": 1, "event": event, "photo_id": "p1"})
        assert resp.status_code == 200
        assert resp.get_json() == {"ok": True}
    rows = store.execute("SELECT song_id, event, photo_id FROM listen_log ORDER BY id").fetchall()
    assert rows == [(1, "hide", "p1"), (1, "unhide", "p1")]


@pytest.mark.parametrize("event", ["hide", "unhide", "thumb_up", "thumb_down"])
def test_log_rejects_hide_unhide_and_thumbs_without_a_photo_id(store, client, event):
    for extra in ({}, {"photo_id": None}, {"photo_id": ""}):
        resp = post(client, "/api/log", {"song_id": 1, "event": event, **extra})
        assert resp.status_code == 400
        assert isinstance(resp.get_json()["error"], str)
    assert store.execute("SELECT COUNT(*) FROM listen_log").fetchone()[0] == 0


@pytest.mark.parametrize("event", ["play", "star", "skip"])
def test_log_still_needs_no_photo_id_for_play_star_and_skip(store, client, event):
    for extra in ({}, {"photo_id": None}):
        resp = post(client, "/api/log", {"song_id": 1, "event": event, **extra})
        assert resp.status_code == 200


def test_log_rejects_unknown_event_with_400(store, client):
    resp = post(client, "/api/log", {"song_id": 1, "event": "explode"})
    assert resp.status_code == 400
    assert resp.get_json() == {"error": "invalid log event"}
    assert store.execute("SELECT COUNT(*) FROM listen_log").fetchone()[0] == 0


@pytest.mark.parametrize("extra", [{}, {"event": 5}, {"event": None}, {"event": ["play"]}])
def test_log_bad_event_type_is_400(store, client, extra):
    resp = post(client, "/api/log", {"song_id": 1, **extra})
    assert resp.status_code == 400


@pytest.mark.parametrize("photo_id", [5, True, ["p"], {"a": 1}, "x" * 500])
def test_log_bad_photo_id_is_400(store, client, photo_id):
    resp = post(client, "/api/log", {"song_id": 1, "event": "thumb_up", "photo_id": photo_id})
    assert resp.status_code == 400


def test_log_unknown_song_is_404(store, client):
    resp = post(client, "/api/log", {"song_id": 999, "event": "play"})
    assert resp.status_code == 404
    assert resp.get_json() == {"error": "unknown song"}


def test_log_value_error_message_is_generic(store, tmp_path, music_root, monkeypatch):
    def refuse(*a, **kw):
        raise ValueError(f"secret {music_root}")

    monkeypatch.setattr(web, "record_event", refuse)
    resp = post(build_app(tmp_path, music_root).test_client(), "/api/log",
                {"song_id": 1, "event": "play"})
    assert resp.status_code == 400
    assert resp.get_json() == {"error": "invalid log event"}


# ---- /api/audio -------------------------------------------------------------

def test_audio_supports_range_requests(store, client, music_root):
    path = put_audio(music_root)
    set_audio(store, 1, str(path))
    full = client.get("/api/audio/1")
    assert full.status_code == 200
    assert full.headers["Accept-Ranges"] == "bytes"
    assert full.headers["Content-Type"] == "audio/mpeg"
    assert full.data == AUDIO
    part = client.get("/api/audio/1", headers={"Range": "bytes=10-19"})
    assert part.status_code == 206
    assert part.headers["Content-Range"] == f"bytes 10-19/{len(AUDIO)}"
    assert part.data == AUDIO[10:20]
    tail = client.get("/api/audio/1", headers={"Range": "bytes=200-"})
    assert tail.status_code == 206
    assert tail.data == AUDIO[200:]


def test_audio_unsatisfiable_range_is_416(store, client, music_root):
    set_audio(store, 1, str(put_audio(music_root)))
    resp = client.get("/api/audio/1", headers={"Range": "bytes=9999-"})
    assert resp.status_code == 416


def test_audio_unknown_song_is_404(store, client):
    resp = client.get("/api/audio/999")
    assert resp.status_code == 404
    assert resp.get_json() == {"error": "unknown song"}


def test_audio_null_path_is_404(store, client):
    resp = client.get("/api/audio/1")
    assert resp.status_code == 404
    assert resp.get_json() == {"error": "unknown song"}


def test_audio_relative_path_is_read_from_music_root(store, client, music_root):
    put_audio(music_root, "Band/Album/01 Song.mp3")
    set_audio(store, 1, "Band/Album/01 Song.mp3")
    resp = client.get("/api/audio/1")
    assert resp.status_code == 200
    assert resp.data == AUDIO


def test_audio_uppercase_extension_is_allowed(store, client, music_root):
    set_audio(store, 1, str(put_audio(music_root, "LOUD.MP3")))
    assert client.get("/api/audio/1").status_code == 200


def test_audio_m4a_and_unknown_audio_types(store, client, music_root):
    set_audio(store, 1, str(put_audio(music_root, "a.m4a")))
    set_audio(store, 2, str(put_audio(music_root, "b.ape")))
    assert client.get("/api/audio/1").headers["Content-Type"] == "audio/mp4"
    assert client.get("/api/audio/2").headers["Content-Type"] == "application/octet-stream"


def test_audio_does_not_expose_the_file_name(store, client, music_root):
    set_audio(store, 1, str(put_audio(music_root, "private name.mp3")))
    resp = client.get("/api/audio/1")
    assert leaks(resp, "private name", music_root) == []


def reject_all(monkeypatch):
    """Make any attempt to send a file fail the request, so a 404 proves it was not opened."""
    def boom(*a, **kw):
        raise AssertionError("a file was opened")

    monkeypatch.setattr(web, "send_file", boom)


def assert_plain_404(resp, tmp_path, music_root):
    assert resp.status_code == 404
    assert resp.get_json() == {"error": "unknown song"}
    assert leaks(resp, tmp_path, music_root, "outside", "secret") == []


def test_audio_rejects_path_outside_music_root(store, client, tmp_path, music_root, monkeypatch):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.mp3").write_bytes(AUDIO)
    (tmp_path / "outside.mp3").write_bytes(AUDIO)
    reject_all(monkeypatch)

    # 1. a relative path climbing out of the root
    set_audio(store, 1, "../outside.mp3")
    assert_plain_404(client.get("/api/audio/1"), tmp_path, music_root)
    # 2. an absolute path elsewhere
    set_audio(store, 2, str(outside / "secret.mp3"))
    assert_plain_404(client.get("/api/audio/2"), tmp_path, music_root)
    # 3. a symlink inside the root that points out of it
    link = music_root / "link.mp3"
    try:
        link.symlink_to(outside / "secret.mp3")
    except (OSError, NotImplementedError):
        pytest.skip("this platform cannot create symlinks")
    set_audio(store, 3, str(link))
    assert_plain_404(client.get("/api/audio/3"), tmp_path, music_root)
    # 4. a symlinked directory inside the root, reached by a relative path
    (music_root / "dirlink").symlink_to(outside)
    set_audio(store, 4, "dirlink/secret.mp3")
    assert_plain_404(client.get("/api/audio/4"), tmp_path, music_root)


def test_audio_dotdot_is_judged_after_resolving(
        store, client, tmp_path, music_root, monkeypatch):
    put_audio(music_root, "sub/a.mp3")
    set_audio(store, 1, "sub/../sub/a.mp3")  # normalises to a file inside the root: served
    assert client.get("/api/audio/1").status_code == 200
    reject_all(monkeypatch)
    set_audio(store, 2, "sub/../../music_evil.mp3")
    assert_plain_404(client.get("/api/audio/2"), tmp_path, music_root)


def test_audio_rejects_sibling_folder_sharing_the_root_prefix(
        store, client, tmp_path, music_root, monkeypatch):
    sibling = tmp_path / "music2"  # "/x/music2" starts with "/x/music" as text
    sibling.mkdir()
    (sibling / "a.mp3").write_bytes(AUDIO)
    reject_all(monkeypatch)
    set_audio(store, 1, str(sibling / "a.mp3"))
    assert_plain_404(client.get("/api/audio/1"), tmp_path, music_root)


def test_audio_rejects_directory(store, client, tmp_path, music_root, monkeypatch):
    (music_root / "folder.mp3").mkdir()
    reject_all(monkeypatch)
    set_audio(store, 1, str(music_root / "folder.mp3"))
    assert_plain_404(client.get("/api/audio/1"), tmp_path, music_root)


def test_audio_rejects_non_audio_extension(store, client, tmp_path, music_root, monkeypatch):
    for i, name in enumerate(["notes.txt", "noext", "page.html", "a.mp3.txt"], start=1):
        put_audio(music_root, name)
        set_audio(store, i, str(music_root / name))
    reject_all(monkeypatch)
    for i in range(1, 5):
        assert_plain_404(client.get(f"/api/audio/{i}"), tmp_path, music_root)


def test_audio_rejects_symlink_to_non_audio_inside_root(
        store, client, tmp_path, music_root, monkeypatch):
    put_audio(music_root, "notes.txt")
    link = music_root / "nice.mp3"
    try:
        link.symlink_to(music_root / "notes.txt")
    except (OSError, NotImplementedError):
        pytest.skip("this platform cannot create symlinks")
    set_audio(store, 1, str(link))
    reject_all(monkeypatch)
    assert_plain_404(client.get("/api/audio/1"), tmp_path, music_root)


def test_audio_nonexistent_file_is_404(store, client, tmp_path, music_root):
    set_audio(store, 1, str(music_root / "gone.mp3"))
    set_audio(store, 2, "also/gone.mp3")
    for i in (1, 2):
        assert_plain_404(client.get(f"/api/audio/{i}"), tmp_path, music_root)


def test_audio_odd_stored_values_are_404(store, client, tmp_path, music_root):
    set_audio(store, 1, "")
    set_audio(store, 2, "bad\x00name.mp3")
    set_audio(store, 3, b"blob.mp3")
    for i in (1, 2, 3):
        assert_plain_404(client.get(f"/api/audio/{i}"), tmp_path, music_root)


def test_audio_never_writes_under_the_music_root(store, client, music_root):
    set_audio(store, 1, str(put_audio(music_root)))
    before = sorted((p.name, p.stat().st_mtime_ns) for p in music_root.rglob("*"))
    client.get("/api/audio/1")
    client.get("/api/audio/1", headers={"Range": "bytes=0-9"})
    assert sorted((p.name, p.stat().st_mtime_ns) for p in music_root.rglob("*")) == before


# ---- headers ----------------------------------------------------------------

def test_api_responses_are_no_store_and_nosniff(store, client, music_root):
    set_audio(store, 1, str(put_audio(music_root)))
    responses = [
        client.get("/api/songs?q=harbour"),
        client.get("/api/songs?q=a&limit=x"),
        post(client, "/api/pick", {"song_id": 1}),
        post(client, "/api/pick", {"song_id": 999}),
        client.post("/api/pick", data="x"),
        post(client, "/api/log", {"song_id": 1, "event": "play"}),
        client.get("/api/audio/1"),
        client.get("/api/audio/1", headers={"Range": "bytes=0-4"}),
        client.get("/api/audio/999"),
    ]
    for resp in responses:
        assert resp.headers["Cache-Control"] == "no-store"
        assert resp.headers["X-Content-Type-Options"] == "nosniff"


def test_page_and_static_are_nosniff(client):
    for path in ("/", f"{STATIC}/jukebox.js", f"{STATIC}/jukebox.css"):
        assert client.get(path).headers["X-Content-Type-Options"] == "nosniff"


def test_headers_do_not_touch_the_host_apps_other_routes(tmp_path, music_root, store):
    app = build_app(tmp_path, music_root, prefix="/jukebox")

    @app.route("/other")
    def other():
        return "hi"

    resp = app.test_client().get("/other")
    assert "X-Content-Type-Options" not in resp.headers


# ---- the page and its assets ------------------------------------------------

def test_page_is_html_with_an_audio_element(client):
    resp = client.get("/")
    assert resp.status_code == 200
    assert resp.mimetype == "text/html"
    html = resp.get_data(as_text=True)
    assert "<audio" in html and "controls" in html
    assert 'aria-live="polite"' in html
    assert 'data-base="/"' in html


def test_page_base_follows_the_mount_prefix(store, tmp_path, music_root):
    app = build_app(tmp_path, music_root, prefix="/jukebox")
    resp = app.test_client().get("/jukebox/")
    assert resp.status_code == 200
    assert 'data-base="/jukebox/"' in resp.get_data(as_text=True)
    assert app.test_client().get("/jukebox/api/songs?q=harbour").status_code == 200
    assert app.test_client().get(f"/jukebox{STATIC}/jukebox.js").status_code == 200


def test_page_works_in_a_default_host_mounted_at_the_root(store, tmp_path, music_root):
    """A normal Flask app has its own /static route; the page must not depend on it."""
    bp = web.make_blueprint(db_path=tmp_path / "music.db", music_root=music_root, gen=FakeGen(),
                            emb=FakeEmb(), source=photos(), photo_url=host_photo_url)
    host = Flask(__name__)  # default static folder and route
    host.test_client_class = BufferedClient
    host.register_blueprint(bp)  # root mount, no url_prefix
    client = host.test_client()
    page = client.get("/")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    for name, mimetype in (("jukebox.css", "text/css"), ("jukebox.js", "text/javascript")):
        assert f'"{STATIC}/{name}"' in html
        asset = client.get(f"{STATIC}/{name}")
        assert asset.status_code == 200
        assert asset.mimetype in (mimetype, "application/javascript")
        assert len(asset.data) > 100


def test_static_assets_are_served(client):
    js = client.get(f"{STATIC}/jukebox.js")
    css = client.get(f"{STATIC}/jukebox.css")
    assert js.status_code == 200 and css.status_code == 200
    html = client.get("/").get_data(as_text=True)
    assert f"{STATIC}/jukebox.js" in html and f"{STATIC}/jukebox.css" in html


PACKAGE = Path(web.__file__).parent
FRONT_END = [PACKAGE / "templates" / "jukebox.html",
             PACKAGE / "static" / "jukebox.js",
             PACKAGE / "static" / "jukebox.css"]


@pytest.mark.parametrize("path", FRONT_END, ids=lambda p: p.name)
def test_front_end_has_no_external_urls(path):
    text = path.read_text(encoding="utf-8")
    assert not re.search(r"https?://", text)
    assert "//cdn" not in text and "@import" not in text


def test_js_never_uses_inner_html():
    text = (PACKAGE / "static" / "jukebox.js").read_text(encoding="utf-8")
    assert "innerHTML" not in text
    assert "outerHTML" not in text
    assert "insertAdjacentHTML" not in text
    assert "document.write" not in text
    assert "eval(" not in text


def test_js_has_no_hard_coded_mount_path():
    text = (PACKAGE / "static" / "jukebox.js").read_text(encoding="utf-8")
    assert "/jukebox" not in text


def test_js_guards_repeat_picks_and_handles_audio_errors():
    text = (PACKAGE / "static" / "jukebox.js").read_text(encoding="utf-8")
    assert "song.song_id === songId" in text  # re-picking the loaded song does nothing
    assert 'audio.addEventListener("error"' in text  # a failed audio load is noticed
    assert "!audioFailed" in text  # and the failed song is not logged as skipped


def test_js_lets_a_different_song_through_while_a_pick_is_in_flight():
    text = (PACKAGE / "static" / "jukebox.js").read_text(encoding="utf-8")
    assert "picking =" not in text and "if (picking" not in text  # no guard ignoring all clicks
    assert "++pickToken" in text and "token !== pickToken" in text  # the stale reply is dropped
    assert text.count("token === pickToken") == 1  # a stale failure is not shown either


def test_js_same_song_click_retries_only_after_a_failure():
    text = (PACKAGE / "static" / "jukebox.js").read_text(encoding="utf-8")
    assert "same && !pickFailed && !audioFailed" in text  # a good load is a no-op
    assert "pickFailed = true" in text  # a failed pick makes the next click a retry
    assert "const restartAudio = !retry || audioFailed" in text  # a retry keeps good audio playing


def test_note_element_is_announced_to_screen_readers():
    html = (PACKAGE / "templates" / "jukebox.html").read_text(encoding="utf-8")
    note = re.search(r'<p id="note"[^>]*>', html).group(0)
    assert 'aria-live="polite"' in note and 'role="status"' in note


def test_template_has_the_reel_feedback_buttons():
    html = (PACKAGE / "templates" / "jukebox.html").read_text(encoding="utf-8")
    for element_id in ("hide", "more-photos", "undo-hide", "reel-note"):
        assert re.search(rf'<\w+ [^>]*id="{element_id}"', html), element_id
    assert "hidden" in re.search(r'<button [^>]*id="undo-hide"[^>]*>', html).group(0)
    assert 'aria-live="polite"' in re.search(r'<p [^>]*id="reel-note"[^>]*>', html).group(0)


def test_script_uses_the_new_events_and_exclude():
    text = (PACKAGE / "static" / "jukebox.js").read_text(encoding="utf-8")
    for needle in ('"hide"', '"unhide"', '"thumb_down"', "exclude"):
        assert needle in text, needle
    assert NO_MORE_NOTE in text  # the page compares the server's note to this exact wording
    assert "innerHTML" not in text


def test_template_has_the_edit_link():
    html = (PACKAGE / "templates" / "jukebox.html").read_text(encoding="utf-8")
    link = re.search(r'<a [^>]*id="edit-link"[^>]*>(.*?)</a>', html, re.S)
    assert link, "no #edit-link anchor"
    tag = link.group(0)
    assert re.search(r"\bhidden\b", tag.split(">")[0])  # hidden until a photo has a link
    assert 'target="_blank"' in tag
    assert "noopener" in re.search(r'rel="([^"]*)"', tag).group(1)
    assert "href" not in tag  # the page sets it, only for a safe value
    assert link.group(1).strip() == "Open in Immich"
    assert html.index('id="edit-link"') > html.index('class="controls"')  # in the reel controls


def test_script_sets_the_edit_link_from_the_match():
    text = (PACKAGE / "static" / "jukebox.js").read_text(encoding="utf-8")
    assert "edit_url" in text and "edit-link" in text
    assert "innerHTML" not in text
    assert 'setAttribute("href"' in text  # never `.href =`, and only after the check below
    assert ".href =" not in text and ".href=" not in text
    assert "javascript:" not in text  # a safe-list, not a block-list
    # the check: one leading slash (not "//host" or "/\host"), or http:// or https:// (the
    # front-end URL test forbids the literal text, so the script spells it as a regex)
    assert r"/^(\/(?![\/\\])|https?:\/\/)" in text


# The page's safe-list for the "Open in Immich" href, pinned here so the check does not
# rest on a throwaway harness. JS `$` (no m flag) matches only at the very end; Python's
# matches before a trailing newline too, hence `\Z` in the translation.
EDIT_LINK_LITERAL = r"/^(\/(?![\/\\])|https?:\/\/)[^\t\n\r]*$/"


def edit_link_pattern():
    text = (PACKAGE / "static" / "jukebox.js").read_text(encoding="utf-8")
    found = re.search(r"/\^\(\\/.*?\$/(?=\.test\()", text)  # up to `.test(`: so, no flags
    assert found and found.group(0) == EDIT_LINK_LITERAL, "the page's link safe-list changed"
    body = found.group(0)[1:-1]
    return re.compile(body.replace("\\/", "/")[:-1] + r"\Z")


@pytest.mark.parametrize("url", [
    "//x", "///x", "/\\x", "\\\\x", "/\t/x", "/\nx", "/\rx", "/x\n", "javascript:alert(1)",
    "JAVASCRIPT:x", " /x", "data:text/html,x", "HTTP://x", "https:/x", "", "x",
])
def test_edit_link_safe_list_rejects_hostile_values(url):
    assert not edit_link_pattern().search(url), repr(url)


@pytest.mark.parametrize("url", [
    "/x?y=1", "/jukebox/open-in-immich?path=a%20b.jpg", "https://h/x", "http://h/x",
])
def test_edit_link_safe_list_accepts_site_paths_and_http_addresses(url):
    assert edit_link_pattern().search(url), repr(url)


def test_script_gives_the_edit_link_an_href_only_when_it_is_safe():
    text = (PACKAGE / "static" / "jukebox.js").read_text(encoding="utf-8")
    assert 'removeAttribute("href")' in text  # an unsafe or missing value leaves no href
    assert 'setAttribute("href"' in text


def test_a_removed_photos_image_shows_nothing_at_once():
    # Never show / Thumbs down take the photo's src away, but the <img> fades out for 1.2 s and
    # a src-less <img> shows a broken-image icon and its alt text: the hidden photo's description.
    # The script empties the tag and the alt of that <img> and the stylesheet hides a tag-less one.
    css = (PACKAGE / "static" / "jukebox.css").read_text(encoding="utf-8")
    rule = re.search(r'\.frame img\[data-photo=""\]\s*\{([^}]*)\}', css)
    assert rule, 'no .frame img[data-photo=""] rule'
    assert re.search(r"visibility:\s*hidden", rule.group(1))
    assert re.search(r"transition:\s*none", rule.group(1))  # no fade-out either
    # not a blanket rule: an <img> without src but with a tag is the deliberate fallback (it
    # shows its alt text when a photo has no link or its file fails to load)
    assert ":not([src])" not in css and "img[src]" not in css
    text = (PACKAGE / "static" / "jukebox.js").read_text(encoding="utf-8")
    line = next(l for l in text.splitlines() if "p.dataset.photo === match.photo_id" in l)
    assert 'p.removeAttribute("src")' in line
    assert 'p.alt = ""' in line  # the description cannot leak by any other route
    assert 'p.dataset.photo = ""' in line  # the tag the stylesheet keys on
    assert "next.dataset.photo = match.photo_id" in text  # show() tags the <img> again when it loads a photo


def test_front_end_files_stay_small():
    assert len((PACKAGE / "static" / "jukebox.js").read_text().splitlines()) <= 450


def test_template_interpolates_only_the_base(client):
    template = (PACKAGE / "templates" / "jukebox.html").read_text(encoding="utf-8")
    assert re.findall(r"\{\{(.*?)\}\}", template) == [
        " url_for('jukebox.static', filename='jukebox.css') ", " url_for('jukebox.index') ",
        " url_for('jukebox.static', filename='jukebox.js') ",
    ]
