"""Command line entry: python -m jukebox <command>."""

import argparse
import sys

from jukebox.config import Config, ConfigError

NO_FAVOURITES = 'no favourites imported; run "favourites import" first'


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

    favourites_only = args.favourites
    if favourites_only:
        # Check the table first: with nothing to tag, the model settings are not needed.
        from jukebox.favourites import favourite_song_ids

        conn = open_store(config.db_path)
        try:
            empty = not favourite_song_ids(conn)
        finally:
            conn.close()
        if empty:
            print(NO_FAVOURITES)
            return 0
    client = llm.GenerateClient(config.need("gen_host"), config.need("gen_model"))
    conn = open_store(config.db_path)
    try:
        stats = run_batch(conn, client, limit=args.limit, favourites_only=favourites_only)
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


def _embed_reset(config: Config, args: argparse.Namespace) -> int:
    """Delete every stored song vector (after a change of embed model). Embeds nothing."""
    from jukebox.store import open_store

    if not args.yes:
        print("jukebox: embed --reset deletes every stored song vector; add --yes to confirm",
              file=sys.stderr)
        return 2
    conn = open_store(config.db_path)
    try:
        with conn:
            removed = conn.execute("DELETE FROM song_vectors").rowcount
    finally:
        conn.close()
    print(f"removed {removed} stored vectors; run `python -m jukebox embed` to embed again")
    return 0


def _embed(config: Config, args: argparse.Namespace) -> int:
    from jukebox import llm
    from jukebox.embed import DimensionMismatch, embed_pending
    from jukebox.store import open_store
    from jukebox.tagger import UNUSABLE_STREAK_LIMIT

    if args.reset:
        return _embed_reset(config, args)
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


def _parse_models(text: str) -> list[tuple[str, str]]:
    """'HOST=MODEL,HOST=MODEL' to pairs, splitting each at its first '=' only."""
    pairs = []
    for item in text.split(","):
        host, sep, model = item.partition("=")
        if not sep or not host.strip() or not model.strip():
            raise ValueError("each --models entry must look like HOST=MODEL")
        pairs.append((host.strip(), model.strip()))
    return pairs


def _trial(config: Config, args: argparse.Namespace) -> int:
    import sqlite3
    from pathlib import Path

    from jukebox import llm
    from jukebox.tagger import load_song
    from jukebox.favourites import favourite_song_ids
    from jukebox.trial import pick_favourite_songs, pick_random_songs, run_trial, write_blind_report

    def fail(message: str) -> int:
        print(f"jukebox: {message}", file=sys.stderr)
        return 2

    try:
        models = _parse_models(args.models)
    except ValueError as exc:
        return fail(str(exc))
    if len(models) < 2:
        return fail("a trial needs at least two models in --models")
    try:
        ids = [int(part) for part in args.ids.split(",") if part.strip()] if args.ids else []
    except ValueError:
        return fail("--ids must be a comma-separated list of whole numbers")
    if args.random is not None and args.random < 0:
        return fail("--random must not be negative")
    if args.favourites is not None and args.favourites < 0:
        return fail("--favourites must not be negative")
    if not ids and args.random is None and args.favourites is None:
        return fail("give --ids, --favourites or --random (any of them), so there are songs to try")
    out = Path(args.out)
    report_path, key_path = out / "trial-report.md", out / "trial-key.json"
    for path in (report_path, key_path):  # refuse now, not after minutes of model calls
        if path.exists() and not args.force:
            return fail(f"{path} already exists; use --force to overwrite")
    conn = None
    no_favourites = False
    try:  # the trial only reads, so the file is opened read-only
        conn = sqlite3.connect(f"{config.db_path.resolve().as_uri()}?mode=ro", uri=True)
        for song_id in ids:
            try:
                load_song(conn, song_id)
            except KeyError:
                return fail(f"no song with id {song_id}")
        if args.favourites is not None:
            if args.favourites > 0 and not favourite_song_ids(conn):
                no_favourites = True
            else:
                favs = pick_favourite_songs(conn, args.favourites, args.seed, ids)
                print(f"picked {len(favs)} favourite songs with lyrics (asked for {args.favourites})")
                ids = ids + favs
        if args.random is not None:
            extra = pick_random_songs(conn, args.random, args.seed, ids)
            print(f"picked {len(extra)} random songs with lyrics (asked for {args.random})")
            ids = ids + extra
        if no_favourites:
            if not ids:
                return fail(NO_FAVOURITES)
            print(NO_FAVOURITES)
        if not ids:
            return fail("no songs to try: none of the songs has lyrics")
        result = run_trial(
            conn, ids, models,
            make_client=lambda host, model: llm.GenerateClient(host, model), seed=args.seed,
        )
    except sqlite3.Error:
        # Covers a missing, corrupt or old-schema file and a WAL file in a read-only
        # directory (which only fails at the first query). The message is fixed on
        # purpose: sqlite's own text can carry the path or SQL.
        return fail("cannot read the database; check JUKEBOX_DB and that its tables exist")
    finally:
        if conn is not None:
            conn.close()
    write_blind_report(result, report_path, key_path, force=args.force)
    print(f"report: {report_path}")
    print(f"key: {key_path}")
    for index, (_, model) in enumerate(models):
        counts = {s: sum(1 for song in result.songs if song.cells[index].status == s)
                  for s in ("ok", "unavailable", "unusable")}
        print(f"model {index + 1} ({model}): ok {counts['ok']}, "
              f"unavailable {counts['unavailable']}, unusable {counts['unusable']}")
    return 0


