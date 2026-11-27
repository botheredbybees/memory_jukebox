"""Favourites list parsing, matching and import. All names here are invented."""

import pytest

from jukebox.favourites import (
    Entry,
    favourite_song_ids,
    format_report,
    format_source_lines,
    import_entries,
    match_entries,
    normalise,
    parse_entries,
    scan_folders,
)
from jukebox.store import open_store


@pytest.fixture
def conn(tmp_path):
    """Invented songs.

    1, 2  Slow Tide (Disc 1) by The Paper Lanterns (album_artist 'The Paper Lanterns')
    3     Orchard Songs by Hollow Pines
    4     Greatest Hits by Hollow Pines
    5     Greatest Hits by Marble Arch
    6     Summer Parade on 'Now Hits Compilation', artist Cora Vale, album_artist Various Artists
    7     Untitled by Hollow Pines, album NULL
    8     Glass Houses by Hollow Pines Band, album_artist Hollow Pines
    """
    c = open_store(tmp_path / "music.db")
    c.executemany(
        "INSERT INTO songs (song_id, title, artist, album, album_artist) VALUES (?, ?, ?, ?, ?)",
        [
            (1, "Harbour Lights", "The Paper Lanterns", "Slow Tide (Disc 1)", "The Paper Lanterns"),
            (2, "Low Water", "The Paper Lanterns", "Slow Tide (Disc 1)", "The Paper Lanterns"),
            (3, "Orchard Road", "Hollow Pines", "Orchard Songs", "Hollow Pines"),
            (4, "Pine Needle", "Hollow Pines", "Greatest Hits", "Hollow Pines"),
            (5, "Stone Steps", "Marble Arch", "Greatest Hits", "Marble Arch"),
            (6, "Summer Parade", "Cora Vale", "Now Hits Compilation", "Various Artists"),
            (7, "Untitled", "Hollow Pines", None, None),
            (8, "Glass Houses", "Hollow Pines Band", "Glass Houses", "Hollow Pines"),
        ],
    )
    c.commit()
    yield c
    c.close()


def one(conn, source, artist, album):
    (result,) = match_entries(conn, [Entry(source, artist, album)])
    return result


# parsing

def test_parse_entries_skips_comments_and_blank_lines_and_tolerates_bom_and_crlf():
    text = "﻿# header\r\n\r\nplaylist\tHollow Pines\tOrchard Songs\r\n  \r\nitunes\t\tSlow Tide\r\n"
    assert parse_entries(text) == [
        Entry("playlist", "Hollow Pines", "Orchard Songs"),
        Entry("itunes", "", "Slow Tide"),
    ]


def test_parse_entries_strips_fields_and_keeps_trailing_blank_album():
    assert parse_entries(" p \t Hollow Pines \t\n") == [Entry("p", "Hollow Pines", "")]


def test_parse_entries_names_the_bad_line():
    text = "p\tHollow Pines\tOrchard Songs\n# note\nbroken\tline\n"
    with pytest.raises(ValueError, match="line 3"):
        parse_entries(text)


def test_parse_entries_rejects_blank_source_and_empty_entry():
    with pytest.raises(ValueError, match="line 1"):
        parse_entries("\tHollow Pines\tOrchard Songs\n")
    with pytest.raises(ValueError, match="line 2"):
        parse_entries("p\ta\tb\np\t\t\n")


# normalise

def test_normalise_folds_accents_quotes_underscores_and_disc_markers():
    assert normalise("Papper_Lanterns (Disc 2)") == "papper lanterns"
    assert normalise("Björk") == "bjork"
    assert normalise("We’re Only") == "we re only"
    assert normalise("Rowan & Birch") == normalise("Rowan and Birch") == "rowan and birch"
    assert normalise("Søren Æther Straße Đorđe Łódź") == "soren aether strasse dorde lodz"
    assert normalise("The Glass Orchards") == "glass orchards"
    for marker in ("[Disc 2]", "Disc 3", "CD1", "Disk 4", "(cd 2)"):
        assert normalise(f"Slow Tide {marker}") == "slow tide"


# matching

