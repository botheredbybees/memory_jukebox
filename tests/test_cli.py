"""The favourites commands on the command line. All names are invented."""

import os
import sqlite3

import pytest

from jukebox.__main__ import main
from jukebox.store import open_store


@pytest.fixture
def db(tmp_path, monkeypatch):
    """JUKEBOX_DB points at a store holding a few invented songs."""
    path = tmp_path / "music.db"
    conn = open_store(path)
    conn.executemany(
        "INSERT INTO songs (song_id, title, artist, album, album_artist) VALUES (?, ?, ?, ?, ?)",
        [
            (1, "Harbour Lights", "The Paper Lanterns", "Slow Tide", "The Paper Lanterns"),
            (2, "Orchard Road", "Hollow Pines", "Orchard Songs", "Hollow Pines"),
            (3, "Stone Steps", "Marble Arch", "Greatest Hits", "Marble Arch"),
        ],
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("JUKEBOX_DB", str(path))
    return path


def rows(path):
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT song_id, source FROM favourites ORDER BY 1, 2").fetchall()
    finally:
        conn.close()


def write_list(tmp_path, text, name="list.tsv"):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def test_scan_needs_no_database_setting(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("JUKEBOX_DB", raising=False)
    (tmp_path / "root" / "Slow Tide").mkdir(parents=True)
    (tmp_path / "root" / "Orchard Songs").mkdir()
    code = main(["favourites", "scan", str(tmp_path / "root"),
                 "--layout", "albums", "--source", "itunes"])
    assert code == 0
    assert capsys.readouterr().out.splitlines() == [
        "itunes\t\tOrchard Songs", "itunes\t\tSlow Tide"]


def test_scan_artist_album_prints_three_columns(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("JUKEBOX_DB", raising=False)
    (tmp_path / "root" / "Hollow Pines" / "Winter Fruit").mkdir(parents=True)
    assert main(["favourites", "scan", str(tmp_path / "root"),
                 "--layout", "artist-album", "--source", "s"]) == 0
    assert capsys.readouterr().out == "s\tHollow Pines\tWinter Fruit\n"


def test_scan_bad_root_exits_2_with_one_line(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("JUKEBOX_DB", raising=False)
    assert main(["favourites", "scan", str(tmp_path / "missing"),
                 "--layout", "albums", "--source", "s"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert len(captured.err.strip().splitlines()) == 1
    assert captured.err.startswith("jukebox:")


def test_import_prints_a_report_and_writes_rows(db, tmp_path, capsys):
    lst = write_list(tmp_path,
                     "playlist\tHollow Pines\tOrchard Songs\n"
                     "itunes\t\tSlow Tide\n"
                     "itunes\tNobody\tNothing At All\n")
    assert main(["favourites", "import", str(lst)]) == 0
    out = capsys.readouterr().out
    assert "3 entries: 2 matched, 1 unmatched, 0 rejected, 2 songs" in out
    assert "Nothing At All" in out
    assert rows(db) == [(1, "itunes"), (2, "playlist")]


def test_import_dry_run_writes_nothing(db, tmp_path, capsys):
    lst = write_list(tmp_path, "playlist\tHollow Pines\tOrchard Songs\n")
    assert main(["favourites", "import", str(lst), "--dry-run"]) == 0
    assert "1 entries: 1 matched" in capsys.readouterr().out
    assert rows(db) == []


def test_import_accepts_a_bom(db, tmp_path):
    lst = tmp_path / "bom.tsv"
    lst.write_bytes("﻿playlist\tHollow Pines\tOrchard Songs\n".encode("utf-8"))
    assert main(["favourites", "import", str(lst)]) == 0
    assert rows(db) == [(2, "playlist")]


def test_import_bad_line_exits_2_naming_the_line(db, tmp_path, capsys):
    lst = write_list(tmp_path, "playlist\tHollow Pines\tOrchard Songs\nonly two\tcolumns\n")
    assert main(["favourites", "import", str(lst)]) == 2
    err = capsys.readouterr().err
    assert "line 2" in err
    assert len(err.strip().splitlines()) == 1
    assert rows(db) == []


def test_import_undecodable_file_exits_2(db, tmp_path, capsys):
    lst = tmp_path / "latin.tsv"
    lst.write_bytes(b"playlist\tCaf\xe9\tOrchard\n")
    assert main(["favourites", "import", str(lst)]) == 2
    assert capsys.readouterr().err.startswith("jukebox:")


def test_import_missing_file_exits_2(db, tmp_path, capsys):
    assert main(["favourites", "import", str(tmp_path / "nope.tsv")]) == 2
    err = capsys.readouterr().err
    assert err.startswith("jukebox:")
    assert len(err.strip().splitlines()) == 1


def test_import_warns_when_a_source_matched_nothing_and_was_cleared(db, tmp_path, capsys):
    assert main(["favourites", "import",
                 str(write_list(tmp_path, "itunes\t\tSlow Tide\n", "first.tsv"))]) == 0
    capsys.readouterr()
    garbled = write_list(tmp_path, "itunes\tGarbled\tNonsense Album\n"
                                   "playlist\tHollow Pines\tOrchard Songs\n", "second.tsv")
    assert main(["favourites", "import", str(garbled)]) == 0
    captured = capsys.readouterr()
    assert 'jukebox: warning: source "itunes" matched no songs; its favourites were cleared' \
        in captured.err
    assert "playlist" not in captured.err
    assert "2 entries: 1 matched, 1 unmatched" in captured.out
    assert rows(db) == [(2, "playlist")]


def test_import_dry_run_warns_would_be_cleared_and_still_reports(db, tmp_path, capsys):
    assert main(["favourites", "import",
                 str(write_list(tmp_path, "itunes\t\tSlow Tide\n", "first.tsv"))]) == 0
    capsys.readouterr()
    garbled = write_list(tmp_path, "itunes\tGarbled\tNonsense Album\n", "second.tsv")
    assert main(["favourites", "import", str(garbled), "--dry-run"]) == 0
    captured = capsys.readouterr()
    assert 'jukebox: warning: source "itunes" matched no songs; its favourites would be cleared' \
        in captured.err
    assert "1 entries: 0 matched, 1 unmatched" in captured.out
    assert rows(db) == [(1, "itunes")]


def test_import_without_database_setting_exits_2(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("JUKEBOX_DB", raising=False)
    lst = write_list(tmp_path, "playlist\tHollow Pines\tOrchard Songs\n")
    assert main(["favourites", "import", str(lst)]) == 2
    assert "JUKEBOX_DB" in capsys.readouterr().err


# folder names that cannot be listed safely (POSIX file systems accept them)

posix_only = pytest.mark.skipif(os.name != "posix", reason="needs POSIX folder names")


def scan_with_odd_folder(tmp_path, monkeypatch, capsys, odd_name):
    monkeypatch.delenv("JUKEBOX_DB", raising=False)
    root = tmp_path / "root"
    (root / "Slow Tide").mkdir(parents=True)
    try:
        (root / odd_name).mkdir()
    except OSError:
        pytest.skip("this file system rejects that folder name")
    code = main(["favourites", "scan", str(root), "--layout", "albums", "--source", "s"])
    return code, capsys.readouterr()


@posix_only
def test_scan_skips_a_folder_name_that_is_not_utf8(tmp_path, monkeypatch, capsys):
    code, captured = scan_with_odd_folder(tmp_path, monkeypatch, capsys, os.fsdecode(b"Caf\xe9"))
    assert code == 0
    assert captured.out == "s\t\tSlow Tide\n"
    assert captured.err.splitlines() == [
        "jukebox: skipped folder name that cannot be listed: 'Caf\\udce9'"]
    assert "Traceback" not in captured.err


@posix_only
def test_scan_skips_a_folder_name_with_a_tab(tmp_path, monkeypatch, capsys):
    code, captured = scan_with_odd_folder(tmp_path, monkeypatch, capsys, "Bad\tName")
    assert code == 0
    assert captured.out == "s\t\tSlow Tide\n"
    assert captured.err.splitlines() == [
        "jukebox: skipped folder name that cannot be listed: 'Bad\\tName'"]


@posix_only
def test_scan_skips_a_folder_name_with_a_newline(tmp_path, monkeypatch, capsys):
    code, captured = scan_with_odd_folder(tmp_path, monkeypatch, capsys, "Bad\nName")
    assert code == 0
    assert captured.out == "s\t\tSlow Tide\n"
    assert captured.err.splitlines() == [
        "jukebox: skipped folder name that cannot be listed: 'Bad\\nName'"]


@posix_only
def test_scan_skips_an_unlistable_album_inside_an_artist_folder(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("JUKEBOX_DB", raising=False)
    artist = tmp_path / "root" / "Hollow Pines"
    (artist / "Winter Fruit").mkdir(parents=True)
    (artist / "Bad\tAlbum").mkdir()
    assert main(["favourites", "scan", str(tmp_path / "root"),
                 "--layout", "artist-album", "--source", "s"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "s\tHollow Pines\tWinter Fruit\n"
    assert len(captured.err.splitlines()) == 1


def test_import_prints_a_line_per_source_with_before_and_after_counts(db, tmp_path, capsys):
    first = write_list(tmp_path, "itunes\t\tSlow Tide\n", "first.tsv")
    assert main(["favourites", "import", str(first)]) == 0
    assert "source itunes: 1 songs now favourites (was 0)" in capsys.readouterr().out
    second = write_list(tmp_path, "itunes\tHollow Pines\tOrchard Songs\n"
                                  "playlist\tNobody\tNothing At All\n", "second.tsv")
    assert main(["favourites", "import", str(second)]) == 0
    out = capsys.readouterr().out.splitlines()
    assert "source itunes: 1 songs now favourites (was 1)" in out
    assert "source playlist: 0 songs now favourites (was 0)" in out


def test_import_dry_run_source_line_says_would_be(db, tmp_path, capsys):
    lst = write_list(tmp_path, "playlist\tHollow Pines\tOrchard Songs\n")
    assert main(["favourites", "import", str(lst), "--dry-run"]) == 0
    assert "source playlist: 1 songs would be favourites (was 0)" in capsys.readouterr().out
    assert rows(db) == []
