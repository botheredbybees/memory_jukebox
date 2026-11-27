"""Command line entry: python -m jukebox <command>."""

import argparse
import sys

from jukebox.config import Config, ConfigError


def _inspect_photos(config: Config, args: argparse.Namespace) -> int:
    from jukebox.photos import format_inspection, inspect_photo_db

    dsn = config.need("pg_dsn")
    print(format_inspection(inspect_photo_db(dsn)))
    return 0


def _albums(config: Config, args: argparse.Namespace) -> int:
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


def _tag(config: Config, args: argparse.Namespace) -> int:
    from jukebox import llm
    from jukebox.store import open_store
    from jukebox.tagger import UNUSABLE_STREAK_LIMIT, run_batch

    client = llm.GenerateClient(config.need("gen_host"), config.need("gen_model"))
    conn = open_store(config.db_path)
    try:
        stats = run_batch(conn, client, limit=args.limit)
    finally:
        conn.close()
    print(
        f"tagged: processed {stats.processed}, skipped {stats.skipped} already tagged, "
        f"unusable {stats.unusable}"
    )
    if stats.stopped_unavailable:
        print(
            f"jukebox: model server unavailable, so tagging stopped early ({stats.last_error}); "
            "tags written so far are kept, run it again to resume",
            file=sys.stderr,
        )
        return 3
    if stats.stopped_unusable:
        print(
            f"jukebox: {UNUSABLE_STREAK_LIMIT} unusable replies in a row, so tagging stopped "
            f"(last: {stats.last_error}); check the model and prompt",
            file=sys.stderr,
        )
        return 3
    return 0


def _embed(config: Config, args: argparse.Namespace) -> int:
    from jukebox import llm
    from jukebox.embed import DimensionMismatch, embed_pending
    from jukebox.store import open_store
    from jukebox.tagger import UNUSABLE_STREAK_LIMIT

    client = llm.EmbedClient(config.need("embed_host"), config.embed_model)
    conn = open_store(config.db_path)
    try:
        stats = embed_pending(conn, client, limit=args.limit)
    except DimensionMismatch as exc:
        print(f"jukebox: {exc}", file=sys.stderr)
        return 2
    finally:
        conn.close()
    print(f"embedded {stats.embedded} songs, unusable {stats.unusable}")
    if stats.stopped_unavailable:
        print(
            f"jukebox: model server unavailable, so embedding stopped early ({stats.last_error}); "
            "vectors written so far are kept, run it again to resume",
            file=sys.stderr,
        )
        return 3
    if stats.stopped_unusable:
        print(
            f"jukebox: {UNUSABLE_STREAK_LIMIT} unusable replies in a row, so embedding stopped "
            f"(last: {stats.last_error}); check the embed model",
            file=sys.stderr,
        )
        return 3
    return 0


COMMANDS = {"inspect-photos": _inspect_photos, "albums": _albums, "tag": _tag, "embed": _embed}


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
    tag = sub.add_parser(
        "tag",
        help="tag songs that have lyrics with imagery and theme words (needs the generate model)",
    )
    tag.add_argument("--limit", type=int, default=None, help="stop after tagging this many songs")
    embed = sub.add_parser(
        "embed",
        help="embed tagged songs that have no vector yet (needs the embed model)",
    )
    embed.add_argument("--limit", type=int, default=None, help="stop after embedding this many songs")
    args = parser.parse_args(argv)
    try:
        return COMMANDS[args.command](Config.from_env(), args)
    except ConfigError as exc:
        print(f"jukebox: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
