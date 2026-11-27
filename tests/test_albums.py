"""Tests for the album review loader. All nfo files and songs are invented."""

from pathlib import Path

import pytest

import jukebox.albums
from jukebox.__main__ import main
from jukebox.albums import AlbumStats, load_album_reviews, parse_review
from jukebox.store import open_store


def write_nfo(path, body, *, bom=False, newline="\n"):
    text = body.replace("\n", newline)
    data = text.encode("utf-8")
    if bom:
        data = b"\xef\xbb\xbf" + data
    path.write_bytes(data)
    return path


def album_xml(review=None, outline=None, root="album"):
    parts = ['<?xml version="1.0" encoding="utf-8" standalone="yes"?>', f"<{root}>"]
    if review is not None:
        parts.append(f"  <review>{review}</review>")
    if outline is not None:
        parts.append(f"  <outline>{outline}</outline>")
    parts.append("  <title>Slow Tide</title>")
    parts.append(f"</{root}>")
    return "\n".join(parts) + "\n"


def add_song(conn, song_id, album_folder, nfo_path):
    conn.execute(
        "INSERT INTO songs (song_id, title, artist, album_folder, album_nfo_path) "
        "VALUES (?, ?, ?, ?, ?)",
        (song_id, f"Song {song_id}", "The Paper Lanterns", album_folder, None if nfo_path is None else str(nfo_path)),
    )
    conn.commit()


def review_rows(conn):
    return conn.execute(
        "SELECT album_folder, review FROM album_reviews ORDER BY album_folder"
    ).fetchall()


def test_parse_review_prefers_review_over_outline(tmp_path):
    nfo = write_nfo(
        tmp_path / "album.nfo",
        album_xml(review="Long text.\nSecond paragraph.", outline="Short text."),
    )
    assert parse_review(nfo) == "Long text.\nSecond paragraph."


def test_parse_review_falls_back_to_outline(tmp_path):
    nfo = write_nfo(tmp_path / "album.nfo", album_xml(review="  ", outline="Short text."))
    assert parse_review(nfo) == "Short text."


def test_parse_review_returns_none_for_broken_xml(tmp_path):
    nfo = write_nfo(tmp_path / "album.nfo", "<album><review>never closed")
    assert parse_review(nfo) is None


def test_parse_review_returns_none_for_wrong_root(tmp_path):
    nfo = write_nfo(tmp_path / "album.nfo", album_xml(review="Text.", root="artist"))
    assert parse_review(nfo) is None


def test_parse_review_returns_none_when_review_and_outline_are_empty(tmp_path):
    nfo = write_nfo(tmp_path / "album.nfo", album_xml(review="", outline=" "))
    assert parse_review(nfo) is None


def test_parse_review_reads_a_file_with_a_byte_order_mark(tmp_path):
    nfo = write_nfo(tmp_path / "album.nfo", album_xml(review="Text after a BOM."), bom=True)
    assert parse_review(nfo) == "Text after a BOM."


def test_parse_review_normalises_windows_line_endings(tmp_path):
    nfo = write_nfo(
        tmp_path / "album.nfo",
        album_xml(review="\n  First line.\nSecond line.\n"),
        newline="\r\n",
    )
    assert parse_review(nfo) == "First line.\nSecond line."


def test_parse_review_returns_none_for_a_missing_file(tmp_path):
    assert parse_review(tmp_path / "absent.nfo") is None


def test_load_album_reviews_is_idempotent(store, tmp_path):
    nfo_a = write_nfo(tmp_path / "a.nfo", album_xml(review="Review A."))
    nfo_b = write_nfo(tmp_path / "b.nfo", album_xml(outline="Outline B."))
    # Two songs share album A: one row only. Song 3 has no album and is ignored.
    add_song(store, 11, "Album A", nfo_a)
    add_song(store, 12, "Album A", nfo_a)
    add_song(store, 13, "Album B", nfo_b)
    add_song(store, 14, "Album C", None)

    assert load_album_reviews(store) == 2
    assert review_rows(store) == [("Album A", "Review A."), ("Album B", "Outline B.")]
    assert load_album_reviews(store) == 0
    assert len(review_rows(store)) == 2


def test_load_album_reviews_does_not_overwrite_an_existing_row(store, tmp_path):
    nfo = write_nfo(tmp_path / "a.nfo", album_xml(review="New text."))
    add_song(store, 11, "Album A", nfo)
    store.execute("INSERT INTO album_reviews VALUES ('Album A', 'Old text.')")
    store.commit()

    assert load_album_reviews(store) == 0
    assert review_rows(store) == [("Album A", "Old text.")]


