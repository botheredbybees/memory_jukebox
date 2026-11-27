"""Command line entry: python -m jukebox <command>."""

import argparse
import sys

from jukebox.config import Config, ConfigError


def _inspect_photos(config: Config) -> int:
    from jukebox.photos import format_inspection, inspect_photo_db

    dsn = config.need("pg_dsn")
    print(format_inspection(inspect_photo_db(dsn)))
    return 0


def _albums(config: Config) -> int:
    from jukebox.albums import AlbumStats, load_album_reviews
    from jukebox.store import open_store

    stats = AlbumStats()
    conn = open_store(config.db_path)
    try:
        load_album_reviews(conn, stats=stats)
    finally:
        conn.close()
    print(
        f"albums attempted {stats.attempted}: added {stats.added}, "
        f"missing file {stats.missing_file}, "
        f"unreadable {stats.unreadable}, "
        f"unparseable {stats.unparseable_or_wrong_root}, "
        f"no review text {stats.no_review_text}"
    )
    if stats.attempted > 0 and stats.added == 0 and stats.missing_file == stats.attempted:
        print(
            "jukebox: none of the album.nfo paths in the index exist on this machine "
            "(likely a wrong mount or path)",
            file=sys.stderr,
        )
        return 2
    if stats.attempted > 0 and stats.unreadable == stats.attempted:
        print(
            "jukebox: every album.nfo path in the index exists but cannot be read "
            "(check the permissions on the music mount)",
            file=sys.stderr,
        )
        return 2
    return 0


COMMANDS = {"inspect-photos": _inspect_photos, "albums": _albums}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="jukebox")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser(
        "inspect-photos",
        help="list the vector columns and indexes in the photo database (read-only)",
    )
    sub.add_parser(
        "albums",
        help="load album review text from album.nfo files into the store (read-only on the nfo files)",
    )
    args = parser.parse_args(argv)
    try:
        return COMMANDS[args.command](Config.from_env())
    except ConfigError as exc:
        print(f"jukebox: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
