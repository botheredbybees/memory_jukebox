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
    from jukebox.albums import load_album_reviews
    from jukebox.store import open_store

    conn = open_store(config.db_path)
    try:
        added = load_album_reviews(conn)
    finally:
        conn.close()
    print(f"added {added} album reviews")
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
