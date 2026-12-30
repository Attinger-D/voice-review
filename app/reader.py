# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Daniel Attinger
"""Read the document aloud, in full or shortened (Daniel, 2026-11-08: "add these functionalities of reading the
original document (pdf, md) and summarizing" from the Article Reader browser extension).

Nothing here makes a voice or a summary of its own. It uses the Article Reader's two parts, so there is one voice and
one shortening method on the computer:
  * the voice: the Article Reader's local voice server (Kokoro, voice bf_emma, 127.0.0.1:5123), started on demand
    the same way the extension starts it (its native_host.py), and stopping itself after 30 minutes unused;
  * the length: its summarize.py (local Ollama; "abridge" keeps the key paragraphs as written, "rewrite" rewrites
    them shorter and lists any name that is not in the document). It takes the laptop's slot only if the slot is
    free right now, and says why when it is not; then the document is read in full.
Where the Article Reader is not installed (its folder is "reader_dir" in config.json), the window shows no Read button.

Voices (2026-11-08b, Daniel: "add voice in French, because I often read in French"): Emma (bf_emma) and Siwis (ff_siwis,
Kokoro's one French voice, a clear female voice; checked by transcribing her back: word for word). The window picks one
by the language of what is read, unless ⚙ says otherwise.

Sections (2026-11-08b, Daniel: a PDF "has multiple articles. So we should have a way to first select only the section
... and then ask the software to read only 30% ... of that article"): from the PDF's table of contents (its bookmarks)
when it has one, else from the headings found below. The length then applies to that section only.

PDF text: the page's text blocks with their font sizes, so headings, the title and figure captions are told apart;
running headers and footers (the same text on many pages), page numbers, equation and table debris, and everything
after the References heading are left out; a paragraph broken by a column or page end is joined again.
"""
from __future__ import annotations

import importlib.util
import re
import statistics
import sys
import threading
import time
import urllib.request
from collections import Counter
from pathlib import Path

VOICE = "http://127.0.0.1:5123"
CHUNK_WORDS = 3500       # a long paper is shortened a part at a time: the model's context is ~16k tokens
_mods: dict[str, object] = {}
_start_lock = threading.Lock()
_jobs: dict[str, dict] = {}
# French: Kokoro's ff_siwis half and half with af_heart (local_tts.BLENDS), Daniel's pick of 24 local French voices
# (2026-11-08c; he did not like ff_siwis alone)
VOICES = {"auto": "", "bf_emma": "Emma (English)", "ff_heart": "Odile (French)"}
LANG_NAMES = {"en": "English", "fr": "French"}


def available(d: Path):
    if d == Path(""):
        return False, "The Article Reader is not installed."
    if not (d / "reader_server.py").is_file():
        return False, f"The Article Reader is not installed ({d})."
    return True, ""


def _module(d: Path, name: str):
    if name not in _mods:
        spec = importlib.util.spec_from_file_location(f"article_reader_{name}", d / f"{name}.py")
        m = importlib.util.module_from_spec(spec)
        sys.path.insert(0, str(d))
        spec.loader.exec_module(m)
        _mods[name] = m
    return _mods[name]


def voice_up(timeout=1.5) -> bool:
    try:
        return urllib.request.urlopen(VOICE + "/health", timeout=timeout).status == 200
    except Exception:  # noqa: BLE001
        return False


def ensure_voice(d: Path, wait_s=60):
    """Start Emma's voice server if it is not answering (as the extension does), and wait until it does."""
    if voice_up():
        return
    with _start_lock:
        if voice_up():
            return
        _module(d, "native_host").start_server()
        t0 = time.time()
        while time.time() - t0 < wait_s:
            time.sleep(0.5)
            if voice_up():
                return
    raise RuntimeError("Emma's voice did not start (see server.log in the Article Reader folder).")


def speak(d: Path, text: str, speed: float, pause_ms: int, voice: str = "") -> bytes:
    import json
    ensure_voice(d)
    body = json.dumps({"text": text, "speed": speed, "pause_ms": pause_ms,
                       **({"voice": voice} if voice in VOICES and voice != "auto" else {})}).encode()
    req = urllib.request.Request(VOICE + "/speak", data=body, method="POST",
                                 headers={"Content-Type": "application/json"})  # no Origin: the server accepts it
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.read()


