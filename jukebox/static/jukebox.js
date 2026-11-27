// Memory Jukebox page. Plain JS, no build step. All text from the server (song
// titles, photo descriptions, notes) goes into the page with textContent only.
(function () {
  "use strict";

  const SLIDE_MS = 7000;       // time each photo stays up while the song plays
  const SKIP_BEFORE_S = 30;    // picking another song before this counts as a skip
  const NO_PHOTOS = "No photos matched this song.";
  const AUDIO_FAILED = "This song's audio could not be loaded.";

  const $ = (id) => document.getElementById(id);
  const root = $("jukebox");
  // The host decides where the blueprint is mounted; every URL is built from this.
  const base = root.dataset.base.endsWith("/") ? root.dataset.base : root.dataset.base + "/";
  const audio = $("audio");
  const photos = [$("photo-a"), $("photo-b")];

  let songId = null;           // the song being played
  let matches = [];
  let index = 0;
  let front = 0;               // which of the two <img> is showing
  let timer = null;
  let pickToken = 0;           // lets a slow reply for an older pick be ignored
  let votes = {};              // photo_id -> "thumb_up" | "thumb_down", this song only
  let pickFailed = false;      // the last pick request for songId failed, so a click retries it
  let audioFailed = false;     // this song's audio did not load, so it never played
  let serverNote = "";         // the note that came with the photos

  function showError(message) { $("error").textContent = message || ""; }

  function renderNote() {
    $("note").textContent = [audioFailed ? AUDIO_FAILED : "", serverNote].filter(Boolean).join(" ");
  }

  async function api(path, body) {
    let resp;
    try {
      resp = await fetch(base + path, body === undefined ? {} : {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
    } catch (e) {
      throw new Error("Could not reach the server.");
    }
    if (!resp.ok) throw new Error("The server said no (" + resp.status + ").");
    return resp.json();
  }

  // Logging never interrupts the music; a failure only shows a short message.
  function log(event, photoId) {
    api("api/log", { song_id: songId, event: event, photo_id: photoId || null })
      .catch((e) => showError("Could not save that: " + e.message));
  }

  // ---- search ---------------------------------------------------------------

  async function search(event) {
    event.preventDefault();
    const q = $("q").value.trim();
    const list = $("results");
    list.replaceChildren();
    $("search-status").textContent = "";
    if (!q) return;
    try {
      const data = await api("api/songs?limit=30&q=" + encodeURIComponent(q));
      $("search-status").textContent = data.songs.length ? data.songs.length + " found" : "No songs found.";
      for (const song of data.songs) list.append(songItem(song));
    } catch (e) {
      $("search-status").textContent = e.message;
    }
  }

  function songItem(song) {
    const li = document.createElement("li");
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = song.title;
    const small = document.createElement("small");
    small.textContent = [song.artist, song.album, song.release_year].filter(Boolean).join(" / ");
    button.append(small);
    button.addEventListener("click", () => pick(song));
    li.append(button);
    return li;
  }

  // ---- picking a song -------------------------------------------------------

  // Clicking the song already loaded does nothing, unless its pick or its audio failed:
  // then the click retries it. A different song is always accepted, even while a slow
  // pick is in flight: pickToken makes the late reply for the older pick harmless.
  function pick(song) {
    const same = song.song_id === songId;
    if (same && !pickFailed && !audioFailed) return;
    return loadSong(song, same);
  }

  async function loadSong(song, retry) {
    // A song whose audio never loaded was not played, so it cannot be skipped. A retry
    // of the same song is not a skip, and keeps playing if its audio is fine.
    const restartAudio = !retry || audioFailed;
    if (!retry && songId !== null && !audioFailed && !audio.ended && audio.currentTime < SKIP_BEFORE_S) log("skip");
    if (restartAudio) audioFailed = false;
    stopReel();
    const token = ++pickToken;
    songId = song.song_id;
    pickFailed = false;
    votes = {};
    matches = [];
    showError("");
    serverNote = "Finding photos...";
    renderNote();
    $("song-title").textContent = song.title;
    $("song-by").textContent = [song.artist, song.album].filter(Boolean).join(" / ");
    $("reel").hidden = true;
    $("star").hidden = false;
    if (!retry) $("star").setAttribute("aria-pressed", "false");
    if (restartAudio) {
      audio.src = base + "api/audio/" + encodeURIComponent(song.song_id);
      audio.play().catch(() => {});  // the browser may wait for a tap: the controls are right there
      log("play");
    }

    let data;
    try {
      data = await api("api/pick", { song_id: song.song_id });
    } catch (e) {
      if (token === pickToken) {  // not a superseded pick: its failure is no one's business now
        pickFailed = true;
        serverNote = "";
        renderNote();
        showError("No photos: " + e.message);
      }
      return;
    }
    if (token !== pickToken) return;  // another song was picked meanwhile
    matches = data.matches;
    serverNote = data.note || (matches.length ? "" : NO_PHOTOS);
    renderNote();
    if (matches.length) startReel();
  }

  // ---- the photo reel -------------------------------------------------------

  function startReel() {
    index = 0;
    $("reel").hidden = false;
    for (const img of photos) img.classList.remove("shown");
    show(0, true);
    startTimer();
  }

  function startTimer() {
    stopReel();
    timer = setInterval(() => { if (!audio.paused || audioFailed) show(index + 1); }, SLIDE_MS);
  }

  function stopReel() {
    if (timer !== null) clearInterval(timer);
    timer = null;
  }

  // Load the photo into the hidden <img>, then cross-fade to it (CSS does the fade,
  // and turns it off when the user prefers reduced motion).
  function show(i, first) {
    index = (i + matches.length) % matches.length;
    const match = matches[index];
    const next = photos[first ? front : 1 - front];
    const previous = photos[front];
    const reveal = () => {
      if (matches[index] !== match) return;  // the user moved on while this loaded
      next.classList.add("shown");
      if (next !== previous) previous.classList.remove("shown");
      front = photos.indexOf(next);
    };
    next.onload = reveal;
    next.onerror = () => { next.removeAttribute("src"); reveal(); };
    next.alt = match.description || "A photo";
    if (match.photo_url) next.src = match.photo_url; else next.onerror();
    renderCaption(match);
  }

  function renderCaption(match) {
    $("caption").replaceChildren(...captionParts(match));
    $("up").setAttribute("aria-pressed", String(votes[match.photo_id] === "thumb_up"));
    $("down").setAttribute("aria-pressed", String(votes[match.photo_id] === "thumb_down"));
  }

  function captionParts(match) {
    const parts = [];
    const add = (text, className) => {
      const span = document.createElement("span");
      span.textContent = text;
      if (className) span.className = className;
      parts.push(span, " ");
    };
    if (match.reason.length) add("Why: " + match.reason.join(", "));
    if (match.confidence === "low") add("approximate match", "badge");
    const taken = match.taken_at ? new Date(match.taken_at) : null;
    if (taken && !isNaN(taken)) add(taken.toLocaleDateString(undefined, { year: "numeric", month: "long", day: "numeric" }));
    if (match.description) {
      parts.push(document.createElement("br"));
      add(match.description);
    }
    return parts;
  }

  function step(delta) {
    if (!matches.length) return;
    show(index + delta);
    startTimer();  // restart, so the photo just chosen gets its full time
  }

  function vote(event) {
    if (!matches.length) return;
    const id = matches[index].photo_id;
    votes[id] = event;
    log(event, id);
    renderCaption(matches[index]);
  }

  // ---- wiring ---------------------------------------------------------------

  audio.addEventListener("error", () => {
    if (songId === null) return;
    audioFailed = true;  // the reel now advances on the timer alone
    renderNote();
  });
  $("search-form").addEventListener("submit", search);
  $("prev").addEventListener("click", () => step(-1));
  $("next").addEventListener("click", () => step(1));
  $("up").addEventListener("click", () => vote("thumb_up"));
  $("down").addEventListener("click", () => vote("thumb_down"));
  $("star").addEventListener("click", () => {
    if (songId === null) return;
    $("star").setAttribute("aria-pressed", "true");
    log("star");
  });
})();
