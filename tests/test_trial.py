"""Tests for the blind model trial. All songs are invented and every model is a fake."""

import json
import os
import stat

import pytest

import jukebox.llm
from jukebox.__main__ import main
from jukebox.llm import ModelUnavailable, UnusableReply
from jukebox.trial import (
    Cell,
    TrialResult,
    label_order,
    pick_favourite_songs,
    pick_random_songs,
    run_trial,
    write_blind_report,
)

MODELS = [
    ("http://host-one.test", "zz-model-one"),
    ("http://host-two.test:11434", "zz-model-two:7b"),
    ("http://host-three.test", "zz-model-three"),
]


class FakeModel:
    """Stands in for GenerateClient: replies with tags built from its own name."""

    def __init__(self, name, *, fail_with=None, reply=None):
        self.name = name
        self.fail_with = fail_with
        self.reply = reply
        self.prompts = []

    def generate_json(self, prompt):
        self.prompts.append(prompt)
        if self.fail_with is not None:
            raise self.fail_with
        if self.reply is not None:
            return self.reply
        word = self.name.rsplit("-", 1)[-1].split(":")[0]  # "one", "two", "three": no model name
        return {"imagery": [f"{word} lamp", "quay"], "themes": [f"{word} longing"]}


def factory(clients=None, **per_model):
    """make_client that returns (and remembers) one FakeModel per model name."""
    made = clients if clients is not None else {}

    def make(host, model):
        made.setdefault(model, FakeModel(model, **per_model.get(model, {})))
        return made[model]

    return make


def add_songs(conn, count, *, first_id=10):
    """Songs with lyrics, ids first_id.., all invented."""
    for i in range(count):
        song_id = first_id + i
        conn.execute(
            "INSERT INTO songs (song_id, title, artist, album, album_folder, release_year, lyrics) "
            "VALUES (?,?,?,?,?,?,?)",
            (song_id, f"Invented Song {song_id}", "Nobody Band", "Album", f"f{song_id}", 1980 + i,
             f"line one of song {song_id}\nline two"),
        )
    conn.commit()


def row_counts(conn):
    tables = ("songs", "song_tags", "song_vectors", "listen_log", "album_reviews")
    return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}


def trial_files(tmp_path):
    return tmp_path / "out" / "report.md", tmp_path / "out" / "key.json"


# ---- the brief's three tests -------------------------------------------------

def test_blind_report_hides_model_names(store, tmp_path):
    result = run_trial(store, [1, 2], MODELS, make_client=factory())
    report, key = trial_files(tmp_path)
    write_blind_report(result, report, key)
    text = report.read_text()
    for host, model in MODELS:
        assert model not in text
        assert host not in text
        assert "host-" not in text
    assert "zz-" not in text
    assert "### A" in text and "### B" in text and "### C" in text
    assert "Harbour Lights" in text


def test_key_file_maps_labels_to_models(store, tmp_path):
    result = run_trial(store, [1], MODELS, make_client=factory(), seed=7)
    report, key = trial_files(tmp_path)
    write_blind_report(result, report, key)
    data = json.loads(key.read_text())
    assert data["seed"] == 7
    assert data["models"] == [
        {"index": 0, "host": MODELS[0][0], "model": MODELS[0][1]},
        {"index": 1, "host": MODELS[1][0], "model": MODELS[1][1]},
        {"index": 2, "host": MODELS[2][0], "model": MODELS[2][1]},
    ]
    labels = data["songs"]["1"]
    assert sorted(labels) == ["A", "B", "C"]
    assert sorted(labels.values()) == [0, 1, 2]
    # the tags under each label in the report belong to the model the key names
    by_label = {s[0]: s for s in report.read_text().split("### ")[1:]}
    own_word = {0: "one lamp", 1: "two lamp", 2: "three lamp"}
    for label, index in labels.items():
        assert own_word[index] in by_label[label]
        assert not any(w in by_label[label] for i, w in own_word.items() if i != index)
    assert set(data["seconds"]["1"]) == {"0", "1", "2"}