def test_exact_album_match_marks_every_song_on_it(conn):
    r = one(conn, "p", "The Paper Lanterns", "Slow Tide")
    assert r.status == "matched"
    assert sorted(r.song_ids) == [1, 2]


def test_close_album_title_matches(conn):
    r = one(conn, "p", "Hollow Pines", "Orchard Song")
    assert r.status == "matched"
    assert r.song_ids == [3]


def test_album_under_another_artist_is_rejected_with_a_note(conn):
    r = one(conn, "p", "The Paper Lanterns", "Orchard Songs")
    assert r.status == "rejected"
    assert r.song_ids == []
    assert "Hollow Pines" in r.note


def test_album_only_entry_accepts_any_artist(conn):
    r = one(conn, "p", "", "Greatest Hits")
    assert r.status == "matched"
    assert sorted(r.song_ids) == [4, 5]


def test_artist_must_agree_picks_the_right_greatest_hits(conn):
    r = one(conn, "p", "Marble Arch", "Greatest Hits")
    assert r.status == "matched"
    assert r.song_ids == [5]


def test_compilations_artist_is_treated_as_blank(conn):
    for name in ("Compilations", "Various Artists"):
        r = one(conn, "p", name, "Now Hits Compilation")
        assert r.status == "matched"
        assert r.song_ids == [6]


def test_unknown_album_means_whole_artist(conn):
    r = one(conn, "p", "Marble Arch", "Unknown Album")
    assert r.status == "matched"
    assert r.song_ids == [5]


def test_artist_only_entry_matches_all_that_artists_songs(conn):
    r = one(conn, "p", "Hollow Pines", "")
    assert r.status == "matched"
    # artist or album_artist equals the entry; "Hollow Pines Band" (song 8) matches via album_artist,
    # and the album-less song 7 is included; no fuzzy step.
    assert sorted(r.song_ids) == [3, 4, 7, 8]


def test_artist_only_entry_has_no_fuzzy_step(conn):
    assert one(conn, "p", "Hollow Pine", "").status == "unmatched"


def test_artist_agreement_accepts_containment_and_close_spelling(conn):
    # contained, at least 4 characters
    assert one(conn, "p", "Paper Lanterns", "Slow Tide").status == "matched"
    # close spelling, ratio >= 0.8
    assert one(conn, "p", "Hollow Pynes", "Orchard Songs").status == "matched"


def test_unmatched_entry_is_reported_not_raised(conn):
    r = one(conn, "p", "Nobody", "Nothing At All")
    assert r.status == "unmatched"
    assert r.song_ids == []
    assert r.note


def test_blank_after_placeholders_is_unmatched(conn):
    r = one(conn, "p", "Compilations", "Unknown Album")
    assert r.status == "unmatched"


def test_unknown_artist_is_a_placeholder_not_a_name(conn):
    conn.execute(
        "INSERT INTO songs (song_id, title, artist, album, album_artist) VALUES "
        "(20, 'Nameless', 'Unknown Artist', 'Unknown Album', 'Unknown Artist')")
    conn.commit()
    for artist in ("Unknown Artist", "Unknown"):
        r = one(conn, "p", artist, "Unknown Album")
        assert r.status == "unmatched"
        assert r.note == "no usable artist or album"
        assert r.song_ids == []


# import

def source_rows(conn, source):
    return sorted(r[0] for r in conn.execute(
        "SELECT song_id FROM favourites WHERE source = ?", (source,)))


def test_import_replaces_only_the_named_source(conn):
    import_entries(conn, [
        Entry("a", "Hollow Pines", "Orchard Songs"),
        Entry("a", "The Paper Lanterns", "Slow Tide"),
        Entry("b", "Marble Arch", "Greatest Hits"),
    ])
    assert source_rows(conn, "a") == [1, 2, 3]
    assert source_rows(conn, "b") == [5]
    import_entries(conn, [Entry("a", "Hollow Pines", "Orchard Songs")])
    assert source_rows(conn, "a") == [3]
    assert source_rows(conn, "b") == [5]


