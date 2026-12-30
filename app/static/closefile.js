// Close file, open another, in the same window (version 2026-10-29b). Loaded by the PDF, Markdown and video windows,
// after app.js / video.js and settings.js; uses their globals S, stopDictation, save, closePopup.
// Daniel: "add the possibility to close the file without closing the app. I don't want to have multiple files
// open, but make sure at least we can close the file without having to reopen the app when we want to handle a
// different file."
// Also here: a recording streams its pieces to the app while it runs, so closing the window in the middle of a
// comment keeps what was said (his 9th comment on hungry_fly_status_20261029_v2.mp4 was lost that way).
(function () {
  const $ = (id) => document.getElementById(id);
  const params = new URLSearchParams(location.search);
  const embedded = params.has("duo") || params.has("fit");  // two documents side by side: no Close file there

  // ---------- streaming the recording ----------
  const VR = { n: {}, buf: {}, timer: null };
  window.vrStream = (id, blob) => {
    (VR.buf[id] = VR.buf[id] || []).push(blob);
    if (!VR.timer) VR.timer = setInterval(() => flush(false), 1000);
  };
  function flush(beacon) {
    for (const id of Object.keys(VR.buf)) {
      const parts = VR.buf[id];
      if (!parts.length) continue;
      VR.buf[id] = [];
      const n = VR.n[id] = (VR.n[id] === undefined ? 0 : VR.n[id] + 1);
      const body = new Blob(parts, { type: "audio/webm" });
      const url = `/api/chunk?id=${encodeURIComponent(id)}&n=${n}`;
      if (beacon) navigator.sendBeacon(url, body);
      else fetch(url, { method: "POST", body, keepalive: body.size < 60000 }).catch(() => {});
    }
  }
  window.addEventListener("pagehide", () => flush(true));

  if (embedded) return;

  // ---------- the button ----------
  // 2026-11-09c (Daniel: "Close file and Finish become one": yes). The PDF and Markdown window's ✓ Finish ends here
  // (app.js closeNow -> vrShowClosed); the video window, which has no Finish of its own, gets this button as ✓ Finish.
  const btn = document.createElement("button");
  window.vrShowClosed = () => { S.closing = true; showClosed(); };
  if (!$("finishBtn")) {
    btn.id = "closeFileBtn";
    btn.className = "finishLike";
    btn.textContent = "✓ Finish";
    btn.title = "Finish: saves, closes this video and lets you open another file in the same window. Comments still being transcribed finish by themselves.";
    const header = document.querySelector("header");
    header.insertBefore(btn, $("settingsBtn") || $("helpBtn"));
    btn.onclick = (ev) => { ev.currentTarget.blur(); closeFile(); };
  }

  const wait = (ms) => new Promise((r) => setTimeout(r, ms));
  function clipQueued(id, ms) {  // resolves when upload() has handed the stopped recording to the app
    return new Promise((resolve) => {
      const done = (ev) => { if (ev.detail === id) { window.removeEventListener("vr-uploaded", done); resolve(); } };
      window.addEventListener("vr-uploaded", done);
      setTimeout(() => { window.removeEventListener("vr-uploaded", done); resolve(); }, ms);
    });
  }

  async function closeFile() {
    btn.disabled = true;
    const recording = S.recFor;
    if (recording) {
      const queued = clipQueued(recording, 6000);
      stopDictation();
      await queued;
    }
    if (typeof closePopup === "function" && S.popupId) closePopup();
    const video = $("video");
    if (video && !video.paused) { S.silent = true; video.pause(); }
    await save();
    S.closing = true;  // no "Leave site?" when the window moves on to the next file
    showClosed();
  }

  // ---------- "No file open" ----------
  function showClosed() {
    const name = S.doc.name, out = S.doc.out || "";
    const left = (S.pending || []).length;
    const flagged = (S.annots || []).filter((a) => a.flag).length;
    document.title = "Voice Review";
    const box = document.createElement("div");
    box.id = "closedScreen";
    box.innerHTML = `
      <div class="cs-card">
        <h2>No file open</h2>
        <div class="cs-openRow"><button id="csOpen" class="cs-open">Open a file…</button>
          <button id="csQuit" class="cs-quitBtn" title="Close this window. Comments still being transcribed finish by themselves.">Quit Voice Review</button></div>
        <p class="cs-msg" id="csMsg"></p>
        <div id="csBrowse" hidden>
          <div class="cb-places" id="cbPlaces"></div>
          <form id="cbForm" class="cs-path" autocomplete="off">
            <button type="button" id="cbUp" title="The folder above">↑ Up</button>
            <input id="cbPath" type="text" spellcheck="false" title="A folder to show, or a file to open: type or paste a path (in Explorer: Shift + right-click, Copy as path)">
            <button type="submit">Go</button>
          </form>
          <div id="cbList"></div>
          <button id="cbNative" class="cs-more" title="The usual Windows file dialog. It may open behind this window.">Use the Windows file dialog instead</button>
        </div>
        <div class="cs-recent" hidden><h3>Recent</h3><div id="csList"></div>
          <button id="csMore" class="cs-more" hidden></button></div>
        <p class="cs-done"></p>
        <p class="cs-left" hidden></p>
        <p class="cs-flag" hidden></p>
        <p class="cs-quit">One file at a time.</p>
      </div>`;
    document.body.appendChild(box);
    box.querySelector(".cs-done").textContent = `${name} is closed. Its comments are saved in ${out.split(/[\\/]/).pop()}.`;
    if (left) {
      const p = box.querySelector(".cs-left"); p.hidden = false;
      p.textContent = `${left} of its comments ${left > 1 ? "are" : "is"} still being transcribed. ${left > 1 ? "They are" : "It is"} written into that file by ${left > 1 ? "themselves" : "itself"}, even after you open another file.`;
    }
    if (flagged) {
      const p = box.querySelector(".cs-flag"); p.hidden = false;
      p.textContent = `⚠ ${flagged} of its comments may not be courteous. Open ${name} again to rewrite or keep ${flagged > 1 ? "them" : "it"} before you send it.`;
    }
    $("csOpen").onclick = () => { if ($("csBrowse").hidden) browse(""); else pathReady(); };
    $("csQuit").onclick = quit;
    $("cbUp").onclick = () => { if (B.parent) browse(B.parent); };
    $("cbNative").onclick = () => openOther(null);
    $("cbForm").onsubmit = (ev) => { ev.preventDefault(); const v = $("cbPath").value.trim().replace(/^"+|"+$/g, ""); if (v) browse(v); };
    fetch("/api/recent").then((r) => r.json()).then((j) => {
      const files = (j.files || []).slice(0, 10);
      if (!files.length) return;
      box.querySelector(".cs-recent").hidden = false;
      const SHOW = 3;   // Daniel 2026-11-09: three, the rest behind a small "+"
      const more = $("csMore");
      if (files.length > SHOW) {
        more.hidden = false;
        more.textContent = `+ ${files.length - SHOW} more`;
        more.onclick = () => { $("csList").classList.add("all"); more.hidden = true; };
      }
      for (const f of files) {
        const b = document.createElement("button");
        const parts = f.split(/[\\/]/), file = parts.pop();
        b.innerHTML = `<b></b><span></span>`;
        b.querySelector("b").textContent = file;
        b.querySelector("span").textContent = parts.join("\\");
        b.title = f;
        b.onclick = () => openOther(f);
        $("csList").appendChild(b);
      }
    }).catch(() => {});
    // 2026-11-11 (Daniel): "when I close the file, or go to the menu to open a file, have the proposed text highlighted,
    // so that if I press Ctrl+V I can paste directly". The list opens at once and its path field is selected.
    browse("");
  }

  function pathReady() {   // focus the path field with its whole text selected: Ctrl+V replaces it, Enter opens
    const f = $("cbPath");
    if (!f || $("csBrowse").hidden) return;
    f.focus();
    f.select();
  }

  // ---------- choosing the next file inside the window ----------
  // 2026-11-09c (Daniel: "it doesn't work because the dialog box to open the file doesn't appear"): the Windows dialog
  // belongs to the app's background process and Windows may keep it behind the browser, so the files are listed here,
  // in the window itself. The Windows dialog stays as a second choice.
  const B = { dir: "", parent: "" };
  const when = (t) => {
    const d = new Date(t * 1000), now = new Date();
    return d.toDateString() === now.toDateString() ? d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })
      : d.toLocaleDateString([], { day: "numeric", month: "short", year: d.getFullYear() === now.getFullYear() ? undefined : "numeric" });
  };
  const join = (dir, name, sep) => dir.replace(/[\\/]$/, "") + sep + name;
  async function browse(dir) {
    const msg = $("csMsg");
    $("csBrowse").hidden = false;
    let j;
    try { j = await (await fetch("/api/browse?dir=" + encodeURIComponent(dir))).json(); }
    catch (e) { msg.textContent = "Could not list the folder: " + e.message; return; }
    if (j.file) return openOther(j.file);           // a file's path was typed or pasted
    if (j.error) { msg.textContent = j.error; return; }
    msg.textContent = "";
    B.dir = j.dir; B.parent = j.parent;
    $("cbPath").value = j.dir;
    $("cbUp").disabled = !j.parent;
    const places = $("cbPlaces"); places.innerHTML = "";
    for (const p of j.places || []) {
      const b = document.createElement("button"); b.type = "button";
      b.textContent = p.name; b.title = p.path; b.classList.toggle("here", p.path === j.dir);
      b.onclick = () => browse(p.path);
      places.appendChild(b);
    }
    const list = $("cbList"); list.innerHTML = "";
    for (const d of j.dirs) {
      const b = document.createElement("button"); b.type = "button"; b.className = "cb-dir";
      b.innerHTML = "<span class='cb-ico'>📁</span><b></b>"; b.querySelector("b").textContent = d;
      b.onclick = () => browse(join(j.dir, d, j.sep));
      list.appendChild(b);
    }
    for (const f of j.files) {
      const b = document.createElement("button"); b.type = "button"; b.className = "cb-file";
      b.innerHTML = "<span class='cb-ico'></span><b></b><span class='cb-when'></span>";
      b.querySelector(".cb-ico").textContent = /\.(mp4|m4v|mov|webm|mkv)$/i.test(f.name) ? "🎬" : /\.(md|markdown)$/i.test(f.name) ? "📝" : "📄";
      b.querySelector("b").textContent = f.name; b.querySelector(".cb-when").textContent = when(f.mtime);
      b.title = "Open " + f.name;
      b.onclick = () => openOther(join(j.dir, f.name, j.sep));
      list.appendChild(b);
    }
    if (!j.dirs.length && !j.files.length) list.innerHTML = "<p class='cb-none'>No folders here, and no PDF, Markdown or video file.</p>";
    list.scrollTop = 0;
    pathReady();
  }
  async function quit() {
    const msg = $("csMsg");
    msg.textContent = "Closing…";
    window.close();
    try { await fetch("/api/close-window", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ title: document.title }) }); } catch { /* closing */ }
    setTimeout(() => { msg.textContent = "You can close this window."; }, 1500);
  }

  async function openOther(path) {
    const msg = $("csMsg");
    const buttons = document.querySelectorAll("#closedScreen button");
    buttons.forEach((b) => (b.disabled = true));
    msg.textContent = path ? "Opening…"
      : "The Windows file dialog is open: choose a file there. Can't see it? Pick the file in the list below.";
    try {
      const r = await fetch("/api/open-other", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ path }) });
      const j = await r.json();
      if (j.url) { msg.textContent = "Opening…"; location.replace(j.url); return; }
      msg.textContent = j.error || "";
    } catch (e) {
      msg.textContent = "Could not open it: " + e.message;
    }
    buttons.forEach((b) => (b.disabled = false));
    if (!path && !msg.textContent) msg.textContent = "";   // dialog cancelled
  }

  // While no file is open, the keys of the closed window (Space = play, F = full screen...) must do nothing.
  window.addEventListener("keydown", (ev) => {
    if (!$("closedScreen")) return;
    ev.stopImmediatePropagation();  // the window's own shortcuts never see it
    if (ev.target && ev.target.tagName === "BUTTON" && (ev.key === "Enter" || ev.key === " ")) return;  // the button still works
    if (ev.target && ev.target.id === "cbPath") return;   // the path field types, pastes and submits normally
    ev.preventDefault();
  }, true);
})();