def test_trial_continues_when_one_model_is_unavailable(store, tmp_path):
    make = factory(**{"zz-model-two:7b": {"fail_with": ModelUnavailable("down")}})
    result = run_trial(store, [1, 2], MODELS, make_client=make)
    for song in result.songs:
        assert [c.status for c in song.cells] == ["ok", "unavailable", "ok"]
        assert song.cells[0].imagery and song.cells[2].themes
    report, key = trial_files(tmp_path)
    write_blind_report(result, report, key)
    assert report.read_text().count("- unavailable") == 2


# ---- statuses, prompts, errors ------------------------------------------------

def test_unusable_reply_and_empty_parse_are_unusable(store):
    make = factory(**{
        "zz-model-one": {"fail_with": UnusableReply("no json")},
        "zz-model-two:7b": {"reply": {"imagery": [], "themes": []}},
    })
    result = run_trial(store, [1], MODELS, make_client=make)
    assert [c.status for c in result.songs[0].cells] == ["unusable", "unusable", "ok"]


def test_unusable_reply_is_not_reported_as_unavailable(store):
    make = factory(**{"zz-model-one": {"fail_with": UnusableReply("x")}})
    cells = run_trial(store, [1], MODELS, make_client=make).songs[0].cells
    assert cells[0].status == "unusable"


def test_programming_error_propagates(store):
    make = factory(**{"zz-model-two:7b": {"fail_with": RuntimeError("bug")}})
    with pytest.raises(RuntimeError):
        run_trial(store, [1], MODELS, make_client=make)


def test_every_model_gets_the_same_prompt(store):
    made = {}
    run_trial(store, [1, 2], MODELS, make_client=factory(made))
    assert len(made) == 3
    prompts = [m.prompts for m in made.values()]
    assert prompts[0] == prompts[1] == prompts[2]
    assert len(prompts[0]) == 2
    assert "Harbour Lights" in prompts[0][0]


def test_unknown_song_id_raises_key_error(store):
    with pytest.raises(KeyError):
        run_trial(store, [999], MODELS, make_client=factory())


def test_trial_writes_nothing_to_the_database(store, tmp_path):
    before = row_counts(store)
    result = run_trial(store, [1, 2, 3], MODELS, make_client=factory())
    write_blind_report(result, *trial_files(tmp_path))
    assert row_counts(store) == before


# ---- labels -------------------------------------------------------------------

def test_label_order_is_deterministic_for_a_seed():
    assert label_order(5, 12, 3) == label_order(5, 12, 3)
    assert sorted(label_order(5, 12, 3)) == [0, 1, 2]


def test_same_seed_gives_same_key_and_report(store, tmp_path):
    add_songs(store, 6)
    ids = [1, 10, 11, 12, 13, 14, 15]
    keys = []
    for name in ("a", "b"):
        result = run_trial(store, ids, MODELS, make_client=factory(), seed=3)
        report, key = tmp_path / name / "r.md", tmp_path / name / "k.json"
        write_blind_report(result, report, key)
        data = json.loads(key.read_text())
        keys.append(data["songs"])
    assert keys[0] == keys[1]


def test_different_songs_get_different_shuffles(store, tmp_path):
    add_songs(store, 9)
    result = run_trial(store, list(range(10, 19)), MODELS, make_client=factory(), seed=0)
    report, key = trial_files(tmp_path)
    write_blind_report(result, report, key)
    songs = json.loads(key.read_text())["songs"]
    assert len({tuple(sorted(v.items())) for v in songs.values()}) > 1


# ---- report content -----------------------------------------------------------

def test_report_has_no_timings_hosts_or_model_names(store, tmp_path):
    result = run_trial(store, [1], MODELS, make_client=factory())
    for cell in result.songs[0].cells:
        cell.seconds = 123.456
    report, key = trial_files(tmp_path)
    write_blind_report(result, report, key)
    text = report.read_text()
    assert "123" not in text
    assert "second" not in text.lower()
    assert "123.456" in key.read_text()