def test_load_album_reviews_respects_limit(store, tmp_path):
    for n, name in enumerate(["Album A", "Album B", "Album C"], start=1):
        nfo = write_nfo(tmp_path / f"{n}.nfo", album_xml(review=f"Review {n}."))
        add_song(store, 10 + n, name, nfo)

    assert load_album_reviews(store, limit=2) == 2
    assert len(review_rows(store)) == 2
    assert load_album_reviews(store) == 1
    assert len(review_rows(store)) == 3


def test_load_album_reviews_skips_missing_unreadable_and_empty_files(store, tmp_path):
    good = write_nfo(tmp_path / "good.nfo", album_xml(review="Good review."))
    broken = write_nfo(tmp_path / "broken.nfo", "<album><review>oops")
    empty = write_nfo(tmp_path / "empty.nfo", album_xml(review="", outline=""))
    add_song(store, 11, "Album Missing", tmp_path / "does-not-exist.nfo")
    add_song(store, 12, "Album Broken", broken)
    add_song(store, 13, "Album Empty", empty)
    add_song(store, 14, "Album Good", good)

    assert load_album_reviews(store) == 1
    assert review_rows(store) == [("Album Good", "Good review.")]


def test_load_album_reviews_leaves_the_nfo_files_untouched(store, tmp_path):
    nfo = write_nfo(tmp_path / "a.nfo", album_xml(review="Review A."))
    before = (nfo.read_bytes(), nfo.stat().st_mtime_ns)
    add_song(store, 11, "Album A", nfo)

    load_album_reviews(store)

    assert (nfo.read_bytes(), nfo.stat().st_mtime_ns) == before


def test_albums_command_reports_rows_added(tmp_path, monkeypatch, capsys):
    db = tmp_path / "music.db"
    nfo = write_nfo(tmp_path / "a.nfo", album_xml(review="Review A."))
    conn = open_store(db)
    add_song(conn, 11, "Album A", nfo)
    conn.close()
    monkeypatch.setenv("JUKEBOX_DB", str(db))

    assert main(["albums"]) == 0
    assert capsys.readouterr().out.strip() == (
        "albums attempted 1: added 1, missing file 0, unreadable 0, unparseable 0, no review text 0"
    )
    assert main(["albums"]) == 0
    assert capsys.readouterr().out.strip() == (
        "albums attempted 0: added 0, missing file 0, unreadable 0, unparseable 0, no review text 0"
    )


def test_load_album_reviews_fills_in_stats(store, tmp_path):
    good = write_nfo(tmp_path / "good.nfo", album_xml(review="Good review."))
    broken = write_nfo(tmp_path / "broken.nfo", "<album><review>oops")
    wrong_root = write_nfo(tmp_path / "root.nfo", album_xml(review="Text.", root="artist"))
    empty = write_nfo(tmp_path / "empty.nfo", album_xml(review="", outline=""))
    add_song(store, 11, "Album Missing", tmp_path / "does-not-exist.nfo")
    add_song(store, 12, "Album Broken", broken)
    add_song(store, 13, "Album Wrong Root", wrong_root)
    add_song(store, 14, "Album Empty", empty)
    add_song(store, 15, "Album Good", good)

    stats = AlbumStats()
    assert load_album_reviews(store, stats=stats) == 1
    assert stats == AlbumStats(
        attempted=5,
        added=1,
        missing_file=1,
        unparseable_or_wrong_root=2,
        no_review_text=1,
    )


def test_albums_command_prints_every_count(tmp_path, monkeypatch, capsys):
    db = tmp_path / "music.db"
    good = write_nfo(tmp_path / "good.nfo", album_xml(review="Good review."))
    broken = write_nfo(tmp_path / "broken.nfo", "<album><review>oops")
    empty = write_nfo(tmp_path / "empty.nfo", album_xml(review="", outline=""))
    conn = open_store(db)
    add_song(conn, 11, "Album Missing", tmp_path / "does-not-exist.nfo")
    add_song(conn, 12, "Album Broken", broken)
    add_song(conn, 13, "Album Empty", empty)
    add_song(conn, 14, "Album Good", good)
    conn.close()
    monkeypatch.setenv("JUKEBOX_DB", str(db))

    assert main(["albums"]) == 0
    captured = capsys.readouterr()
    assert captured.out.strip() == (
        "albums attempted 4: added 1, missing file 1, unreadable 0, unparseable 1, no review text 1"
    )
    assert captured.err == ""


