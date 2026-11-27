"""Shared fixtures. All data here is invented."""

import pytest

from jukebox.store import open_store


@pytest.fixture
def store(tmp_path):
    """A fresh store seeded with five invented songs (ids 1 to 5).

    1  has lyrics
    2  has only an artist biography
    3  has only a title
    4  is an instrumental with blank lyrics
    5  is on a compilation, release_year 1992
    """
    conn = open_store(tmp_path / "music.db")
    conn.execute(
        "INSERT INTO artists (artist_id, name, biography) VALUES (1, 'The Paper Lanterns', NULL)"
    )
    conn.execute(
        "INSERT INTO artists (artist_id, name, biography) VALUES "
        "(2, 'Hollow Pines', 'A trio who wrote about long train rides and winter orchards.')"
    )
    conn.executemany(
        "INSERT INTO songs (song_id, title, artist, artist_id, album, album_folder, "
        "release_year, lyrics) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (1, "Harbour Lights", "The Paper Lanterns", 1, "Slow Tide",
             "The Paper Lanterns/Slow Tide", 1987,
             "Boats come in at dusk\nthe lamps along the quay"),
            (2, "Orchard Road", "Hollow Pines", 2, "Winter Fruit",
             "Hollow Pines/Winter Fruit", 1994, None),
            (3, "Untitled Sketch", "Unknown Artist", None, None, None, None, None),
            (4, "Quiet Interlude", "Hollow Pines", 2, "Winter Fruit",
             "Hollow Pines/Winter Fruit", 1994, ""),
            (5, "Summer Parade", "Various Artists", None, "Now Hits Compilation",
             "Various Artists/Now Hits Compilation", 1992, None),
        ],
    )
    conn.commit()
    yield conn
    conn.close()