# ------------------------------------------------------------------ PDF text in reading order
_REFS = re.compile(r"^\s*(\d+\.?\s*)?(references|bibliography|literature cited|works cited|r\s*e\s*f\s*e\s*r\s*e\s*n\s*c\s*e\s*s)\s*$", re.I)
_CAPTION = re.compile(r"^\s*(fig\.?|figure|table|tab\.|scheme|supplementary figure)\s*[A-Z]?\d", re.I)
_CITE = re.compile(r"^\s*\[\d+\]\s")
_SECNO = re.compile(r"^\s*((\d+(\.\d+)*|[IVXL]+|[A-H])\.?)\s+\S")
_MATH = re.compile(r"[=∑∫⟨⟩∂∇√≤≥±×≈∝]|[a-zA-Z]\s*[+\-/]\s*[a-zA-Z]")
_END = re.compile(r"[.!?:;)\]\"'’”]\s*$")


def _norm(t: str) -> str:
    return re.sub(r"\d+", "#", re.sub(r"\s+", " ", t.strip().lower()))


def _join_lines(lines):
    out = ""
    for ln in lines:
        ln = ln.strip()
        if not ln:
            continue
        if out.endswith("-") and ln[:1].islower() and len(out) > 1 and out[-2].isalpha():
            out = out[:-1] + ln            # "exam-" + "ple"
        else:
            out = (out + " " + ln) if out else ln
    return re.sub(r"\s+", " ", out).strip()


def pdf_segments(doc, keep_size=False):
    """[{kind, text, page, rect}] in reading order: kind title | heading | p | caption."""
    raw = []
    sizes = Counter()
    for pno in range(len(doc)):        # doc: a pdf_free / pdf_mupdf Doc (2026-11-18)
        H = doc.page_size(pno)[1]
        for b in doc.text_blocks(pno):
            if b.get("type") != 0 or any(abs(ln.get("dir", (1, 0))[0]) < 0.9 for ln in b["lines"]):
                continue                               # pictures, and sideways text (the arXiv stamp)
            lines, bmax, bold, nch = [], 0.0, 0, 0
            blines, drop = b["lines"], ""
            if len(blines) > 1:   # a drop cap: one big letter on a line of its own ("A" + "u lendemain")
                t0 = "".join(sp["text"] for sp in blines[0]["spans"]).strip()
                s1 = max((sp["size"] for sp in blines[1]["spans"] if sp["text"].strip()), default=0)
                if len(t0) == 1 and t0.isalpha() and s1 and max(sp["size"] for sp in blines[0]["spans"]) >= 1.6 * s1:
                    drop, blines = t0, blines[1:]
            for ln in blines:
                t = "".join(s["text"] for s in ln["spans"])
                lines.append(t)
                for s in ln["spans"]:
                    k = len(s["text"].strip())
                    sizes[round(s["size"], 1)] += k
                    nch += k
                    bmax = max(bmax, s["size"]) if k else bmax
                    bold += k if (s["flags"] & 16) else 0
            text = drop + _join_lines(lines)
            if text:
                y0, y1 = b["bbox"][1], b["bbox"][3]
                raw.append({"page": pno, "rect": [round(v, 2) for v in b["bbox"]], "text": text,
                            "size": bmax, "bold": nch and bold / nch > 0.6,
                            "margin": y1 < 0.07 * H or y0 > 0.93 * H})
    if not raw:
        return []
    body = max(sizes.items(), key=lambda kv: kv[1])[0] if sizes else 10
    npages = len(doc)
    seen = Counter(_norm(r["text"]) for r in raw if len(r["text"]) < 120)
    segs = []
    for r in raw:
        t = r["text"]
        letters = sum(c.isalpha() for c in t)
        if letters < 3 or letters < 0.5 * len(t.replace(" ", "")):
            continue                                   # page numbers, equations, table cells
        if npages >= 3 and len(t) < 120 and seen[_norm(t)] >= max(3, npages * 0.3):
            continue                                   # running header or footer
        words = len(t.split())
        if r["size"] < 0.8 * body and words <= 80 and not _CAPTION.match(t):
            continue                                   # a short block all in fine print: a magazine's masthead box
        if r["margin"] and words <= 15:
            continue                                   # in the top or bottom margin: journal line, page number
        if _REFS.match(t) or t.lstrip().startswith("[1] "):
            break                                      # nobody wants the reference list read out
        if _CITE.match(t):
            continue
        toks = t.split()
        if (len(toks) >= 3 and sum(len(x) == 1 for x in toks) > 0.4 * len(toks)) or (words <= 25 and _MATH.search(t)):
            continue                                   # an equation, or letter-spaced debris
        upper = sum(c.isupper() for c in t) / max(letters, 1)
        if _CAPTION.match(t):
            kind = "caption"
        elif words <= 16 and not _END.search(t) and (r["size"] >= body * 1.12 or (r["bold"] and words <= 10)
                                                     or (words <= 10 and (upper > 0.8 or (_SECNO.match(t) and upper > 0.3)))):
            kind = "heading"
        else:
            kind = "p"
        segs.append({"kind": kind, "text": t, "page": r["page"], "rect": r["rect"], "size": r["size"]})
    # the largest heading on the first page is the title
    first = [s for s in segs if s["page"] == 0 and s["kind"] == "heading"]
    if first:
        max(first, key=lambda s: s["size"])["kind"] = "title"
    # a paragraph broken by a column or page end: join it with the next one when that starts in lower case
    out = []
    for s in segs:
        prev = out[-1] if out else None
        if (prev and prev["kind"] == "p" and s["kind"] == "p" and not _END.search(prev["text"])
                and s["text"][:1].islower()):
            prev["text"] = (prev["text"][:-1] + s["text"]) if prev["text"].endswith("-") else prev["text"] + " " + s["text"]
            prev.setdefault("more", []).append({"page": s["page"], "rect": s["rect"]})
            continue
        out.append(s)
    if not keep_size:
        for s in out:
            s.pop("size", None)
    return out