def test_import_is_idempotent(conn):
    entries = [Entry("a", "Hollow Pines", "Orchard Songs"), Entry("b", "", "Greatest Hits")]
    import_entries(conn, entries)
    first = conn.execute("SELECT song_id, source FROM favourites ORDER BY 1, 2").fetchall()
    import_entries(conn, entries)
    assert conn.execute("SELECT song_id, source FROM favourites ORDER BY 1, 2").fetchall() == first


def test_dry_run_writes_nothing(conn):
    report = import_entries(conn, [Entry("a", "Hollow Pines", "Orchard Songs")], dry_run=True)
    assert report.matched == 1
    assert report.songs == 1
    assert conn.execute("SELECT COUNT(*) FROM favourites").fetchone()[0] == 0


def test_dry_run_leaves_existing_rows_alone(conn):
    import_entries(conn, [Entry("a", "Hollow Pines", "Orchard Songs")])
    import_entries(conn, [Entry("a", "Marble Arch", "Greatest Hits")], dry_run=True)
    assert source_rows(conn, "a") == [3]


def test_song_in_two_sources_counts_once(conn):
    report = import_entries(conn, [
        Entry("a", "Hollow Pines", "Orchard Songs"),
        Entry("b", "Hollow Pines", "Orchard Songs"),
    ])
    assert report.matched == 2
    assert report.songs == 1
    assert report.sources == ["a", "b"]
    assert favourite_song_ids(conn) == [3]


def test_favourite_song_ids_empty_table(conn):
    assert favourite_song_ids(conn) == []


def test_favourite_song_ids_sorted_distinct(conn):
    import_entries(conn, [
        Entry("b", "Marble Arch", "Greatest Hits"),
        Entry("a", "The Paper Lanterns", "Slow Tide"),
        Entry("c", "The Paper Lanterns", "Slow Tide"),
    ])
    assert favourite_song_ids(conn) == [1, 2, 5]


def test_report_counts_and_format(conn):
    report = import_entries(conn, [
        Entry("a", "Hollow Pines", "Orchard Songs"),
        Entry("a", "The Paper Lanterns", "Orchard Songs"),
        Entry("a", "Nobody", "Nothing At All"),
    ])
    assert (report.matched, report.unmatched, report.rejected) == (1, 1, 1)
    lines = format_report(report).splitlines()
    assert len(lines) == 3
    assert "3 entries" in lines[0] and "1 matched" in lines[0]
    assert "1 unmatched" in lines[0] and "1 rejected" in lines[0] and "1 songs" in lines[0]
    assert any("Nobody" in ln and "Nothing At All" in ln and ln.startswith("a") for ln in lines[1:])
    assert any("The Paper Lanterns" in ln and "Hollow Pines" in ln for ln in lines[1:])


# fuzzy-match safety and speed

@pytest.fixture
def neighbours(tmp_path):
    """Albums that look alike but are different. All invented."""
    c = open_store(tmp_path / "music.db")
    c.executemany(
        "INSERT INTO songs (song_id, title, artist, album, album_artist) VALUES (?, ?, ?, ?, ?)",
        [
            (1, "a", "Marble Arch", "Greatest Hits", "Marble Arch"),
            (2, "b", "Marble Arch", "Vol 2", "Marble Arch"),
            (3, "c", "Marble Arch", "Blues", "Marble Arch"),
            (4, "d", "Marble Arch", "Collected Works Vol 2", "Marble Arch"),
            (5, "e", "Glass Orchards", "Paper Lanterns_ The Very Best Of Glass Orchards", "Glass Orchards"),
        ],
    )
    c.commit()
    yield c
    c.close()


def test_roman_numeral_sequel_does_not_fuzzy_match(neighbours):
    assert one(neighbours, "p", "", "Greatest Hits II").status == "unmatched"
    assert one(neighbours, "p", "Marble Arch", "Greatest Hits II").status == "unmatched"


def test_different_volume_number_does_not_fuzzy_match(neighbours):
    assert one(neighbours, "p", "", "Vol 1").status == "unmatched"
    # long enough for the fuzzy step, but the number differs
    assert one(neighbours, "p", "", "Collected Works Vol 1").status == "unmatched"
    assert one(neighbours, "p", "", "Collected Works Vol 3").status == "unmatched"


