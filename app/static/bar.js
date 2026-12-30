// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 Daniel Attinger
// The top bar and the full-screen bar after Daniel's comments on the numbered bars (version 2026-11-09c). Loaded last
// by the PDF, Markdown and video windows. Daniel: "17 or 21 look overwhelming"; Comments "should be more prominently
// displayed ... presented as a toggle switch"; "the zoom level a single button instead of those three buttons"; in
// full screen "we probably want to also see ... the zoom level"; "I am wary of icons, people should not need a glossary
// to use an app. I prefer buttons with full words", icons "only if that space saving is needed".
// Here: the small panels that open under a button (zoom; reading opens its own through vrPop), the Comments switch
// in step with the list, Copy in full screen, and words that give way to icons only while the bar does not fit.
"use strict";
(function () {
  const $ = (id) => document.getElementById(id);

  // ---------- a panel under (or, in the full-screen column, beside) the button that opens it ----------
  let open = null;
  function close() { if (open) { open.panel.hidden = true; open.btn.classList.remove("open"); open = null; } }
  window.vrPop = function (btn, panel) {
    const again = open && open.panel === panel && open.btn === btn;
    close();
    if (again) return;
    panel.hidden = false; btn.classList.add("open");
    open = { btn, panel };
    const r = btn.getBoundingClientRect(), w = panel.offsetWidth, h = panel.offsetHeight;
    const side = btn.closest("#fsbar") && getComputedStyle($("fsbar")).flexDirection === "column";
    let x = side ? r.right + 8 : r.left, y = side ? r.top : r.bottom + 6;
    x = Math.max(8, Math.min(x, innerWidth - w - 8)); y = Math.max(8, Math.min(y, innerHeight - h - 8));
    panel.style.left = x + "px"; panel.style.top = y + "px";
    if (typeof panel.onopen === "function") panel.onopen();
  };
  document.addEventListener("mousedown", (ev) => {
    if (open && !open.panel.contains(ev.target) && !open.btn.contains(ev.target)) close();
  }, true);
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && open) { close(); ev.preventDefault(); ev.stopImmediatePropagation(); }
  }, true);
  window.addEventListener("resize", close);

  // ---------- zoom: one button, the rest in its panel ----------
  const zp = $("zoomPop");
  if (zp) {
    const isMd = () => typeof S !== "undefined" && S.doc && S.doc.type === "md";
    for (const id of ["zoomBtn", "fsZoom"]) if ($(id)) $(id).onclick = (ev) => { ev.currentTarget.blur(); vrPop(ev.currentTarget, zp); };
    zp.onopen = () => { for (const b of zp.querySelectorAll(".fitBtn")) b.hidden = isMd(); sync(); };
    const sync = () => {
      const t = $("zoomLabel").textContent;
      if ($("fsZoomLabel")) $("fsZoomLabel").textContent = t;
      $("zoomPopLabel").textContent = t;
      if (document.activeElement !== $("zoomRange")) $("zoomRange").value = parseInt(t, 10) || 100;
    };
    new MutationObserver(sync).observe($("zoomLabel"), { childList: true, characterData: true, subtree: true });
    $("zoomRange").oninput = () => zoom(+$("zoomRange").value / 100 / S.scale);
    $("zoomRange").onchange = () => $("zoomRange").blur();
    $("zoomFitW").onclick = () => zoom(fitScale() / S.scale);
    $("zoomFitH").onclick = () => {
      const maxH = Math.max(...S.doc.pages.map((p) => p.h));
      zoom(($("pages").clientHeight - 12) / maxH / S.scale);
    };
    sync();
  }

  // ---------- Comments: a switch, on while the list shows ----------
  const list = $("list");
  if (list) {
    const show = () => {
      const on = !list.classList.contains("hidden");
      for (const id of ["toggleList", "fsList"]) {
        const b = $(id); if (!b) continue;
        b.classList.toggle("on", on); b.setAttribute("aria-checked", on);
      }
    };
    new MutationObserver(show).observe(list, { attributes: true, attributeFilter: ["class"] });
    show();
  }

  // ---------- Copy in full screen too ----------
  if ($("fsCopy")) $("fsCopy").onclick = (ev) => { ev.currentTarget.blur(); copyMode(!S.copyMode); };

  // ---------- a microphone left open: said aloud, never stopped (version 2026-11-09d) ----------
  // Daniel, after a comment that went on recording a phone call for three minutes: "I do not want the microphone to
  // stop abruptly. What you could add are spoken messages: hey the microphone is still open, it has been 3 minutes,
  // then repeat the messages every minute." The voice is one of the computer's own (localService: never a voice from
  // the internet), and the recording pauses while it speaks, so the reminder is not written into the comment.
  const FIRST_S = 180, EVERY_S = 60;
  const rem = { take: null, next: FIRST_S };
  setInterval(() => {
    if (typeof S === "undefined" || !S.rec || !S.recStart) { rem.take = null; return; }
    if (rem.take !== S.rec) { rem.take = S.rec; rem.next = FIRST_S; }   // a new recording starts the count again
    const s = (Date.now() - S.recStart) / 1000;
    if (s < rem.next) return;
    rem.next += EVERY_S;
    remind(Math.round(s / 60));
  }, 1000);
  function remind(min) {
    const text = `Hey, the microphone is still open. It has been ${min} minute${min > 1 ? "s" : ""}.`;
    if (typeof toast === "function") toast("🎤 " + text + " Stop it with Ctrl+Enter or the Stop button.", 8000);
    const syn = window.speechSynthesis;
    const voices = syn ? syn.getVoices().filter((v) => v.localService) : [];
    if (!voices.length) return;                         // no voice on this computer: the toast alone
    const u = new SpeechSynthesisUtterance(text);
    u.voice = voices.find((v) => /^en(-|_|$)/i.test(v.lang) && v.default) || voices.find((v) => /^en/i.test(v.lang)) || voices[0];
    u.lang = u.voice.lang;
    const rec = S.rec;
    try { if (rec.state === "recording") rec.pause(); } catch { /* stopped meanwhile */ }
    let done = false;
    const back = () => {
      if (done) return; done = true;
      setTimeout(() => { try { if (S.rec === rec && rec.state === "paused") rec.resume(); } catch { /* stopped */ } }, 250);
    };
    u.onend = u.onerror = back;
    setTimeout(back, 12000);                            // in case the voice never reports its end
    syn.cancel(); syn.speak(u);
  }
  if (window.speechSynthesis) speechSynthesis.getVoices();   // the list fills in the background

  // ---------- words first; icons only while the bar does not fit ----------
  // Least used first. A wider window gives the words back. Full screen is not in the list: it always keeps its words
  // (Daniel, 2026-11-11, TODO item 9: "I don't like so much to have icons. I prefer to have the meaning written").
  // Settings and Help come next, then the logo steps aside, then the switch drops the word "Comments" (switch and count
  // stay): only when pills (⏳ with ⚠ or 🛡) still leave no room in a narrow window, about 1,000 px (11-11b).
  // null: the first text goes (zoom keeps "150% ▾", Comments keeps its switch and count); "hide": the element hides.
  const SHORT = [["copyBtn", "📋"], ["searchBtn", "🔍"], ["zoomBtn", null], ["settingsBtn", "⚙"], ["helpBtn", "?"],
                 ["labLink", "hide"], ["toggleList", null]];
  function roomy() {
    const h = document.querySelector("header"); if (!h || h.hidden) return;
    const full = () => h.scrollWidth > h.clientWidth + 1;
    for (const [id, icon] of SHORT) {
      const b = $(id);
      if (!b || !b.dataset.words) continue;
      if (icon === "hide") b.style.display = "";
      else if (icon) b.textContent = b.dataset.words; else b.firstChild.textContent = b.dataset.words;
      delete b.dataset.words;
    }
    for (const [id, icon] of SHORT) {
      if (!full()) break;
      const b = $(id); if (!b || (b.offsetParent === null && icon !== "hide")) continue;
      if (icon === "hide") { b.dataset.words = "1"; b.style.display = "none"; }
      else if (icon) { b.dataset.words = b.textContent; b.textContent = icon; }
      else { b.dataset.words = b.firstChild.textContent; b.firstChild.textContent = ""; }
    }
  }
  window.vrRoomy = roomy;
  window.addEventListener("resize", roomy);
  setInterval(roomy, 1000);                           // reading changes 🔊 Read's width while she reads
  setTimeout(roomy, 300);
})();