def _letters(t: str) -> str:
    return "".join(c for c in t.lower() if c.isalnum())


def _find(segs, title: str, pno: int) -> int:
    """The segment where a table-of-contents entry starts: its title on its page, else the page's first segment."""
    nt = _letters(title)
    on = [i for i, s in enumerate(segs) if s["page"] == pno]
    for i in on:
        ns = _letters(segs[i]["text"])
        if nt and ns and (ns.startswith(nt) or (nt.startswith(ns) and len(ns) >= 0.5 * len(nt))):
            return i
    later = [i for i, s in enumerate(segs) if s["page"] >= pno]
    return later[0] if later else len(segs)


def pdf_sections(doc, segs):
    """[{title, level, start, end, page}] (segment indices, end exclusive) from the bookmarks, else the headings.

    A section ends where the next one of its level or above starts. The last one at its level ends at the first heading
    after its text printed at least as large as its own (a newsletter's back pages are not part of its last article). A bookmark
    with one sub-bookmark on the same page (a column's name, then its article's title) is shown as one entry."""
    toc = [e for e in doc.toc() if e[2] >= 1]
    if toc:
        ents = [{"title": " ".join(t.split()), "level": lv, "start": _find(segs, t, pg - 1), "page": pg}
                for lv, t, pg in toc]
        src = "contents"
    else:
        ents = []
        for i, s in enumerate(segs):
            if s["kind"] == "heading":
                m = re.match(r"\s*(\d+(?:\.\d+)*)\.?\s", s["text"])
                ents.append({"title": s["text"], "level": 1 + (m.group(1).count(".") if m else 0), "start": i,
                             "page": s["page"] + 1})
        src = "headings"
    for k, e in enumerate(ents):
        nxt = next((f["start"] for f in ents[k + 1:] if f["level"] <= e["level"] and f["start"] > e["start"]), None)
        if nxt is None and e["start"] < len(segs):
            size = segs[e["start"]].get("size", 0)
            body = next((j for j in range(e["start"], len(segs)) if segs[j]["kind"] == "p"), len(segs))
            nxt = next((j for j in range(body + 1, len(segs))      # not the article's own titles above its text
                        if segs[j]["kind"] in ("heading", "title") and segs[j].get("size", 0) >= 0.98 * size), None)
        e["end"] = nxt if nxt is not None else len(segs)
    out, k = [], 0
    while k < len(ents):
        e = ents[k]
        kids = [f for f in ents[k + 1:] if f["level"] > e["level"]]
        kids = kids[:next((n for n, f in enumerate(ents[k + 1:]) if f["level"] <= e["level"]), len(kids))]
        if len(kids) == 1 and kids[0]["page"] == e["page"]:
            out.append({**e, "title": f"{kids[0]['title']} · {e['title']}"})
            k += 2
            continue
        out.append(e)
        k += 1
    return [e for e in out if e["end"] > e["start"]], src


def pdf_read(doc):
    """The segments to read and the sections to choose from."""
    segs = pdf_segments(doc, keep_size=True)
    secs, src = pdf_sections(doc, segs)
    for s in segs:
        s.pop("size", None)
    return segs, {"from": src, "list": secs}