def test_short_titles_match_exactly_or_not_at_all(neighbours):
    assert one(neighbours, "p", "", "Blue").status == "unmatched"
    assert one(neighbours, "p", "", "Blues").song_ids == [3]


def test_same_numbering_still_fuzzy_matches(neighbours):
    r = one(neighbours, "p", "", "Colected Works Vol 2")
    assert r.status == "matched"
    assert r.song_ids == [4]


def test_realistic_title_with_underscore_and_typo_still_fuzzy_matches(neighbours):
    r = one(neighbours, "p", "The Glass Orchards", "Papper Lanterns: The Very Best Of Glass Orchards")
    assert r.status == "matched"
    assert r.song_ids == [5]


def test_exact_match_does_not_run_the_fuzzy_scan(conn, monkeypatch):
    import jukebox.favourites as fav

    calls = []
    real = fav._fuzzy_titles
    monkeypatch.setattr(fav, "_fuzzy_titles", lambda *a: calls.append(a) or real(*a))
    assert one(conn, "p", "Hollow Pines", "Orchard Songs").status == "matched"
    assert one(conn, "p", "", "Greatest Hits").status == "matched"
    assert one(conn, "p", "Hollow Pines", "").status == "matched"  # artist-only: no album scan
    assert calls == []
    # a miss, and an exact match rejected on artist, both fall through to the fuzzy scan
    assert one(conn, "p", "Nobody", "Nothing At All").status == "unmatched"
    assert one(conn, "p", "The Paper Lanterns", "Orchard Songs").status == "rejected"
    assert len(calls) == 2


# artist agreement, approximate matches and the report

def library(tmp_path, rows):
    """rows: (song_id, artist, album, album_artist); all invented."""
    c = open_store(tmp_path / "lib.db")
    c.executemany(
        "INSERT INTO songs (song_id, title, artist, album, album_artist) VALUES (?, 't', ?, ?, ?)",
        rows,
    )
    c.commit()
    return c


@pytest.mark.parametrize("wanted, found, ok", [
    ("Marsh", "Marshlight", False),         # a substring, not a whole word
    ("Pine", "Pinewood", False),
    ("Ivo", "Ivor", False),                   # too short for the similarity ratio
    ("Pine", "Pine Orchard", True),           # a whole-word run
    ("Orchard Band", "The Glass Orchard Band Live", True),
    ("Glass Band", "Glass Orchard Band", False),   # words not contiguous
])
def test_artist_agreement_is_on_whole_words(tmp_path, wanted, found, ok):
    c = library(tmp_path, [(1, found, "Greatest Hits", found)])
    try:
        r = one(c, "p", wanted, "Greatest Hits")
    finally:
        c.close()
    assert (r.status == "matched") is ok


def test_ratio_applies_only_when_both_names_are_six_characters_or_more(tmp_path):
    c = library(tmp_path, [(1, "Hollow Pines", "Greatest Hits", "Hollow Pines"),
                           (2, "Ivor", "Other Songs", "Ivor")])
    try:
        assert one(c, "p", "Hollow Pynes", "Greatest Hits").status == "matched"
        assert one(c, "p", "Ivo", "Other Songs").status == "rejected"
    finally:
        c.close()


def test_word_run_artist_agreement_is_flagged_approximate(tmp_path):
    c = library(tmp_path, [(1, "Pine Orchard", "Greatest Hits", "Pine Orchard")])
    try:
        r = one(c, "src", "Pine", "Greatest Hits")
        assert r.status == "matched" and r.approximate
        report = import_entries(c, [Entry("src", "Pine", "Greatest Hits")])
    finally:
        c.close()
    assert "approximate: src | Pine | Greatest Hits: 1 songs under 1 artists: Pine Orchard" \
        in format_report(report).splitlines()


def test_exact_single_artist_match_is_not_flagged(conn):
    r = one(conn, "p", "Hollow Pines", "Orchard Songs")
    assert r.status == "matched" and not r.approximate and r.artists == ["Hollow Pines"]
    report = import_entries(conn, [Entry("p", "Hollow Pines", "Orchard Songs")])
    assert len(format_report(report).splitlines()) == 1