def test_report_header_and_how_to_judge(store, tmp_path):
    result = run_trial(store, [1], MODELS, make_client=factory())
    report, key = trial_files(tmp_path)
    write_blind_report(result, report, key)
    text = report.read_text()
    assert "separate file" in text
    assert "until the judging is done" in text
    assert "Would I have to redo this? Do the imagery words describe things one could see?" in text
    assert "Anything invented?" in text


def test_report_shows_title_artist_year_tier_and_excerpt(store, tmp_path):
    result = run_trial(store, [1], MODELS, make_client=factory())
    report, key = trial_files(tmp_path)
    write_blind_report(result, report, key)
    text = report.read_text()
    assert "Harbour Lights" in text
    assert "The Paper Lanterns" in text
    assert "1987" in text
    assert "Tier: 1" in text
    assert "Boats come in at dusk / the lamps along the quay" in text


def test_excerpt_is_at_most_300_characters(store):
    long_lyrics = "\n".join(f"a long invented line number {i} of words" for i in range(60))
    store.execute("UPDATE songs SET lyrics = ? WHERE song_id = 1", (long_lyrics,))
    result = run_trial(store, [1], MODELS, make_client=factory())
    excerpt = result.songs[0].excerpt
    assert 0 < len(excerpt) <= 300
    assert "\n" not in excerpt


def test_no_excerpt_when_song_has_no_usable_lyrics(store, tmp_path):
    result = run_trial(store, [2, 3], MODELS, make_client=factory())
    assert [s.excerpt for s in result.songs] == ["", ""]
    assert [s.tier for s in result.songs] == [2, 3]
    report, key = trial_files(tmp_path)
    write_blind_report(result, report, key)
    assert ">" not in report.read_text().replace("###", "")


# ---- writing files ------------------------------------------------------------

def small_result():
    cells = [Cell(0, "ok", ["lamp"], ["longing"], 1.0), Cell(1, "unusable", [], [], 2.0)]
    from jukebox.trial import SongResult
    return TrialResult(0, MODELS[:2], [SongResult(1, "T", "A", None, 1, "", cells)])


def test_refuses_to_overwrite_without_force(tmp_path):
    report, key = trial_files(tmp_path)
    write_blind_report(small_result(), report, key)
    with pytest.raises(FileExistsError) as excinfo:
        write_blind_report(small_result(), report, key)
    assert str(report) in str(excinfo.value)
    assert "Harbour" not in str(excinfo.value)


def test_refuses_when_only_the_key_exists_and_writes_neither(tmp_path):
    report, key = trial_files(tmp_path)
    key.parent.mkdir()
    key.write_text("old")
    with pytest.raises(FileExistsError) as excinfo:
        write_blind_report(small_result(), report, key)
    assert str(key) in str(excinfo.value)
    assert not report.exists()
    assert key.read_text() == "old"


def test_force_overwrites(tmp_path):
    report, key = trial_files(tmp_path)
    write_blind_report(small_result(), report, key)
    report.write_text("old")
    write_blind_report(small_result(), report, key, force=True)
    assert report.read_text().startswith("# Blind model trial")


def test_files_are_private_and_parents_created(tmp_path):
    report = tmp_path / "deep" / "er" / "report.md"
    key = tmp_path / "deep" / "er" / "key.json"
    write_blind_report(small_result(), report, key)
    for path in (report, key):
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_force_tightens_permissions_of_an_existing_file(tmp_path):
    report, key = trial_files(tmp_path)
    write_blind_report(small_result(), report, key)
    os.chmod(report, 0o644)
    write_blind_report(small_result(), report, key, force=True)
    assert stat.S_IMODE(os.stat(report).st_mode) == 0o600


# ---- random selection ---------------------------------------------------------

def test_pick_random_is_seeded_tier_one_only_and_excludes_ids(store):
    add_songs(store, 12)
    first = pick_random_songs(store, 5, seed=1, exclude=[10, 11])
    assert first == pick_random_songs(store, 5, seed=1, exclude=[10, 11])
    assert len(first) == 5
    assert not {10, 11} & set(first)
    assert not {2, 3, 4, 5} & set(first)  # biography only, title only, blank, compilation
    assert set(first) <= {1, *range(12, 22)}
    assert first != pick_random_songs(store, 5, seed=2, exclude=[10, 11])


