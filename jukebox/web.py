"""The jukebox web blueprint: a page, a small JSON API and an audio stream.

`make_blueprint` returns a Flask Blueprint for an existing app to register; this
module has no app, no config and no global state. Each request opens its own
SQLite connection and closes it again. No response carries a file path, the music
root, a connection string, an exception message or a traceback. Programming
errors are not caught here: the host app turns them into its own 500 page.
"""

import mimetypes
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

from flask import Blueprint, jsonify, render_template, request, send_file

import music_ingest
from jukebox.llm import EmbedClient, GenerateClient
from jukebox.match import DEFAULT_K, Weights
from jukebox.photos import PhotoSource
from jukebox.service import (UnknownSong, list_favourites, pick_song, record_event,
                             search_songs)
from jukebox.store import open_store

DEFAULT_LIMIT = 20
FAVOURITES_LIMIT = 50
MAX_ID = 2 ** 63 - 1  # SQLite integers are signed 64-bit
MAX_PHOTO_ID_LEN = 200
MAX_EXCLUDE = 1000  # photo ids a pick may be told to skip
MAX_K = 48  # photos in one pick
PHOTO_EVENTS = {"hide", "unhide", "thumb_up", "thumb_down"}  # events that are about one photo
AUDIO_TYPES = {".mp3": "audio/mpeg", ".m4a": "audio/mp4"}  # the rest come from mimetypes


def _error(message: str, status: int):
    return jsonify({"error": message}), status


def _audio_mimetype(suffix: str) -> str:
    if suffix in AUDIO_TYPES:
        return AUDIO_TYPES[suffix]
    guess = mimetypes.guess_type("x" + suffix)[0]
    return guess if guess and guess.startswith("audio/") else "application/octet-stream"


def _audio_file(conn, music_root: Path, song_id: int) -> Path | None:
    """The song's audio file, or None unless it is a real audio file inside music_root.

    The stored path is resolved first (so `..` and symlinks are followed), then
    judged: the result must lie inside the resolved root. Nothing says which
    check failed. A relative stored path is read relative to the root.
    """
    row = conn.execute("SELECT audio_path FROM songs WHERE song_id = ?", (song_id,)).fetchone()
    if row is None or not row[0]:
        return None
    try:
        root = music_root.resolve()
        stored = Path(row[0])
        resolved = (stored if stored.is_absolute() else root / stored).resolve(strict=True)
        ok = (resolved.is_relative_to(root) and resolved.is_file()
              and resolved.suffix.lower() in music_ingest.AUDIO_EXTS)
    except (OSError, ValueError, TypeError, RuntimeError):  # missing file, NUL byte, blob, loop
        return None
    return resolved if ok else None