def test_fuzzy_title_match_is_flagged_approximate(conn):
    r = one(conn, "p", "Hollow Pines", "Orchard Song")
    assert r.status == "matched" and r.approximate
    report = import_entries(conn, [Entry("p", "Hollow Pines", "Orchard Song")], dry_run=True)
    assert "approximate: p | Hollow Pines | Orchard Song: 1 songs under 1 artists: Hollow Pines" \
        in format_report(report)


def test_album_only_entry_matching_four_artists_lists_them(tmp_path):
    names = ["Marble Arch", "Hollow Pines", "Glass Orchards", "Wren Group"]
    c = library(tmp_path, [(i, n, "Greatest Hits", n) for i, n in enumerate(names, 1)])
    try:
        r = one(c, "p", "", "Greatest Hits")
        assert r.status == "matched" and not r.approximate
        assert r.artists == sorted(names)
        report = import_entries(c, [Entry("p", "", "Greatest Hits")], dry_run=True)
    finally:
        c.close()
    assert ("approximate: p |  | Greatest Hits: 4 songs under 4 artists: "
            "Glass Orchards, Hollow Pines, Marble Arch, Wren Group") in format_report(report)


def test_artist_list_in_the_report_stops_at_five(tmp_path):
    names = [f"Band {c}" for c in "ABCDEFG"]
    c = library(tmp_path, [(i, n, "Greatest Hits", n) for i, n in enumerate(names, 1)])
    try:
        report = import_entries(c, [Entry("p", "", "Greatest Hits")], dry_run=True)
    finally:
        c.close()
    assert ("7 songs under 7 artists: Band A, Band B, Band C, Band D, Band E and 2 more"
            in format_report(report))


def test_a_compilation_under_one_album_artist_is_not_flagged(conn):
    r = one(conn, "p", "", "Now Hits Compilation")
    assert r.status == "matched" and not r.approximate
    assert len(format_report(import_entries(conn, [r.entry], dry_run=True)).splitlines()) == 1


def test_source_lines_say_how_many_songs_and_what_there_was_before(conn):
    first = import_entries(conn, [Entry("a", "Hollow Pines", "Orchard Songs")])
    assert format_source_lines(first) == ["source a: 1 songs now favourites (was 0)"]
    again = import_entries(conn, [Entry("a", "The Paper Lanterns", "Slow Tide"),
                                  Entry("b", "Nobody", "Nothing At All")], dry_run=True)
    assert format_source_lines(again) == [
        "source a: 2 songs would be favourites (was 1)",
        "source b: 0 songs would be favourites (was 0)",
    ]


# end-to-end normalisation

def test_accented_entry_matches_unaccented_library_and_the_reverse(tmp_path):
    c = library(tmp_path, [(1, "Sonja Aberg", "Cafe Noir", "Sonja Aberg"),
                           (2, "Zoë Brandt", "Évening Songs", "Zoë Brandt")])
    try:
        assert one(c, "p", "Sönja Åberg", "Café Noir").song_ids == [1]
        assert one(c, "p", "Zoe Brandt", "Evening Songs").song_ids == [2]
    finally:
        c.close()


def test_curly_quote_title_matches_straight_quote_title(tmp_path):
    c = library(tmp_path, [(1, "Wren Group", "We're Home Again", "Wren Group")])
    try:
        r = one(c, "p", "Wren Group", "We’re Home Again")
        assert r.status == "matched" and r.song_ids == [1] and not r.approximate
    finally:
        c.close()


def test_ampersand_and_and_are_the_same_in_artist_names(tmp_path):
    c = library(tmp_path, [(1, "Rowan and Birch", "Quiet Fields", "Rowan and Birch")])
    try:
        r = one(c, "p", "Rowan & Birch", "Quiet Fields")
        assert r.status == "matched" and r.song_ids == [1] and not r.approximate
    finally:
        c.close()


def test_exact_title_rejected_on_artist_falls_back_to_the_fuzzy_title(tmp_path):
    c = library(tmp_path, [(1, "Other Band", "Golden Years", "Other Band"),
                           (2, "Marble Arch", "Golden Yearz", "Marble Arch")])
    try:
        r = one(c, "p", "Marble Arch", "Golden Years")
    finally:
        c.close()
    assert r.status == "matched" and r.song_ids == [2] and r.approximate