# ------------------------------------------------------------------ shortening, a part at a time
def _parts(segments):
    """Index lists of about CHUNK_WORDS body words each, cut before a heading where possible."""
    parts, cur, n = [], [], 0
    for i, s in enumerate(segments):
        if cur and n >= CHUNK_WORDS and s["kind"] in ("heading", "title"):
            parts.append(cur); cur, n = [], 0
        cur.append(i)
        if s["kind"] in ("p", "caption"):
            n += len(s["text"].split())
        if n >= CHUNK_WORDS * 1.6:
            parts.append(cur); cur, n = [], 0
    if cur:
        parts.append(cur)
    return parts


def _run(d, job, segments, percent, method, language=None, to=None):
    try:
        sm = _module(d, "summarize")
        title = next((s["text"] for s in segments if s["kind"] == "title"), "")
        notes, keep, words_in, words_out, names = [], [], 0, 0, []
        parts = _parts(segments)
        for k, idx in enumerate(parts):
            sub = [{"kind": segments[i]["kind"], "text": segments[i]["text"]} for i in idx]
            lift = 0
            if to:   # a translation (2026-11-09): every paragraph of this part, in order, titles translated in place
                try:
                    r = sm.summarize(sub, percent, method, to=to,
                                     on_paragraph=lambda p, k=k: job["paragraphs"].append({"part": k, "text": p}))
                except sm.Refused as e:
                    job["refused"] = str(e)
                    job["paragraphs"] += [{"part": kk, "text": segments[i]["text"], "full": True}
                                          for kk, j in enumerate(parts) if kk >= k for i in j]
                    break
                words_in += r.get("words_in", 0); words_out += r.get("words_out", 0)
                job["done_parts"] = k + 1
                continue
            if title and not any(s["kind"] == "title" for s in sub):
                sub.insert(0, {"kind": "title", "text": title}); lift = 1
            try:
                r = sm.summarize(sub, percent, method, language=language,
                                 on_paragraph=lambda p, k=k: job["paragraphs"].append({"part": k, "text": p}))
            except sm.Refused as e:
                job["refused"] = str(e)
                # the rest is read in full
                keep += [i for j in parts[k:] for i in j]
                job["paragraphs"] += [{"part": kk, "text": segments[i]["text"], "full": True}
                                      for kk, j in enumerate(parts) if kk >= k for i in j
                                      if segments[i]["kind"] != "title"]
                break
            if method == "rewrite" and r.get("paragraphs") and not any(p["part"] == k for p in job["paragraphs"]):
                job["paragraphs"] += [{"part": k, "text": p} for p in r["paragraphs"]]   # a cached part
            words_in += r.get("words_in", 0); words_out += r.get("words_out", 0)
            names += r.get("names_not_in_article") or []
            if r.get("keep") is None and not r.get("paragraphs"):      # already short: all of it
                keep += idx
                if method == "rewrite":
                    job["paragraphs"] += [{"part": k, "text": segments[i]["text"], "full": True} for i in idx
                                          if segments[i]["kind"] in ("p", "caption")]
            elif r.get("keep") is not None:
                keep += [idx[j - lift] for j in r["keep"] if j - lift >= 0]
            job["done_parts"] = k + 1
        job["keep"] = sorted(set(keep))
        job["names"] = sorted(set(names))
        pct = round(100 * words_out / words_in) if words_in else 100
        what = "Key paragraphs" if method == "abridge" else "Rewritten by the local model"
        if to:
            what = f"Translated into {to} by the local model" + ("" if percent >= 100 else f" ({method}, {percent:.0f}%)")
        job["note"] = f"{what}: {words_out} of {words_in} words ({pct}%)" + (f", in {len(parts)} parts" if len(parts) > 1 else "")
        job["state"] = "done"
    except Exception as e:  # noqa: BLE001
        job["state"], job["error"] = "error", f"{type(e).__name__}: {e}"


def start_shorten(d: Path, segments, percent: float, method: str, language: str | None = None, to: str | None = None) -> str:
    jid = f"{time.time_ns():x}"
    _jobs[jid] = {"state": "running", "paragraphs": [], "keep": None, "done_parts": 0,
                  "parts": len(_parts(segments)), "t0": time.time()}
    for k in [k for k, v in _jobs.items() if time.time() - v["t0"] > 3600]:
        _jobs.pop(k, None)
    threading.Thread(target=_run, args=(d, _jobs[jid], segments, percent, method, language, to), daemon=True).start()
    return jid


def job(jid):
    j = _jobs.get(jid)
    return None if j is None else {k: v for k, v in j.items() if k != "t0"} | {"elapsed": round(time.time() - j["t0"], 1)}