def test_pick_random_with_fewer_available_than_asked(store):
    assert pick_random_songs(store, 10, seed=0, exclude=[]) == [1]
    assert pick_random_songs(store, 10, seed=0, exclude=[1]) == []


def test_pick_random_skips_lyrics_that_clean_to_nothing(store):
    store.execute("UPDATE songs SET lyrics = '[00:01.00]' WHERE song_id = 1")
    assert pick_random_songs(store, 3, seed=0, exclude=[]) == []


# ---- favourites selection -----------------------------------------------------

def add_album_songs(conn, rows):
    """rows: (song_id, album_folder, album, artist, album_artist, lyrics); all invented."""
    conn.executemany(
        "INSERT INTO songs (song_id, title, artist, album_artist, album, album_folder, lyrics) "
        "VALUES (?,?,?,?,?,?,?)",
        [(sid, f"Invented Title {sid}", artist, album_artist, album, folder, lyrics)
         for sid, folder, album, artist, album_artist, lyrics in rows],
    )
    conn.commit()


def favourite(conn, *song_ids):
    conn.executemany("INSERT INTO favourites (song_id, source) VALUES (?, 'zz-list')",
                     [(i,) for i in song_ids])
    conn.commit()


def test_pick_favourite_songs_one_per_album_tier1_only_seeded(store):
    text = "words one\nwords two"
    add_album_songs(store, [
        (20, "fa/one", "Alpha", "Zed Band", None, text),
        (21, "fa/one", "Alpha", "Zed Band", None, text),    # same album folder as 20
        (22, "fa/one", "Alpha", "Zed Band", None, text),
        (30, None, "Beta", "Yarn Duo", "Yarn Duo", text),   # no folder: grouped by artist + album
        (31, None, "Beta", "Yarn Duo", None, text),         # artist matches album_artist
        (40, None, None, "Xylo Trio", None, text),          # no album: its own group
        (41, None, None, "Xylo Trio", None, text),          # no album: its own group
        (50, "fa/two", "Gamma", "Wren Group", None, None),  # no lyrics: never a candidate
    ])
    favourite(store, 1, 20, 21, 22, 30, 31, 40, 41, 50, 2)  # 2 has only a biography
    allpicks = pick_favourite_songs(store, 99, seed=3, exclude=[])
    # one each from: song 1's album, Alpha, Beta, and the two album-less songs
    assert allpicks == [1, 20, 30, 40, 41]
    first = pick_favourite_songs(store, 3, seed=1, exclude=[])
    assert first == pick_favourite_songs(store, 3, seed=1, exclude=[])
    assert len(first) == 3 and first == sorted(first) and set(first) <= set(allpicks)
    assert any(pick_favourite_songs(store, 3, seed=s, exclude=[]) != first for s in range(2, 12))


def test_pick_favourite_songs_skips_excluded_and_handles_empty_table(store):
    assert pick_favourite_songs(store, 5, seed=0, exclude=[]) == []  # no favourites at all
    add_songs(store, 3)
    favourite(store, 1, 10, 11, 12)
    assert pick_favourite_songs(store, 10, seed=0, exclude=[10]) == [1, 11, 12]
    assert pick_favourite_songs(store, 0, seed=0, exclude=[]) == []
    assert pick_favourite_songs(store, -2, seed=0, exclude=[]) == []
    assert pick_favourite_songs(store, 10, seed=0, exclude=[1, 10, 11, 12]) == []


# ---- command line -------------------------------------------------------------

@pytest.fixture
def cli(tmp_path, monkeypatch, store):
    """JUKEBOX_DB points at the seeded store; GenerateClient is replaced by fakes."""
    store.commit()
    monkeypatch.setenv("JUKEBOX_DB", str(tmp_path / "music.db"))
    monkeypatch.chdir(tmp_path)
    made = {}

    def fake(host, model, **kw):
        made[(host, model)] = FakeModel(model)
        return made[(host, model)]

    monkeypatch.setattr(jukebox.llm, "GenerateClient", fake)
    return made


