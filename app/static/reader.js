// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 Daniel Attinger
// Read aloud, in full or shortened, for the PDF and the Markdown window (Daniel, 2026-11-08: "add these
// functionalities of reading the original document (pdf, md) and summarizing ... keep the interface to one line").
// Everything is on the one top bar: 🔊 Read (pause / resume, Alt+R), ■ while reading, and the length (Full or a
// share). Emma's speed and how a shorter reading is made are in ⚙. The voice is the Article Reader's (local Kokoro,
// bf_emma) and the shortening its summarize.py (local model); the server says whether they are on this computer,
// and without them nothing here is shown.
// Reading starts at the paragraph at the top of the screen, follows the page unless you scroll, pauses by itself
// while you dictate a comment and goes on when you stop.
// 2026-11-08b (Daniel: "add voice in French, because I often read in French" and, for a PDF of several articles, "first
// select only the section ... and then ask the software to read only 30% ... of that article"): a section picker
// beside the length (the PDF's table of contents, else its headings; a Markdown file's headings), and the voice follows
// the language of what is read: Emma in English, Odile in French (voice ff_heart: Kokoro's French voice blended with af_heart, Daniel's
// pick after he did not like the French voice alone), unless ⚙ fixes one.
"use strict";
(function () {
  const PAUSE = { title: 700, heading: 500, caption: 500, p: 380 };
  const LENS = [100, 75, 50, 25, 10];
  const R = {
    on: false, state: "idle", gen: 0, list: [], pieces: [], i: 0, src: null, ctx: null, buf: new Map(),
    started: 0, dur: 0, spokenChars: 0, totalChars: 0, job: null, jobDone: true, autoPaused: false,
    userAt: 0, play: 0, segs: null, secs: null, note: "", part: "", lang: "en", voice: "bf_emma",
    settings: { read_speed: 1, read_len: 100, read_method: "abridge", read_voice: "auto" },
  };
  const isMd = () => !!document.querySelector(".markdown-body");
  const $id = (x) => document.getElementById(x);
  const say = (m, ms) => { if (typeof toast === "function") toast(m, ms || 5000); };
  const NAMES = { bf_emma: "Emma", ff_heart: "Odile" };
  // the language of what is read, from its commonest little words; only English and French have a voice here
  const FR = new Set("le la les des du un une et est que qui dans pour pas sur au aux avec ce cette ces il elle ils nous vous sont ont été plus mais où se sa son ses leur lui".split(" "));
  const EN = new Set("the and of to is that in for it with as was are be this not by from have which or an at his her they we you were".split(" "));
  function langOf(text) {
    let f = 0, e = 0;
    for (const w of text.toLowerCase().match(/[a-zà-ÿœ]+/g) || []) { if (FR.has(w)) f++; else if (EN.has(w)) e++; }
    return f > e ? "fr" : "en";
  }

  // ---------- the bar ----------
  const group = document.createElement("span");
  group.id = "readGroup"; group.hidden = true;
  // 2026-11-09c (Daniel, on the numbered bars: "One reading button": ok). What to read, the length and her speed are in
  // a small panel that opens from the ▾ beside 🔊 Read; Alt+R, [ and ] still work.
  group.innerHTML = `<button id="readBtn" title="Read aloud from the paragraph at the top of the screen (Alt+R pauses and resumes)">🔊 Read</button><button id="readStop" title="Stop reading" hidden>■</button><button id="readMore" title="What to read, how much, and how fast">▾</button>`;
  const pop = document.createElement("div");
  pop.id = "readPop"; pop.className = "popPanel"; pop.hidden = true;
  pop.innerHTML = `<label>What to read <select id="readPart" title="From the paragraph at the top of the screen, from there to the end of its section, or one section of the document (its table of contents, or its headings). A shorter length shortens only that part."><option value="here">From here</option><option value="sec">This section</option></select></label>
    <label>Length <select id="readLen" title="Word for word, or shortened on this computer to that share (⚙ Settings says how)">${LENS.map((p) => `<option value="${p}">${p === 100 ? "Full" : p + "%"}</option>`).join("")}</select></label>
    <label>Speed <span id="readSpSlot"></span></label>`;
  document.body.appendChild(pop);
  const btn = group.querySelector("#readBtn"), stopBtn = group.querySelector("#readStop"), lenSel = pop.querySelector("#readLen");
  const partSel = pop.querySelector("#readPart"), moreBtn = group.querySelector("#readMore");
  moreBtn.onclick = (ev) => { ev.currentTarget.blur(); if (window.vrPop) window.vrPop(moreBtn, pop); };
  const fsBtn = Object.assign(document.createElement("button"), { id: "fsRead", hidden: true, textContent: "🔊", title: "Read aloud (Alt+R)" });
  // Speed while she reads, on the top bar and the full-screen bar (Daniel, 2026-11-08c: "when I am full screen and I'm
  // listening, I want for sure to have the possibility to change the speed ... and even when ... not full screen").
  // A change is heard at once: the passage she is reading is made again at the new speed and goes on from where she was.
  const SPEED_TIP = "Reading speed: − slower, + faster (5 % a step; keys [ and ] while she reads). Double-click the number for normal speed.";
  function speedBox(id) {
    const b = document.createElement("span");
    b.id = id; b.className = "readSpeedBox"; b.hidden = true; b.title = SPEED_TIP;
    b.innerHTML = '<button class="spd" data-d="-1" title="Slower">−</button><span class="rate"></span><button class="spd" data-d="1" title="Faster">+</button>';
    b.querySelectorAll(".spd").forEach((x) => (x.onclick = () => { x.blur(); stepSpeed(+x.dataset.d); }));
    b.querySelector(".rate").ondblclick = () => setSpeed(1);
    return b;
  }
  const spBox = speedBox("readSpeedBox"), fsSpBox = speedBox("fsReadSpeed");
  pop.querySelector("#readSpSlot").replaceWith(spBox);
  spBox.hidden = false;

  function label() {
    const pct = R.totalChars ? Math.min(100, Math.round(100 * (R.spokenChars + partial()) / R.totalChars)) : 0;
    let t = "🔊 Read", tip = btn.dataset.tip0;
    if (R.state === "loading" || (R.state === "waiting" && !R.jobDone)) t = R.job && !R.jobDone && !R.pieces.length ? `⏳ ${R.to ? "translating…" : R.jobPart || "shortening…"}` : R.state === "waiting" ? `⏳ ${pct}%` : "⏳ …";
    else if (R.state === "playing") t = `⏸ ${pct}%`;
    else if (R.state === "paused" || R.state === "waiting") t = `▶ ${pct}%`;
    btn.textContent = t;
    btn.classList.toggle("reading", R.state !== "idle");
    btn.style.setProperty("--p", pct + "%");
    stopBtn.hidden = R.state === "idle";
    if (R.note) tip = `${R.note}. Alt+R pauses and resumes.`;
    btn.title = tip;
    fsBtn.textContent = R.state === "idle" ? "🔊 Read" : t;
    fsBtn.title = btn.title;
    const on = R.state !== "idle";
    for (const b of [spBox, fsSpBox]) b.querySelector(".rate").textContent = (+R.settings.read_speed).toFixed(2) + "x";
    fsSpBox.hidden = !on;      // the top bar's speed is in the ▾ panel, always there
  }
  btn.dataset.tip0 = btn.title;

  function partial() {
    if (R.state !== "playing" || !R.dur || !R.pieces[R.i]) return 0;
    const f = Math.min(1, (R.ctx.currentTime - R.started) / R.dur);
    return f * R.pieces[R.i].text.length;
  }

  // ---------- what to read ----------
  function mdSegments() {
    const body = document.querySelector(".markdown-body");
    const out = [], taken = new Set();
    for (const el of body.querySelectorAll("h1,h2,h3,h4,h5,h6,p,li,blockquote,figcaption,dt,dd")) {
      if (el.closest("pre,table") || [...taken].some((t) => t.contains(el))) continue;
      if (el.tagName === "LI" && el.querySelector("p")) continue;       // its paragraphs are read instead
      if (el.tagName === "BLOCKQUOTE" && el.querySelector("p")) continue;
      const c = el.cloneNode(true);
      c.querySelectorAll(".mdbadge, img, code.math, .katex").forEach((x) => x.remove());
      const text = c.textContent.replace(/\s+/g, " ").trim();
      if (!/[A-Za-zÀ-ÿ]{2}/.test(text)) continue;
      taken.add(el);
      const h = /^H[1-6]$/.test(el.tagName);
      out.push({ kind: h ? (el.tagName === "H1" && !out.some((s) => s.kind === "title") && !out.length ? "title" : "heading") : "p", text, el,
                 ...(h ? { level: +el.tagName[1] } : {}) });
    }
    return out;
  }
  function mdSections(segs) {  // each heading runs to the next one of its level or above
    const hs = segs.map((s, i) => [s, i]).filter(([s]) => s.level);
    return hs.map(([s, i], k) => {
      const nx = hs.slice(k + 1).find(([t]) => t.level <= s.level);
      return { title: s.text, level: s.level, start: i, end: nx ? nx[1] : segs.length };
    }).filter((x) => x.end > x.start + 1);
  }
  async function segments() {
    if (isMd()) { const segs = mdSegments(); R.secs = mdSections(segs); return segs; }
    if (!R.segs) {
      const j = await (await fetch("/api/read/segments")).json();
      R.segs = j.segments; R.secs = (j.sections && j.sections.list) || []; R.secsFrom = j.sections && j.sections.from;
    }
    return R.segs;
  }
  // the picker: two ways to start from the screen, then the document's sections
  function fillParts() {
    const keep = partSel.value;
    partSel.querySelectorAll("optgroup").forEach((g) => g.remove());
    const secs = R.secs || [];
    if (secs.length) {
      const g = document.createElement("optgroup");
      g.label = R.secsFrom === "contents" ? "Table of contents" : "Sections";
      const min = Math.min(...secs.map((x) => x.level));
      secs.forEach((x, k) => {
        const o = document.createElement("option");
        o.value = String(k);
        const t = x.title.length > 70 ? x.title.slice(0, 68) + "…" : x.title;
        o.textContent = "\u00a0\u00a0".repeat(Math.min(4, x.level - min)) + t + (x.page ? `  · p. ${x.page}` : "");
        g.appendChild(o);
      });
      partSel.appendChild(g);
    }
    partSel.value = [...partSel.options].some((o) => o.value === keep) ? keep : "here";
  }
  function inner(from) {  // the smallest section holding this paragraph
    let best = null;
    for (const x of R.secs || []) if (x.start <= from && from < x.end && (!best || x.end - x.start < best.end - best.start)) best = x;
    return best;
  }
  function topOf(s) {  // the segment's top, in the scroll box's coordinates
    const box = $id("pages");
    if (s.el) return s.el.getBoundingClientRect().top - box.getBoundingClientRect().top + box.scrollTop;
    const pe = S.pageEls[s.page];
    return pe ? pe.offsetTop + s.rect[1] * S.scale : 0;
  }
  function firstVisible(segs) {
    const top = $id("pages").scrollTop + 4;
    const k = segs.findIndex((s) => topOf(s) + 4 >= top);
    return k < 0 ? 0 : k;
  }

  // ---------- pieces: whole paragraphs once under way, short ones first so she starts quickly ----------
  // A dot after an abbreviation, an acronym, an initial or inside a number is not a sentence end (2026-11-09:
  // "Mr. Trump" was cut in two, "U.S." in three). Same list as the Article Reader's tts_text.py, which writes them out.
  const ABBR = new RegExp("(^|[^\\w.])(" + ("Mr Mrs Ms Dr Prof Sr Jr Gen Sen Rep Gov Lt Col Capt Sgt Rev Hon Pres Mt Ft Messrs St Ste "
    + "vs etc approx dept Inc Ltd Corp Co Bros Fig Figs Eq Ch Vol pp Ave Blvd Rd Sq Jan Feb Mar Apr Jun Jul Aug Sep Sept Oct Nov Dec "
    + "No p cf al ed eds Op M MM Mme Mmes Mlle Pr Me env chap vol éd av bd").split(" ").join("|") + ")\\.(?=\\s)", "g");
  function sentences(text) {
    const D = "․";   // ONE DOT LEADER stands in for a shielded dot
    const t = text.replace(ABBR, "$1$2" + D)
      .replace(/(^|[^\w.])((?:[A-Za-z]{1,2}\.){2,})(?!\w)/g, (m, a, b) => a + b.split(".").join(D))
      .replace(/(\d)\.(?=\d)/g, "$1" + D)
      .replace(/(^|\s)([A-Z])\.(?=\s+[A-Z])/g, "$1$2" + D);
    const parts = t.match(/[^.!?;…]+(?:[.!?;…]+["”’')\]]*|$)\s*|[.!?;…]+\s*/g) || [t];
    const out = [];
    for (const p of parts) {   // a terminator with no space after it did not end the sentence
      if (out.length && !/\s$/.test(out[out.length - 1])) out[out.length - 1] += p; else out.push(p);
    }
    return out.map((p) => p.split(D).join("."));
  }
  function split(text, cap) {
    if (text.length <= cap) return [text];
    const sents = sentences(text);
    const out = []; let cur = "";
    for (const s0 of sents) {
      const s = s0.trim(); if (!s) continue;
      if (s.length > cap) {   // one very long sentence: at commas, then words
        if (cur) { out.push(cur); cur = ""; }
        let c = "";
        for (const w of s.split(/\s+/)) { if ((c + " " + w).length > cap && c) { out.push(c); c = w; } else c = c ? c + " " + w : w; }
        if (c) out.push(c);
      } else if ((cur + " " + s).length > cap && cur) { out.push(cur); cur = s; }
      else cur = cur ? cur + " " + s : s;
    }
    if (cur) out.push(cur);
    return out;
  }
  function addPieces(items) {
    for (const it of items) {
      const cap = () => Math.min(700, Math.round(170 * Math.pow(1.5, R.pieces.length)));
      const parts = split(it.text, cap());
      parts.forEach((p, k) => R.pieces.push({ text: p, item: it, pause: k === parts.length - 1 ? PAUSE[it.kind] || 380 : 180 }));
      R.totalChars += parts.reduce((n, p) => n + p.length, 0);
      R.list.push(it);
    }
  }

  // ---------- audio ----------
  function audio(k) {
    const pc = R.pieces[k];
    if (!pc) return null;
    if (!R.buf.has(k)) {
      const gen = R.gen;
      R.buf.set(k, fetch("/api/read/speak", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: pc.text, speed: R.settings.read_speed, pause: pc.pause, voice: R.voice }) })
        .then(async (r) => { if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || r.statusText); return r.arrayBuffer(); })
        .then((b) => (gen === R.gen ? R.ctx.decodeAudioData(b) : null)));
    }
    return R.buf.get(k);
  }
  async function playFrom(k, swap) {
    const gen = R.gen, tok = ++R.play;
    if (k >= R.pieces.length) {
      if (!R.jobDone) { R.state = "waiting"; label(); setTimeout(() => gen === R.gen && R.state === "waiting" && playFrom(k), 500); return; }
      return finish();
    }
    R.i = k;
    if (R.state !== "playing" && R.state !== "paused") { R.state = "loading"; label(); }
    let b;
    try { b = await audio(k); } catch (e) { if (gen !== R.gen) return; say(`${NAMES[R.voice] || "The voice"} could not read: ${e.message}`, 8000); stop(); return; }
    if (gen !== R.gen || !b || tok !== R.play) return;    // stopped, or a newer start (a speed change) took over
    let off = 0;
    if (swap && R.src) {   // the same passage at a new speed: from where the old one had got to
      off = Math.min(0.97, Math.max(0, (R.ctx.currentTime - R.started) / R.dur)) * b.duration;
      const old = R.src; R.src = null; old.onended = null;
      try { old.stop(); } catch { /* ended */ }
    }
    for (let j = k + 1; j <= k + 3; j++) audio(j);           // the next ones are made while this one plays
    for (const j of R.buf.keys()) if (j < k - 1) R.buf.delete(j);
    const src = R.ctx.createBufferSource();
    src.buffer = b; src.connect(R.ctx.destination);
    src.onended = () => { if (gen !== R.gen || R.src !== src) return; next(k); };
    R.src = src; R.dur = b.duration; R.started = R.ctx.currentTime - off;
    if (R.state !== "paused") R.state = "playing";
    if (!swap) show(R.pieces[k].item);
    src.start(0, off);
    label();
  }
  let saveT = 0;
  function setSpeed(v) {
    v = Math.round(Math.min(2, Math.max(0.5, v)) * 100) / 100;
    if (v === +R.settings.read_speed) return;
    R.settings.read_speed = v; R.buf.clear(); label();
    clearTimeout(saveT); saveT = setTimeout(() => saveSetting({ read_speed: v }), 700);
    const s = $id("readSec"); if (s && s.fill) s.fill();
    fsSpBox.classList.add("flash"); setTimeout(() => fsSpBox.classList.remove("flash"), 1500);
    if (R.src && (R.state === "playing" || R.state === "paused")) playFrom(R.i, true);
  }
  const stepSpeed = (d) => setSpeed(+R.settings.read_speed + 0.05 * d);
  function next(k) {  // characters are counted per item, so a shortened reading still ends at 100 %
    R.spokenChars = R.pieces.slice(0, k + 1).reduce((n, p) => n + p.text.length, 0);
    playFrom(k + 1);
  }
  function finish() {
    const what = R.part ? `Finished “${R.part}”.` : "Finished reading.";
    stop(); say(R.note ? `${what} ${R.note}.` : what, 5000);
  }

  // ---------- where she is ----------
  let marks = [], markEl = null;
  function clearMark() { marks.forEach((m) => m.remove()); marks = []; if (markEl) markEl.classList.remove("readcur"); markEl = null; }
  function show(it) {
    clearMark();
    if (!it || it.seg == null) return;
    const s = it.seg;
    if (s.el) { markEl = s.el; s.el.classList.add("readcur"); }
    else {
      for (const p of [{ page: s.page, rect: s.rect }, ...(s.more || [])]) {
        const pe = S.pageEls[p.page]; if (!pe) continue;
        const d = document.createElement("div"); d.className = "readcur";
        place(d, [p.rect[0] - 3, p.rect[1] - 2, p.rect[2] + 3, p.rect[3] + 2]); d.dataset.scale = S.scale; d._r = p.rect;
        pe.querySelector(".layer").appendChild(d); marks.push(d);
      }
    }
    follow(s);
  }
  function follow(s) {
    if (Date.now() - R.userAt < 6000) return;              // he is looking somewhere else: leave the page alone
    const box = $id("pages"), t = topOf(s), h = s.el ? s.el.offsetHeight : (s.rect[3] - s.rect[1]) * S.scale;
    if (t < box.scrollTop + 10 || t + Math.min(h, box.clientHeight * 0.5) > box.scrollTop + box.clientHeight - 10) {
      R.auto = Date.now(); box.scrollTop = t - box.clientHeight / 4;
    }
  }
  setInterval(() => {  // after a zoom, the box follows the paragraph
    for (const d of marks) if (+d.dataset.scale !== S.scale) { place(d, [d._r[0] - 3, d._r[1] - 2, d._r[2] + 3, d._r[3] + 2]); d.dataset.scale = S.scale; }
    if (R.state === "playing") label();
  }, 250);
  const pagesEl = $id("pages");
  for (const ev of ["wheel", "mousedown", "touchmove"]) pagesEl.addEventListener(ev, () => (R.userAt = Date.now()), { passive: true });
  document.addEventListener("keydown", (e) => { if (["PageUp", "PageDown", "ArrowUp", "ArrowDown", "Home", "End", " "].includes(e.key)) R.userAt = Date.now(); }, true);

  // ---------- start, pause, stop ----------
  async function start() {
    stop(true);
    const gen = ++R.gen;
    R.ctx = R.ctx || new AudioContext();
    if (R.ctx.state === "suspended") await R.ctx.resume();
    R.state = "loading"; R.note = ""; R.userAt = 0; label();
    let segs;
    try { segs = await segments(); } catch (e) { say("Could not read the text: " + e.message); stop(); return; }
    if (gen !== R.gen) return;
    fillParts();
    let from = firstVisible(segs), to = segs.length;
    R.part = "";
    const pick = partSel.value;
    if (pick === "sec") { const x = inner(from); if (x) { to = x.end; R.part = x.title; } }
    else if (pick !== "here" && R.secs[+pick]) { const x = R.secs[+pick]; from = x.start; to = x.end; R.part = x.title; }
    const rest = segs.slice(from, to).filter((s) => s.text);
    if (!rest.length) { say("No text to read here."); stop(); return; }
    const items = rest.map((s) => ({ text: s.text, kind: s.kind, seg: s }));
    R.lang = langOf(items.map((x) => x.text).join(" ").slice(0, 6000));
    R.voice = R.settings.read_voice && R.settings.read_voice !== "auto" ? R.settings.read_voice : (R.lang === "fr" ? "ff_heart" : "bf_emma");
    // 2026-11-09 (Daniel: "if I select Odile in French, then it should read in French, even though the original text
    // is in English"): a voice fixed in ⚙ in the other language reads a translation made on this computer
    R.to = (R.voice === "ff_heart" ? "fr" : "en") === R.lang ? "" : (R.voice === "ff_heart" ? "fr" : "en");
    label();
    const pct = +lenSel.value;
    if (pct >= 100 && !R.to) { R.jobDone = true; addPieces(items); return playFrom(0); }
    // shortened: the local model chooses (or rewrites); the title and the headings of what stays are read as written
    const method = R.settings.read_method;
    R.jobDone = false;
    let j;
    // a section's own titles (above its first paragraph) are its headline: always read, and the model is told so
    const lead = R.part ? Math.max(0, items.findIndex((x) => x.kind === "p" || x.kind === "caption")) : 0;
    try {
      j = await (await fetch("/api/read/shorten", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ segments: items.map(({ kind, text }, k) => ({ kind: k < lead ? "title" : kind, text })), percent: pct, method, lang: R.lang, to: R.to }) })).json();
    } catch (e) { say("Shortening failed; reading in full."); R.jobDone = true; addPieces(items); return playFrom(0); }
    R.job = j.job; R.rwHave = 0;
    if (R.to) playFrom(0);       // a translation: she starts on its first paragraph (the title, translated) as soon as it is ready
    else if (method === "rewrite") {   // she starts on the title and the first rewritten part while the model writes the rest
      if (lead) addPieces(items.slice(0, lead));
      else { const t = items.find((x) => x.kind === "title"); if (t) addPieces([t]); }
      playFrom(0);
    }
    poll(gen, items, R.to ? "rewrite" : method);   // a translation arrives like a rewrite: new paragraphs, in order
  }
  async function poll(gen, items, method) {
    if (gen !== R.gen) return;
    let j;
    try { j = await (await fetch(`/api/read/shorten/${R.job}`)).json(); } catch { j = { state: "error", error: "the app did not answer" }; }
    if (gen !== R.gen) return;
    R.jobPart = j.parts > 1 ? `part ${Math.min(j.done_parts + 1, j.parts)} of ${j.parts}` : "shortening…";
    if (method === "rewrite" && j.paragraphs) {
      const add = j.paragraphs.slice(R.rwHave).map((p) => ({ text: p.text, kind: "p", seg: null }));
      R.rwHave += add.length; addPieces(add);
    }
    if (j.state === "running") { label(); setTimeout(() => poll(gen, items, method), 1000); return; }
    R.jobDone = true;
    if (j.state === "error") { say(`Shortening failed (${j.error}); reading in full.`, 8000); }
    if (j.refused) say(R.to ? `Not translated: ${j.refused}. Reading the rest in the original.` : `Not shortened: ${j.refused}. Reading the rest in full.`, 9000);
    if (method === "abridge") {
      const keep = j.state === "done" ? j.keep : items.map((_, k) => k);
      addPieces(keep.map((k) => items[k]));
      R.note = j.note || "";
      playFrom(0);
    } else {
      R.note = (j.note || "") + (j.names && j.names.length ? `. Check: ${j.names.join(", ")} ${j.names.length > 1 ? "are" : "is"} not in the document` : "");
      if (j.state === "error" && !R.rwHave) addPieces(items.filter((x) => x.kind !== "title"));
      if (j.names && j.names.length) say(`Rewritten by the local model. Check: ${j.names.join(", ")} ${j.names.length > 1 ? "are" : "is"} not in the document.`, 10000);
    }
    if (R.note && method === "abridge") say(R.note, 5000);
    label();
  }
  function pause() { if (R.state === "playing") { R.ctx.suspend(); R.state = "paused"; label(); } }
  function resume() { if (R.state === "paused") { R.ctx.resume(); R.state = R.src ? "playing" : "loading"; label(); if (!R.src) playFrom(R.i); } }
  function stop(quiet) {
    R.gen++;
    if (R.src) { try { R.src.onended = null; R.src.stop(); } catch { /* not started */ } }
    if (R.ctx && R.ctx.state === "suspended") R.ctx.resume();
    Object.assign(R, { src: null, state: "idle", list: [], pieces: [], i: 0, spokenChars: 0, totalChars: 0, job: null, jobDone: true, autoPaused: false });
    R.buf.clear(); clearMark();
    if (!quiet) label();
  }
  function toggle() {
    if (R.state === "idle") start();
    else if (R.state === "playing") pause();
    else if (R.state === "paused") resume();
  }
  btn.onclick = () => { btn.blur(); toggle(); };
  fsBtn.onclick = () => { fsBtn.blur(); toggle(); };
  stopBtn.onclick = () => { stopBtn.blur(); stop(); };
  partSel.onchange = async () => {
    partSel.blur();
    const x = partSel.value !== "here" && partSel.value !== "sec" && R.secs && R.secs[+partSel.value];
    if (x) {   // show where it starts
      const s = (await segments())[x.start];
      if (s) { R.auto = Date.now(); $id("pages").scrollTop = topOf(s) - 12; }
    }
    R.userAt = 0;
    if (R.state !== "idle") start();
  };
  partSel.addEventListener("mousedown", () => { if (isMd()) { R.secs = mdSections(mdSegments()); fillParts(); } });
  lenSel.onchange = () => {
    lenSel.blur();
    saveSetting({ read_len: +lenSel.value });
    if (R.state !== "idle") start();   // the new length from the paragraph now on screen
  };
  document.addEventListener("keydown", (e) => {
    const typing = /INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName) || document.activeElement.isContentEditable;
    if (e.altKey && !e.ctrlKey && (e.key === "r" || e.key === "R") && !typing && !group.hidden) { e.preventDefault(); toggle(); }
    if ((e.key === "[" || e.key === "]") && !e.ctrlKey && !e.altKey && !typing && R.state !== "idle") { e.preventDefault(); stepSpeed(e.key === "]" ? 1 : -1); }
  });

  // She is quiet while the microphone is open: a comment never records her, and she goes on when it is done.
  if (navigator.mediaDevices && navigator.mediaDevices.getUserMedia) {
    const gum = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
    navigator.mediaDevices.getUserMedia = function (c) {
      if (R.state === "playing") { pause(); R.autoPaused = true; }
      return gum(c);
    };
  }
  let quietSince = 0;
  setInterval(() => {
    if (!R.autoPaused || R.state !== "paused") { quietSince = 0; return; }
    if (S.rec) { quietSince = 0; return; }
    if (!quietSince) quietSince = Date.now();
    if (Date.now() - quietSince > 800) { R.autoPaused = false; quietSince = 0; resume(); }
  }, 200);
  window.addEventListener("pagehide", () => stop(true));
  new MutationObserver(() => { if ($id("closedScreen") && R.state !== "idle") stop(); }).observe(document.body, { childList: true });

  // ---------- ⚙: Emma's speed and how a shorter reading is made ----------
  async function saveSetting(patch) {
    Object.assign(R.settings, patch);
    try { await fetch("/api/settings", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(patch) }); } catch { /* restarting */ }
  }
  function settingsCard() {
    const panel = $id("settings"); if (!panel || $id("readSec")) return;
    const sec = document.createElement("section"); sec.id = "readSec";
    sec.innerHTML = `<h4>🔊 Reading aloud</h4>
      <div class="setRow"><b>Voice</b>
        <label><input type="radio" name="readVoice" value="auto"> By the language of the text: Emma in English, Odile in French</label>
        <label><input type="radio" name="readVoice" value="bf_emma"> Always Emma (English)</label>
        <label><input type="radio" name="readVoice" value="ff_heart"> Always Odile (French)</label></div>
        <div class="note">Always Emma or always Odile reads a document in the other language as a translation, made on
        this computer by the same local model as the shortening, paragraph by paragraph while she reads. A translation
        is a paraphrase: check anything that matters in the original.</div>
      <div class="setRow"><b>Speed</b> <input type="range" id="readSpeed" min="0.5" max="2" step="0.05"> <span id="readSpeedV"></span>
        <div class="note">🔊 Read on the top bar reads the document from the paragraph at the top of the screen, in a voice made
        on this computer. Beside it, choose what to read: from here, from here to the end of the section, or one section
        (an article of a magazine, a chapter: from the PDF's table of contents, or its headings); a shorter length then
        shortens only that section. Alt+R pauses and resumes. She pauses by herself while you dictate a comment and goes
        on when you stop. Reference lists, page headers and page numbers are skipped.</div></div>
      <div class="setRow"><b>When the length is shorter than Full</b>
        <label><input type="radio" name="readMethod" value="abridge"> Keep the key paragraphs (as written)</label>
        <label><input type="radio" name="readMethod" value="rewrite"> Rewrite it shorter</label>
        <div class="note">Both use a small language model on this computer, only when no other heavy job holds it (otherwise
        the document is read in full and a message says why). Keep the key paragraphs: the model scores each paragraph and
        the most important ones are read word for word, in order; the paragraph being read is still marked on the page.</div>
        <div id="readWarn" class="warn" hidden>Rewriting reads more smoothly but is a paraphrase: in tests the model added names
        the text never states. Any name it writes that is not in the document is listed when it finishes. Nothing is
        marked on the page.</div></div>`;
    const saving = [...panel.querySelectorAll("section")].find((x) => /Saving/.test(x.querySelector("h4")?.textContent || ""));
    panel.insertBefore(sec, saving || null);
    const sp = sec.querySelector("#readSpeed"), spv = sec.querySelector("#readSpeedV");
    const fill = () => {
      sp.value = R.settings.read_speed; spv.textContent = (+R.settings.read_speed).toFixed(2) + "x";
      for (const r of sec.querySelectorAll('input[name="readMethod"]')) r.checked = r.value === R.settings.read_method;
      for (const r of sec.querySelectorAll('input[name="readVoice"]')) r.checked = r.value === (R.settings.read_voice || "auto");
      sec.querySelector("#readWarn").hidden = R.settings.read_method !== "rewrite";
    };
    sp.oninput = () => { spv.textContent = (+sp.value).toFixed(2) + "x"; };
    sp.onchange = () => setSpeed(+sp.value);
    for (const r of sec.querySelectorAll('input[name="readMethod"]')) r.onchange = () => { saveSetting({ read_method: r.value }); fill(); };
    for (const r of sec.querySelectorAll('input[name="readVoice"]')) r.onchange = () => {
      saveSetting({ read_voice: r.value }); fill();
      if (R.state !== "idle") start();   // the new voice from the paragraph now on screen
    };
    sec.fill = fill; fill();
  }

  // ---------- only where the voice is on this computer ----------
  (async function init() {
    let st;
    try { st = await (await fetch("/api/read/status")).json(); } catch { return; }
    if (!st.available) return;
    try { Object.assign(R.settings, await (await fetch("/api/settings")).json()); } catch { /* defaults */ }
    lenSel.value = String(LENS.includes(+R.settings.read_len) ? R.settings.read_len : 100);
    const header = document.querySelector("header"), spacer = header && header.querySelector(".spacer");
    if (!header) return;
    const after = $id("toggleList") || spacer;   // right after Comments (2026-11-09c)
    if (after) after.after(group); else header.appendChild(group);
    group.hidden = false;
    const fsbar = $id("fsbar");
    if (fsbar) { fsbar.insertBefore(fsBtn, $id("fsSearch") || null); fsBtn.hidden = false; fsBtn.after(fsSpBox); }
    fsBtn.dataset.idle = "🔊 Read";
    settingsCard();
    try { if (isMd()) R.secs = mdSections(mdSegments()); else await segments(); fillParts(); } catch { /* filled when reading */ }
    if (window.vrRoomy) window.vrRoomy();
    const gear = $id("settingsBtn"); if (gear) gear.addEventListener("click", () => { const s = $id("readSec"); if (s && s.fill) s.fill(); });
    label();
  })();
  window.readAloud = { R, start, pause, resume, stop, segments };   // for tests
})();