def make_blueprint(*, db_path: Path, music_root: Path, gen: GenerateClient, emb: EmbedClient,
                   source: PhotoSource, photo_url: Callable[[str], str],
                   edit_url: Callable[[str], str | None] | None = None,
                   weights: Weights = Weights()) -> Blueprint:
    """Build the blueprint. `photo_url(rel_path)` is the host's link to a photo.
    `edit_url(rel_path)` is the host's optional link to open that photo in its editor; the
    page shows it as a link and the blueprint knows nothing more about it. A photo whose
    link is missing, empty, not a string or fails to build still appears, without the link.
    Both functions are called synchronously for every kept photo on every pick (24 by
    default, up to 48), so each must return a plain string with no I/O; do any slow work
    when the link is clicked, not when it is built.

    Raises FileNotFoundError (fixed text, no path) if `db_path` is not an existing
    file, so a mistyped path stops registration instead of creating an empty
    database. A host should register inside a try/except that logs and skips it.
    """
    if not Path(db_path).is_file():
        raise FileNotFoundError("jukebox database not found")
    bp = Blueprint("jukebox", __name__, template_folder="templates",
                   static_folder="static", static_url_path="/jukebox-static")
    api_views = {"songs", "favourites", "pick", "audio", "log"}

    @contextmanager
    def db():
        conn = open_store(db_path)  # per request: SQLite connections belong to one thread
        try:
            yield conn
        finally:
            conn.close()

    @bp.after_request
    def add_headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        if request.endpoint and request.endpoint.rpartition(".")[2] in api_views:
            response.headers["Cache-Control"] = "no-store"
        return response

    def song_request():
        """(body, song_id, None) for a valid JSON post, else (None, None, error response).
        The content-type check stops cross-site form posts: the app has no login."""
        if not request.is_json:
            return None, None, _error("JSON body required", 415)
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return None, None, _error("a JSON object is required", 400)
        song_id = body.get("song_id")
        if isinstance(song_id, bool) or not isinstance(song_id, int) or not 0 <= song_id <= MAX_ID:
            return None, None, _error("song_id must be an integer", 400)
        return body, song_id, None

    def edit_link(rel_path):
        """The host's edit link for a photo, or None. Never raises: a broken host function
        costs the photo its link, not its place in the reel, and nothing of the error leaks."""
        if edit_url is None or not rel_path:
            return None
        try:
            link = edit_url(rel_path)
        except Exception:  # the host's callable
            return None
        return link if isinstance(link, str) and link else None

    @bp.get("/")
    def index():
        return render_template("jukebox.html")

    @bp.get("/api/songs")
    def songs():
        try:
            limit = int(request.args.get("limit", DEFAULT_LIMIT))
        except ValueError:
            return _error("limit must be an integer", 400)
        with db() as conn:
            return jsonify({"songs": search_songs(conn, request.args.get("q", ""), limit)})

    @bp.get("/api/favourites")
    def favourites():
        numbers = {}
        for name, default in (("limit", FAVOURITES_LIMIT), ("offset", 0)):
            raw = request.args.get(name)
            if raw is None:
                numbers[name] = default
            elif raw.isascii() and raw.isdigit():  # not int(): that takes " 5", "+5", "1_0"
                digits = raw.lstrip("0")  # a very long run of digits is capped, not parsed
                numbers[name] = int(digits or "0") if len(digits) < 19 else MAX_ID
            else:
                return _error(f"{name} must be a non-negative integer", 400)
        with db() as conn:
            return jsonify(list_favourites(conn, q=request.args.get("q", ""), **numbers))

    @bp.post("/api/pick")
    def pick():
        body, song_id, err = song_request()
        if err:
            return err
        exclude = body.get("exclude")  # absent or null: skip nothing extra
        if exclude is None:
            exclude = []
        elif (not isinstance(exclude, list) or len(exclude) > MAX_EXCLUDE
              or not all(isinstance(x, str) and len(x) <= MAX_PHOTO_ID_LEN for x in exclude)):
            return _error(f"exclude must be a list of at most {MAX_EXCLUDE} short strings", 400)
        k = body.get("k", DEFAULT_K)  # present but null is an error, not a default
        if isinstance(k, bool) or not isinstance(k, int) or not 1 <= k <= MAX_K:
            return _error(f"k must be an integer from 1 to {MAX_K}", 400)
        with db() as conn:
            try:
                result = pick_song(conn, song_id, gen=gen, emb=emb, source=source,
                                   weights=weights, k=k, exclude=exclude)
            except UnknownSong:
                return _error("unknown song", 404)
        matches = []
        for m in result.matches:
            try:
                # No file name means no link: the page then shows the description alone.
                url = photo_url(m.photo.rel_path) if m.photo.rel_path else None
            except Exception:  # the host's callable: its failure must not leak
                continue  # drop this photo only
            matches.append({
                "photo_url": url,
                "photo_id": m.photo.photo_id,
                "taken_at": m.photo.taken_at,
                "description": m.photo.description,
                "score": round(m.score, 4),
                "reason": list(m.reason),
                "confidence": m.confidence,
                "edit_url": edit_link(m.photo.rel_path),
            })
        if result.matches and not matches:  # every link failed
            return _error("photo link unavailable", 502)
        return jsonify({"song": result.song, "tier": result.tier, "note": result.note,
                        "matches": matches})

    @bp.get("/api/audio/<int:song_id>")
    def audio(song_id):
        with db() as conn:
            path = _audio_file(conn, music_root, song_id)
        if path is None:
            return _error("unknown song", 404)
        # download_name keeps the real file name out of the headers.
        return send_file(path, mimetype=_audio_mimetype(path.suffix.lower()), conditional=True,
                         download_name="audio" + path.suffix.lower())

    @bp.post("/api/log")
    def log():
        body, song_id, err = song_request()
        if err:
            return err
        event, photo_id = body.get("event"), body.get("photo_id")
        if not isinstance(event, str):
            return _error("event must be a string", 400)
        if photo_id is not None and (not isinstance(photo_id, str)
                                     or len(photo_id) > MAX_PHOTO_ID_LEN):
            return _error("photo_id must be a short string or null", 400)
        if event in PHOTO_EVENTS and not photo_id:  # missing, null or empty: fail loudly
            return _error("photo_id is required for this event", 400)
        with db() as conn:
            if conn.execute("SELECT 1 FROM songs WHERE song_id = ?", (song_id,)).fetchone() is None:
                return _error("unknown song", 404)
            try:
                record_event(conn, song_id, event, photo_id)
            except ValueError:
                return _error("invalid log event", 400)
        return jsonify({"ok": True})

    return bp