MODELS_ARG = "http://host-one.test=zz-model-one,http://host-two.test:11434=zz-model-two:7b"


def test_cli_splits_host_and_model_at_first_equals_only(cli, tmp_path):
    assert main(["trial", "--models", MODELS_ARG + ",http://h3.test=zz-model-three", "--ids", "1"]) == 0
    assert set(cli) == {
        ("http://host-one.test", "zz-model-one"),
        ("http://host-two.test:11434", "zz-model-two:7b"),
        ("http://h3.test", "zz-model-three"),
    }


def test_cli_writes_default_output_files_and_prints_counts(cli, tmp_path, capsys):
    assert main(["trial", "--models", MODELS_ARG, "--ids", "1,2"]) == 0
    out = capsys.readouterr().out
    assert (tmp_path / "trial-output" / "trial-report.md").exists()
    assert (tmp_path / "trial-output" / "trial-key.json").exists()
    assert "trial-report.md" in out and "trial-key.json" in out
    assert "ok 2, unavailable 0, unusable 0" in out


def test_cli_output_has_no_host_urls_and_no_lyrics(cli, capsys):
    assert main(["trial", "--models", MODELS_ARG, "--ids", "1", "--random", "1"]) == 0
    captured = capsys.readouterr()
    text = captured.out + captured.err
    assert "host-one" not in text and "host-two" not in text and "://" not in text
    assert "Boats come in" not in text and "lamps along" not in text


def test_cli_out_directory_and_refusal_to_overwrite(cli, tmp_path, capsys):
    args = ["trial", "--models", MODELS_ARG, "--ids", "1", "--out", str(tmp_path / "x")]
    assert main(args) == 0
    capsys.readouterr()
    assert main(args) == 2
    err = capsys.readouterr().err
    assert "already exists" in err and "--force" in err
    assert "host-one" not in err
    assert main(args + ["--force"]) == 0


def test_cli_reports_unavailable_models_and_still_exits_0(cli, monkeypatch, capsys):
    def fake(host, model, **kw):
        return FakeModel(model, fail_with=ModelUnavailable("down") if "two" in model else None)

    monkeypatch.setattr(jukebox.llm, "GenerateClient", fake)
    assert main(["trial", "--models", MODELS_ARG, "--ids", "1"]) == 0
    out = capsys.readouterr().out
    assert "ok 1, unavailable 0, unusable 0" in out
    assert "ok 0, unavailable 1, unusable 0" in out


def test_cli_random_picks_seeded_songs_and_reports_how_many(cli, store, tmp_path, capsys):
    add_songs(store, 4)
    assert main(["trial", "--models", MODELS_ARG, "--random", "3", "--seed", "4"]) == 0
    out = capsys.readouterr().out
    assert "picked 3 random songs" in out
    first = json.loads((tmp_path / "trial-output" / "trial-key.json").read_text())["songs"]
    assert len(first) == 3
    assert main(["trial", "--models", MODELS_ARG, "--random", "3", "--seed", "4", "--force"]) == 0
    again = json.loads((tmp_path / "trial-output" / "trial-key.json").read_text())["songs"]
    assert list(first) == list(again)


def test_cli_random_with_fewer_songs_than_asked_is_not_an_error(cli, capsys):
    assert main(["trial", "--models", MODELS_ARG, "--random", "50"]) == 0
    assert "picked 1 random songs" in capsys.readouterr().out


def test_cli_random_excludes_explicit_ids(cli, tmp_path):
    assert main(["trial", "--models", MODELS_ARG, "--ids", "1", "--random", "5"]) == 0
    songs = json.loads((tmp_path / "trial-output" / "trial-key.json").read_text())["songs"]
    assert list(songs) == ["1"]


@pytest.mark.parametrize("models", ["http://only.test=zz-one", "", "no-equals-sign,also-none",
                                    "http://a.test=,http://b.test=m"])
def test_cli_needs_two_valid_models(cli, capsys, models):
    assert main(["trial", "--models", models, "--ids", "1"]) == 2
    assert "jukebox:" in capsys.readouterr().err