def test_albums_command_fails_when_every_nfo_path_is_missing(tmp_path, monkeypatch, capsys):
    db = tmp_path / "music.db"
    conn = open_store(db)
    add_song(conn, 11, "Album A", tmp_path / "gone-a.nfo")
    add_song(conn, 12, "Album B", tmp_path / "gone-b.nfo")
    conn.close()
    monkeypatch.setenv("JUKEBOX_DB", str(db))

    assert main(["albums"]) == 2
    captured = capsys.readouterr()
    assert "missing file 2" in captured.out
    assert "do not exist" not in captured.out
    assert "none of the album.nfo paths" in captured.err
    assert "wrong mount or path" in captured.err


def test_albums_command_needs_only_the_database_setting(monkeypatch, capsys):
    monkeypatch.delenv("JUKEBOX_DB", raising=False)
    assert main(["albums"]) == 2
    assert "JUKEBOX_DB" in capsys.readouterr().err


def make_unreadable(monkeypatch, *names):
    """Make Path.is_file raise PermissionError for paths whose name is in names."""
    real_is_file = Path.is_file

    def is_file(self):
        if self.name in names:
            raise PermissionError(13, "Permission denied", str(self))
        return real_is_file(self)

    monkeypatch.setattr(Path, "is_file", is_file)


def test_load_album_reviews_counts_permission_errors_and_carries_on(store, tmp_path, monkeypatch):
    locked = write_nfo(tmp_path / "locked.nfo", album_xml(review="Hidden."))
    good = write_nfo(tmp_path / "good.nfo", album_xml(review="Good review."))
    add_song(store, 11, "Album A Locked", locked)
    add_song(store, 12, "Album B Good", good)
    make_unreadable(monkeypatch, "locked.nfo")

    stats = AlbumStats()
    assert load_album_reviews(store, stats=stats) == 1
    assert review_rows(store) == [("Album B Good", "Good review.")]
    assert stats == AlbumStats(attempted=2, added=1, unreadable=1)


def test_load_album_reviews_counts_read_errors_as_unreadable(store, tmp_path, monkeypatch):
    bad = write_nfo(tmp_path / "bad.nfo", album_xml(review="Hidden."))
    good = write_nfo(tmp_path / "good.nfo", album_xml(review="Good review."))
    add_song(store, 11, "Album A Bad", bad)
    add_song(store, 12, "Album B Good", good)
    real_read = jukebox.albums._read_review

    def read(path):
        if path.name == "bad.nfo":
            raise OSError(5, "Input/output error")
        return real_read(path)

    monkeypatch.setattr(jukebox.albums, "_read_review", read)

    stats = AlbumStats()
    assert load_album_reviews(store, stats=stats) == 1
    assert stats == AlbumStats(attempted=2, added=1, unreadable=1)


def test_albums_command_prints_the_unreadable_count(tmp_path, monkeypatch, capsys):
    db = tmp_path / "music.db"
    locked = write_nfo(tmp_path / "locked.nfo", album_xml(review="Hidden."))
    good = write_nfo(tmp_path / "good.nfo", album_xml(review="Good review."))
    conn = open_store(db)
    add_song(conn, 11, "Album A Locked", locked)
    add_song(conn, 12, "Album B Good", good)
    conn.close()
    monkeypatch.setenv("JUKEBOX_DB", str(db))
    make_unreadable(monkeypatch, "locked.nfo")

    assert main(["albums"]) == 0
    captured = capsys.readouterr()
    assert captured.out.strip() == (
        "albums attempted 2: added 1, missing file 0, unreadable 1, unparseable 0, no review text 0"
    )
    assert captured.err == ""


def test_albums_command_fails_when_every_nfo_path_is_unreadable(tmp_path, monkeypatch, capsys):
    db = tmp_path / "music.db"
    conn = open_store(db)
    add_song(conn, 11, "Album A", write_nfo(tmp_path / "locked-a.nfo", album_xml(review="A.")))
    add_song(conn, 12, "Album B", write_nfo(tmp_path / "locked-b.nfo", album_xml(review="B.")))
    conn.close()
    monkeypatch.setenv("JUKEBOX_DB", str(db))
    make_unreadable(monkeypatch, "locked-a.nfo", "locked-b.nfo")

    assert main(["albums"]) == 2
    captured = capsys.readouterr()
    assert "unreadable 2" in captured.out
    assert "permissions" in captured.err
    assert "wrong mount or path" not in captured.err
