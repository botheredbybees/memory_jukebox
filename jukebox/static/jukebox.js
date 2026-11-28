// Memory Jukebox page. Plain JS, no build step. All text from the server (song
// titles, photo descriptions, notes) goes into the page with textContent only.
(function () {
  "use strict";

  const SLIDE_MS = 7000;       // time each photo stays up while the song plays
  const SKIP_BEFORE_S = 30;    // picking another song before this counts as a skip
  const FAVOURITES_PAGE = 50;  // favourites fetched per click
  const NO_PHOTOS = "No photos matched this song.";
  const NO_MORE = "No more photos for this song.";  // the server's note, jukebox.service.NO_MORE_NOTE
  const REMOVE_COOLDOWN_MS = 600;  // after a removal, Never show and Thumbs down wait this long
  const MAX_EXCLUDE = 1000;    // photo ids one pick may be told to skip (the server's limit)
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
  let votes = {};              // photo_id -> "thumb_up", this song only
  let pickFailed = false;      // the last pick request for songId failed, so a click retries it
  let audioFailed = false;     // this song's audio did not load, so it never played
  let serverNote = "";         // the note that came with the photos
  let listToken = 0;           // lets a slow reply for an older list (search or favourites) be ignored
  let favShown = 0;            // favourites already in the list
  let favLoading = false;      // a favourites page is being fetched
  let seen = new Set();        // photo_ids shown or fetched for this song, removed ones too
  let busy = false;            // a hide, thumbs down or undo is being saved: ignore further clicks
  let cooldown = null;         // timer: for a moment after a removal, removal clicks are ignored
  let lastHidden = null;       // {match, at, next} for Undo hide: what Never show last removed
  let moreBusy = false;        // a More photos request is in flight
  let noMore = "";             // the server's "no more photos" note; More photos stays off until a new song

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

  // Logging never interrupts the music; a failure only shows a short message. The promise
  // says whether it was saved (it never rejects), for the buttons that act on the answer.
  function log(event, photoId) {
    return api("api/log", { song_id: songId, event: event, photo_id: photoId || null })
      .then(() => true, (e) => { showError("Could not save that: " + e.message); return false; });
  }

  // ---- search ---------------------------------------------------------------

  async function search(event) {
    event.preventDefault();
    const q = $("q").value.trim();
    const list = $("results");
    const token = ++listToken;
    list.replaceChildren();
    $("more-button").hidden = true;
    $("search-status").textContent = "";
    if (!q) return;
    try {
      const data = await api("api/songs?limit=30&q=" + encodeURIComponent(q));
      if (token !== listToken) return;  // another list was asked for meanwhile
      $("search-status").textContent = data.songs.length ? data.songs.length + " found" : "No songs found.";
      for (const song of data.songs) list.append(songItem(song));
    } catch (e) {
      if (token === listToken) $("search-status").textContent = e.message;
    }
  }

  // "My favourites" fills the same list and status line. "Show more" appends the next
  // page; a failed page leaves the rows already shown and the button there to retry.
  async function loadFavourites(more) {
    if (favLoading) return;
    const list = $("results");
    const token = ++listToken;
    if (!more) {
      list.replaceChildren();
      favShown = 0;
      $("search-status").textContent = "";
    }
    $("more-button").hidden = !more;
    favLoading = true;
    $("more-button").disabled = true;
    $("favourites-button").disabled = true;
    try {
      const data = await api("api/favourites?limit=" + FAVOURITES_PAGE + "&offset=" + favShown);
      if (token !== listToken) return;  // a search started meanwhile
      for (const song of data.songs) list.append(songItem(song));
      favShown += data.songs.length;
      $("search-status").textContent = data.total
        ? "Showing " + favShown + " of " + data.total + " favourites."
        : "No favourites yet.";
      $("more-button").hidden = !(data.songs.length && favShown < data.total);
    } catch (e) {
      if (token === listToken) $("search-status").textContent = e.message;
    } finally {
      favLoading = false;
      $("more-button").disabled = false;
      $("favourites-button").disabled = false;
    }
  }

  function songItem(song) {
    const li = document.createElement("li");
    const button = document.createElement("button");
    button.type = "button";
    if (song.favourite) {
      const heart = document.createElement("span");
      heart.className = "heart";
      heart.setAttribute("role", "img");
      heart.setAttribute("aria-label", "favourite");
      heart.textContent = "\u2665";
      button.append(heart, " ");
    }
    button.append(song.title);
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
    seen = new Set();
    busy = moreBusy = false;
    clearTimeout(cooldown);
    cooldown = null;
    updateRemoveButtons();
    lastHidden = null;
    noMore = "";
    $("undo-hide").hidden = true;
    $("reel-note").textContent = "";
    updateMore();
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
    seen = new Set(matches.map((m) => m.photo_id));
    serverNote = data.note || (matches.length ? "" : NO_PHOTOS);
    renderNote();
    if (matches.length) startReel();
  }

  // ---- the photo reel -------------------------------------------------------

  function startReel() {
    index = 0;
    $("reel").hidden = false;
    $("reel").classList.remove("empty");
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
    if (!matches.length) return;  // nothing to show (and no remainder by zero)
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
    next.dataset.photo = match.photo_id;  // which photo this <img> holds, so a removal can find it ("" = removed: CSS hides it)
    if (match.photo_url) next.src = match.photo_url; else next.onerror();
    renderCaption(match);
  }

  function renderCaption(match) {
    $("caption").replaceChildren(...captionParts(match));
    $("up").setAttribute("aria-pressed", String(votes[match.photo_id] === "thumb_up"));
    setEditLink(match.edit_url);
  }

  // The host's "open in the photo editor" link. Only a site path (one leading slash, not
  // "//host" or "/\host") or an http(s) address is accepted, with no tab or line break (the
  // browser drops those, which could turn "/<tab>/host" into "//host"); anything else, a
  // script URL included, hides the link and leaves it without an href.
  function setEditLink(url) {
    const ok = typeof url === "string" && /^(\/(?![\/\\])|https?:\/\/)[^\t\n\r]*$/.test(url);
    if (ok) $("edit-link").setAttribute("href", url); else $("edit-link").removeAttribute("href");
    $("edit-link").hidden = !ok;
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

  // ---- never show, thumbs down, undo, more photos ----------------------------

  // Saves a choice with `busy` set (cleared in finally). True only if it was saved and no
  // other song was picked meanwhile (loadSong has reset the state in that case).
  async function saveChoice(event, photoId) {
    busy = true;
    updateRemoveButtons();
    const mine = pickToken;
    let saved = false;
    try {
      saved = await log(event, photoId);
    } finally {
      if (mine === pickToken) { busy = false; updateRemoveButtons(); }
    }
    return saved && mine === pickToken;
  }

  // Thumbs down and Never show: save the choice first, then take the photo out of the reel
  // and move on to the one that follows it. A photo that could not be saved stays. `busy`
  // (while saving) and `cooldown` (for REMOVE_COOLDOWN_MS after a removal, so the second
  // click of a human double click lands on nothing) ignore clicks, so a double click cannot
  // skip two photos. A failed save starts no cooldown.
  async function removeCurrent(event) {
    if (busy || cooldown !== null || !matches.length) return;
    const match = matches[index];
    if (!await saveChoice(event, match.photo_id)) return;
    const at = matches.indexOf(match);
    if (at < 0) return;
    cooldown = setTimeout(() => { cooldown = null; updateRemoveButtons(); }, REMOVE_COOLDOWN_MS);
    updateRemoveButtons();
    matches.splice(at, 1);
    // The photo leaves the screen now, not when the next one has loaded; an empty tag and alt keep its <img> blank.
    for (const p of photos) if (p.dataset.photo === match.photo_id) { p.classList.remove("shown"); p.removeAttribute("src"); p.alt = ""; p.dataset.photo = ""; }
    if (!matches.length) emptyReel();
    else if (at < index) index -= 1;  // the reel had moved past it: the photo on screen stays
    else if (at === index) { show(at); startTimer(); }  // the next photo takes its place (wraps)
    if (event === "hide") {
      lastHidden = { match, at, next: matches[index] };
      $("undo-hide").hidden = false;
    }
    renderReelNote();
  }

  // Undo hide puts the last hidden photo back at its old position (clamped). It is shown
  // if the reel is empty or still on the photo that took its place; otherwise the photo
  // on screen stays and the note says it is back.
  async function undoHide() {
    if (busy || !lastHidden) return;
    const { match, at, next } = lastHidden;
    if (!await saveChoice("unhide", match.photo_id)) return;
    lastHidden = null;
    $("undo-hide").hidden = true;
    const wasEmpty = !matches.length;
    const onNext = matches[index] === next;
    const pos = Math.min(at, matches.length);
    matches.splice(pos, 0, match);
    if (wasEmpty) startReel();
    else if (onNext) { show(pos); startTimer(); }
    else if (pos <= index) index += 1;
    renderReelNote(wasEmpty || onNext ? "" : "The photo is back in the reel.");
    $("hide").focus();  // the Undo button just went away
  }

  // More photos: ask for photos not seen yet for this song and append them; the photo on
  // screen stays. A reply for a song that is no longer current is ignored.
  async function morePhotos() {
    if (moreBusy || noMore || songId === null) return;
    moreBusy = true;
    updateMore();
    if ($("error").textContent.startsWith("More photos: ")) showError("");  // an earlier try's
    const mine = pickToken;
    let data, failure;
    try {
      data = await api("api/pick", { song_id: songId, exclude: [...seen].slice(-MAX_EXCLUDE) });
    } catch (e) {
      failure = e;
    } finally {
      if (mine === pickToken) { moreBusy = false; updateMore(); }
    }
    if (mine !== pickToken) return;  // another song was picked meanwhile
    let extra = "";
    if (failure) {
      showError("More photos: " + failure.message);
    } else {
      const fresh = data.matches.filter((m) => !seen.has(m.photo_id));
      const wasEmpty = !matches.length;
      for (const m of fresh) { seen.add(m.photo_id); matches.push(m); }
      if (fresh.length && wasEmpty) startReel();
      if (!fresh.length) {  // no more photos for good, or an outage note worth a retry
        const note = data.note || NO_MORE;
        if (note === NO_MORE) noMore = note; else extra = note;
      }
    }
    updateMore();
    renderReelNote(extra);
  }

  function emptyReel() {
    stopReel();
    index = 0;
    for (const img of photos) img.classList.remove("shown");
    setEditLink(null);
    $("reel").classList.add("empty");
    $("more-photos").focus();  // the button just pressed is hidden now
  }

  // Never show and Thumbs down are off (and aria-busy) while a save is pending or cooling down.
  function updateRemoveButtons() {
    const off = busy || cooldown !== null;
    for (const id of ["hide", "down"]) {
      $(id).disabled = off;
      if (off) $(id).setAttribute("aria-busy", "true"); else $(id).removeAttribute("aria-busy");
    }
  }

  function updateMore() { $("more-photos").disabled = moreBusy || noMore !== ""; }

  // Says the reel is empty (and what to do), plus the server's no-more note and `extra`.
  function renderReelNote(extra) {
    const gone = matches.length ? "" : "No photos left." + (noMore ? "" : " Try More photos.");
    $("reel-note").textContent = [gone, noMore, extra].filter(Boolean).join(" ");
  }

  // ---- wiring ---------------------------------------------------------------

  audio.addEventListener("error", () => {
    if (songId === null) return;
    audioFailed = true;  // the reel now advances on the timer alone
    renderNote();
  });
  $("search-form").addEventListener("submit", search);
  $("favourites-button").addEventListener("click", () => loadFavourites(false));
  $("more-button").addEventListener("click", () => loadFavourites(true));
  $("prev").addEventListener("click", () => step(-1));
  $("next").addEventListener("click", () => step(1));
  $("up").addEventListener("click", () => vote("thumb_up"));
  $("down").addEventListener("click", () => removeCurrent("thumb_down"));
  $("hide").addEventListener("click", () => removeCurrent("hide"));
  $("undo-hide").addEventListener("click", undoHide);
  $("more-photos").addEventListener("click", morePhotos);
  $("star").addEventListener("click", () => {
    if (songId === null) return;
    $("star").setAttribute("aria-pressed", "true");
    log("star");
  });
})();