def test_trial_requires_some_song_source(cli, capsys):
    assert main(["trial", "--models", MODELS_ARG]) == 2
    err = capsys.readouterr().err
    assert "--ids" in err and "--random" in err and "--favourites" in err


def test_trial_favourites_flag_counts_as_songs_to_try(cli, store, capsys, tmp_path):
    add_songs(store, 4)
    favourite(store, 1, 10, 11)
    assert main(["trial", "--models", MODELS_ARG, "--favourites", "5"]) == 0
    out = capsys.readouterr().out
    assert "picked 3 favourite songs with lyrics (asked for 5)" in out
    data = json.loads((tmp_path / "trial-output" / "trial-key.json").read_text())
    assert sorted(map(int, data["songs"])) == [1, 10, 11]


def test_trial_favourites_come_after_ids_and_before_random(cli, store, capsys, tmp_path):
    add_songs(store, 4)
    favourite(store, 1, 10, 11)
    assert main(["trial", "--models", MODELS_ARG, "--ids", "10", "--favourites", "5",
                 "--random", "20"]) == 0
    data = json.loads((tmp_path / "trial-output" / "trial-key.json").read_text())
    order = list(map(int, data["songs"]))
    assert order[:3] == [10, 1, 11]  # ids, then favourites not already chosen
    assert len(order) == len(set(order)) == 3 + 2  # random fills 12, 13 only (all else taken)


def test_trial_favourites_zero_with_no_ids_has_nothing_to_try(cli):
    assert main(["trial", "--models", MODELS_ARG, "--favourites", "0"]) == 2


NO_FAVOURITES = 'no favourites imported; run "favourites import" first'


def test_trial_favourites_with_an_empty_table_says_so_and_exits_2(cli, capsys):
    assert main(["trial", "--models", MODELS_ARG, "--favourites", "3"]) == 2
    captured = capsys.readouterr()
    assert NO_FAVOURITES in captured.err
    assert "none of the songs has lyrics" not in captured.err
    assert "picked 0" not in captured.out


def test_trial_favourites_with_an_empty_table_still_runs_on_other_songs(cli, capsys):
    assert main(["trial", "--models", MODELS_ARG, "--ids", "1", "--favourites", "3"]) == 0
    assert NO_FAVOURITES in capsys.readouterr().out


def test_trial_negative_favourites_exit_2(cli, capsys):
    assert main(["trial", "--models", MODELS_ARG, "--ids", "1", "--favourites", "-1"]) == 2
    assert "--favourites" in capsys.readouterr().err


def test_cli_random_zero_with_no_ids_has_nothing_to_try(cli):
    assert main(["trial", "--models", MODELS_ARG, "--random", "0"]) == 2


def test_cli_non_integer_ids_exit_2(cli, capsys):
    assert main(["trial", "--models", MODELS_ARG, "--ids", "1,abc"]) == 2
    assert "--ids" in capsys.readouterr().err


def test_cli_unknown_id_exit_2_names_the_id(cli, capsys, tmp_path):
    assert main(["trial", "--models", MODELS_ARG, "--ids", "1,999"]) == 2
    assert "999" in capsys.readouterr().err
    assert not (tmp_path / "trial-output").exists()


def test_cli_does_not_modify_the_database(cli, store, capsys):
    before = row_counts(store)
    assert main(["trial", "--models", MODELS_ARG, "--ids", "1,2"]) == 0
    assert row_counts(store) == before