def _favourites_scan(args: argparse.Namespace) -> int:
    from pathlib import Path

    from jukebox.favourites import scan_folders

    skipped: list[str] = []
    try:
        entries = scan_folders(Path(args.dir), args.layout, args.source, skipped)
    except (OSError, ValueError) as exc:
        print(f"jukebox: cannot scan {args.dir}: {exc}", file=sys.stderr)
        return 2
    for name in skipped:  # ascii() so stray bytes never reach the terminal or crash a write
        print(f"jukebox: skipped folder name that cannot be listed: {ascii(name)}", file=sys.stderr)
    for e in entries:
        print(f"{e.source}\t{e.artist}\t{e.album}")
    return 0


def _favourites_import(config: Config, args: argparse.Namespace) -> int:
    from pathlib import Path

    from jukebox.favourites import (
        format_report, format_source_lines, import_entries, parse_entries,
    )
    from jukebox.store import open_store

    try:
        entries = parse_entries(Path(args.file).read_text(encoding="utf-8"))
    except OSError as exc:
        print(f"jukebox: cannot read {args.file}: {exc.strerror or 'unreadable'}", file=sys.stderr)
        return 2
    except ValueError as exc:  # a bad line, or bytes that are not UTF-8
        print(f"jukebox: {args.file}: {exc}", file=sys.stderr)
        return 2
    conn = open_store(config.db_path)
    try:
        report = import_entries(conn, entries, dry_run=args.dry_run)
    finally:
        conn.close()
    print(format_report(report))
    for line in format_source_lines(report):
        print(line)
    outcome = "would be cleared" if args.dry_run else "were cleared"
    for source in report.cleared_sources:
        print(f'jukebox: warning: source "{source}" matched no songs; its favourites {outcome}',
              file=sys.stderr)
    return 0


COMMANDS = {
    "inspect-photos": _inspect_photos, "albums": _albums, "tag": _tag, "embed": _embed,
    "trial": _trial, "favourites": _favourites_import,
}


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
    tag.add_argument("--favourites", action="store_true",
                     help="tag the imported favourites first, in every tier (lyrics, notes, bare)")
    embed = sub.add_parser(
        "embed",
        help="embed tagged songs that have no vector yet (needs the embed model)",
    )
    embed.add_argument("--limit", type=int, default=None, help="stop after embedding this many songs")
    embed.add_argument("--reset", action="store_true",
                       help="instead of embedding, delete every stored song vector (needs --yes)")
    embed.add_argument("--yes", action="store_true", help="confirm --reset")
    trial = sub.add_parser(
        "trial",
        help="run several generate models on the same songs and write a blind comparison report",
    )
    trial.add_argument("--models", required=True,
                       help="HOST=MODEL[,HOST=MODEL...], at least two (split at the first '=')")
    trial.add_argument("--ids", default=None, help="comma-separated song ids to try")
    trial.add_argument("--random", type=int, default=None, metavar="N",
                       help="also try N random songs that have lyrics")
    trial.add_argument("--favourites", type=int, default=None, metavar="N",
                       help="also try N favourite songs that have lyrics, at most one per album")
    trial.add_argument("--seed", type=int, default=0, help="seed for song picks and label shuffles")
    trial.add_argument("--out", default="trial-output", help="output directory (default trial-output)")
    trial.add_argument("--force", action="store_true", help="overwrite an existing report and key")
    fav = sub.add_parser("favourites", help="load the owner's favourites list into the store")
    fav_sub = fav.add_subparsers(dest="favourites_action", required=True)
    scan = fav_sub.add_parser(
        "scan",
        help="list a music folder tree as favourites entries (tab-separated, needs no database)",
    )
    scan.add_argument("dir", help="the folder to list (folder names only; files are not read)")
    scan.add_argument("--layout", required=True, choices=["albums", "artist-album"],
                      help="albums: folders are albums; artist-album: folders are artists holding albums")
    scan.add_argument("--source", required=True, help="the source name to put on every entry")
    imp = fav_sub.add_parser(
        "import",
        help="match a favourites list file to songs and replace each named source's rows",
    )
    imp.add_argument("file", help="tab-separated lines: source, artist, album (UTF-8)")
    imp.add_argument("--dry-run", action="store_true", help="print the report and write nothing")
    args = parser.parse_args(argv)
    if args.command == "favourites" and args.favourites_action == "scan":
        return _favourites_scan(args)  # reads folder names only, so no JUKEBOX_DB is needed
    try:
        return COMMANDS[args.command](Config.from_env(), args)
    except ConfigError as exc:
        print(f"jukebox: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