# the sources an import empties

def test_cleared_sources_lists_sources_whose_entries_all_failed(conn):
    report = import_entries(conn, [
        Entry("a", "Hollow Pines", "Orchard Songs"),
        Entry("b", "Nobody", "Nothing At All"),
        Entry("b", "The Paper Lanterns", "Orchard Songs"),
        Entry("c", "Marble Arch", "Greatest Hits"),
        Entry("c", "Nobody", "Nothing At All"),
    ])
    assert report.cleared_sources == ["b"]


def test_cleared_sources_is_empty_when_every_source_matched_something(conn):
    report = import_entries(conn, [Entry("a", "Hollow Pines", "Orchard Songs")])
    assert report.cleared_sources == []


# scanning folders

def make_tree(root, names):
    for name in names:
        (root / name).mkdir(parents=True)


def test_scan_albums_layout(tmp_path):
    make_tree(tmp_path, ["Slow Tide", "Orchard Songs"])
    assert scan_folders(tmp_path, "albums", "itunes") == [
        Entry("itunes", "", "Orchard Songs"),
        Entry("itunes", "", "Slow Tide"),
    ]


def test_scan_albums_layout_treats_a_folder_with_subfolders_as_an_artist(tmp_path):
    make_tree(tmp_path, ["Hollow Pines/Winter Fruit", "Hollow Pines/Orchard Songs", "Slow Tide"])
    assert scan_folders(tmp_path, "albums", "s") == [
        Entry("s", "Hollow Pines", "Orchard Songs"),
        Entry("s", "Hollow Pines", "Winter Fruit"),
        Entry("s", "", "Slow Tide"),
    ]


def test_scan_artist_album_layout(tmp_path):
    make_tree(tmp_path, ["Marble Arch/Greatest Hits", "Hollow Pines/Winter Fruit", "Lone Singer"])
    assert scan_folders(tmp_path, "artist-album", "s") == [
        Entry("s", "Hollow Pines", "Winter Fruit"),
        Entry("s", "Lone Singer", ""),
        Entry("s", "Marble Arch", "Greatest Hits"),
    ]


def test_scan_skips_hidden_dollar_and_itunes_auto_folders(tmp_path):
    make_tree(tmp_path, [
        ".hidden", "$RECYCLE.BIN", "Automatically Add to iTunes", "Slow Tide",
        "Hollow Pines/.thumbs", "Hollow Pines/$tmp", "Hollow Pines/Winter Fruit",
        "Marble Arch/.thumbs",
    ])
    assert scan_folders(tmp_path, "albums", "s") == [
        Entry("s", "Hollow Pines", "Winter Fruit"),
        Entry("s", "", "Marble Arch"),
        Entry("s", "", "Slow Tide"),
    ]
    assert scan_folders(tmp_path, "artist-album", "s") == [
        Entry("s", "Hollow Pines", "Winter Fruit"),
        Entry("s", "Marble Arch", ""),
        Entry("s", "Slow Tide", ""),
    ]


def test_scan_ignores_files_and_does_not_follow_symlinks(tmp_path):
    outside = tmp_path / "outside"
    (outside / "Secret Album").mkdir(parents=True)
    root = tmp_path / "root"
    make_tree(root, ["Slow Tide"])
    (root / "notes.txt").write_text("not an album")
    (root / "Slow Tide" / "01 song.mp3").write_text("")
    (root / "linked").symlink_to(outside, target_is_directory=True)
    (root / "Slow Tide" / "linked").symlink_to(outside, target_is_directory=True)
    assert scan_folders(root, "albums", "s") == [Entry("s", "", "Slow Tide")]
    assert scan_folders(root, "artist-album", "s") == [Entry("s", "Slow Tide", "")]


def test_scan_bad_root_and_bad_layout(tmp_path):
    (tmp_path / "afile").write_text("x")
    with pytest.raises(FileNotFoundError):
        scan_folders(tmp_path / "missing", "albums", "s")
    with pytest.raises(NotADirectoryError):
        scan_folders(tmp_path / "afile", "albums", "s")
    with pytest.raises(ValueError):
        scan_folders(tmp_path, "flat", "s")