def test_cli_missing_database_exits_2(cli, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("JUKEBOX_DB", str(tmp_path / "absent.db"))
    assert main(["trial", "--models", MODELS_ARG, "--ids", "1"]) == 2
    assert "JUKEBOX_DB" in capsys.readouterr().err


def test_cli_negative_random_exit_2(cli, capsys):
    assert main(["trial", "--models", MODELS_ARG, "--ids", "1", "--random", "-1"]) == 2
    assert "--random" in capsys.readouterr().err


def test_cli_refuses_to_overwrite_before_calling_any_model(cli, tmp_path, capsys):
    out = tmp_path / "trial-output"
    out.mkdir()
    (out / "trial-key.json").write_text("old")
    assert main(["trial", "--models", MODELS_ARG, "--ids", "1"]) == 2
    assert cli == {}  # no client was even made
    assert (out / "trial-key.json").read_text() == "old"


# ---- unreadable databases exit 2 with a fixed message --------------------------

FIXED_DB_MESSAGE = "cannot read the database; check JUKEBOX_DB and that its tables exist"


def assert_clean_db_failure(code, capsys, db_path):
    captured = capsys.readouterr()
    assert code == 2
    assert FIXED_DB_MESSAGE in captured.err
    assert "Traceback" not in captured.err
    assert str(db_path) not in captured.out + captured.err
    assert db_path.name not in captured.out + captured.err


@pytest.mark.parametrize("content", [b"", os.urandom(4096)], ids=["empty-file", "random-bytes"])
@pytest.mark.parametrize("extra", [["--ids", "1"], ["--random", "2"]])
def test_cli_unreadable_database_file_exits_2(cli, tmp_path, monkeypatch, capsys, content, extra):
    bad = tmp_path / "broken-name-xyz.db"
    bad.write_bytes(content)
    monkeypatch.setenv("JUKEBOX_DB", str(bad))
    assert_clean_db_failure(main(["trial", "--models", MODELS_ARG, *extra]), capsys, bad)
    assert not (tmp_path / "trial-output").exists()


def test_cli_database_without_songs_table_exits_2(cli, tmp_path, monkeypatch, capsys):
    import sqlite3
    bare = tmp_path / "bare-name-xyz.db"
    sqlite3.connect(bare).close()
    monkeypatch.setenv("JUKEBOX_DB", str(bare))
    assert_clean_db_failure(main(["trial", "--models", MODELS_ARG, "--ids", "1"]), capsys, bare)


def test_cli_database_missing_artists_and_review_tables_exits_2(cli, tmp_path, monkeypatch, capsys):
    import sqlite3
    old = tmp_path / "old-name-xyz.db"
    conn = sqlite3.connect(old)
    conn.execute("CREATE TABLE songs (song_id INTEGER PRIMARY KEY, title TEXT, artist TEXT, "
                 "artist_id INTEGER, album_folder TEXT, release_year INTEGER, lyrics TEXT)")
    conn.execute("INSERT INTO songs (song_id, title, lyrics) VALUES (1, 'Invented', 'words')")
    conn.commit()
    conn.close()
    monkeypatch.setenv("JUKEBOX_DB", str(old))
    assert_clean_db_failure(main(["trial", "--models", MODELS_ARG, "--ids", "1"]), capsys, old)


def test_cli_wal_database_in_read_only_directory_exits_2(cli, tmp_path, monkeypatch, capsys):
    from jukebox.store import open_store
    if os.geteuid() == 0:
        pytest.skip("running as root: directory permissions do not apply")
    locked = tmp_path / "locked"
    locked.mkdir()
    wal = locked / "wal-name-xyz.db"
    conn = open_store(wal)
    conn.execute("INSERT INTO songs (song_id, title, artist, lyrics) "
                 "VALUES (1, 'Invented', 'Nobody Band', 'words')")
    conn.commit()
    conn.close()  # the last close removes the -wal and -shm files
    for leftover in locked.glob("wal-name-xyz.db-*"):
        leftover.unlink()
    os.chmod(locked, 0o555)
    try:
        try:
            probe = (locked / "probe").open("w")
            probe.close()
            pytest.skip("directory permissions have no effect here")
        except PermissionError:
            pass
        monkeypatch.setenv("JUKEBOX_DB", str(wal))
        assert_clean_db_failure(main(["trial", "--models", MODELS_ARG, "--ids", "1"]), capsys, wal)
    finally:
        os.chmod(locked, 0o755)


def test_cli_programming_error_in_a_client_still_propagates(cli, monkeypatch):
    monkeypatch.setattr(jukebox.llm, "GenerateClient",
                        lambda host, model, **kw: FakeModel(model, fail_with=RuntimeError("bug")))
    with pytest.raises(RuntimeError):
        main(["trial", "--models", MODELS_ARG, "--ids", "1"])
