# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Daniel Attinger
"""Voice Review: highlight a PDF or a Markdown file (or pause a video), dictate comments, save them as real PDF
annotations, or as CriticMarkup inside the Markdown (since 2026-10-29).

    python server.py <file.pdf> [--port 8765] [--no-browser]

Opens the PDF in a browser window (an app window of Brave, else Chrome, else Edge). Drag across text to highlight
it, Shift+drag (or drag on a figure) to mark a rectangular region. Double-click a
highlight to dictate. Every change is autosaved to <name>_review.pdf next to the
original, which is never modified. Reopening a *_review.pdf edits it in place.

Speech is transcribed locally with faster-whisper on the CPU; nothing leaves the
machine. Recordings go into a queue on disk and are transcribed one at a time, at
below-normal priority, by a worker that writes the text into the PDF itself. The
reviewer never waits; closing the window does not lose a clip (the server stays up
until the queue is empty), and clips left by a crash or reboot are finished the next
time the app starts. The speech model is loaded only while there is work.
"""
import argparse
import ctypes
import gc
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import uuid
import webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))  # the portable install's embedded Python does not add the script's folder
from safe_mode import LANGUAGES, Polisher, data_dir  # noqa: E402  (no heavy imports: llama.cpp loads on first use)
import md_review  # noqa: E402
import reader  # noqa: E402  (read aloud, 2026-11-08: uses the Article Reader's voice and summarize.py)

# config.json beside the app (older installs, Linux), then the user's own, which wins: since 2026-11-03 the
# app can live in Program Files, where the installer cannot write (Daniel: "a default in Program Files").
CONFIG = {}
for _c in (ROOT / "config.json", data_dir() / "config.json"):
    if _c.exists():
        CONFIG.update(json.loads(_c.read_text(encoding="utf-8")))

# Models live once per computer, outside the install folder, so a reinstall or a second unpacked copy never
# downloads them again (Daniel, 2026-10-21). Older installs kept them beside the app; still honoured.
SHARED_MODELS = data_dir() / "models"
if (SHARED_MODELS / "hub").is_dir():
    os.environ.setdefault("HF_HOME", str(SHARED_MODELS))
elif (ROOT / "models").is_dir():
    os.environ.setdefault("HF_HOME", str(ROOT / "models"))
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")  # Xet stalls mid-download on some connections


def setting(key, default):
    return os.environ.get("PDF_REVIEW_" + key.upper()) or CONFIG.get(key) or default


# The PDF engine (2026-11-18): pdf_free.py (pypdfium2 + pypdf, permissive licences) unless config.json says
# "pdf_engine": "pymupdf" (pdf_mupdf.py, the code used until 2026-11-11b; AGPL, not shipped once PyMuPDF leaves
# the build). Both offer the same functions; nothing else in the app names a PDF library.
if setting("pdf_engine", "free") == "pymupdf":
    try:
        import pdf_mupdf as PDF  # noqa: E402
    except ImportError:
        print("pdf_engine pymupdf asked for, but PyMuPDF is not installed: using the free engine", flush=True)
        import pdf_free as PDF  # noqa: E402
else:
    import pdf_free as PDF  # noqa: E402
from flask import Flask, Response, jsonify, request, send_file, send_from_directory  # noqa: E402
from werkzeug.serving import make_server  # noqa: E402

STATIC = HERE / "static"
# Shown in the window (top bar tooltip, ? and gear panels) and the log, so an old install can be told
# apart at a glance (2026-10-21: a second computer ran the old version without anyone being able to tell).
VERSION = "2026-12-30c"
AUTHOR = setting("author", os.environ.get("USERNAME") or os.environ.get("USER") or "Reviewer")
# large-v3-turbo since 2026-10-21: Daniel dictated in French and distil-large-v3, English only, wrote English.
# Measured that day, same clip, CPU, 4 threads: turbo told the language = distil's speed (8.5 s vs 8.4 s)
# and the same English errors; letting it detect the language doubles the time (16.8 s), so the window
# asks which language he speaks rather than detecting it.
MODEL_NAME = setting("model", "large-v3-turbo")
ENGLISH_ONLY = "distil" in MODEL_NAME or MODEL_NAME.endswith(".en")
CPU_THREADS = int(setting("threads", min(4, max(2, (os.cpu_count() or 4) // 2))))
BEAM = int(setting("beam", 5))
QUEUE = data_dir() / "queue"
# Daniel's choices (2026-10-21), shared by every window: safe mode, keep the recordings, where comments go.
SETTINGS_FILE = QUEUE.parent / "settings.json"
ORIGINALS = QUEUE.parent / "originals"   # private: never beside the PDF, so it cannot travel with it
LANGS = (*LANGUAGES, "auto")  # all 100 of Whisper's languages since 2026-10-27 (was en, fr, de, es, it)
# Safe mode's rules, ticked = enforced (Daniel, 2026-10-22). "own" rows are his to word or remove; the
# first one is an empty free-text line, unticked, and the window's + adds more.
DEFAULT_RULES = [{"text": t, "on": True} for t in
                 ("No profanity", "No racism", "No sexism", "No ageism", "No personal attacks on the author")] + \
                [{"text": "", "on": False, "own": True}]
# Safe mode OFF by default since 2026-10-22 (Daniel: "people will see that transcription is excellent");
# every spoken comment is still checked, and one that may not be courteous is flagged for the reviewer.
DEFAULTS = {"safe": False, "keep": False, "save_to": "copy",
            "lang": "en" if ENGLISH_ONLY else (setting("lang", "") or "en"),
            "initials": "",  # signs every comment (Daniel, 2026-10-22); empty = unsigned, as before
            "note": False,  # the "dictated with Voice Review" note at the end (Daniel, 2026-10-24); off by default
            "mic": "",  # the microphone's name, "" = the browser's choice (2026-10-22: a Linux Firefox took a "Monitor")
            # Highlight, then speak: on by default; off = double-click a highlight to dictate. Kept here, not in the
            # browser, whose memory is per port, so it was on in one window and off in the next (Daniel, 2026-10-28).
            "auto_dictate": True,
            "listen_on_pause": True,  # the video window's equivalent
            # Read aloud (Daniel, 2026-11-08): Emma's speed, the length (100 = word for word) and how it is shortened
            "read_speed": 1.0, "read_len": 100, "read_method": "abridge",
            # the voice: "auto" = by the language of what is read (Emma for English, Odile (ff_heart) for French; 2026-11-08b-e)
            "read_voice": "auto",
            "rules": DEFAULT_RULES}


def load_settings():
    try:
        return {**DEFAULTS, **json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))}
    except (OSError, ValueError):
        return dict(DEFAULTS)


def clean_lang(lang):
    """One language ("fr"), several he speaks routinely ("en,fr,nl", Daniel 2026-10-27), or "auto"."""
    if ENGLISH_ONLY:
        return "en"
    codes = [c for c in dict.fromkeys(str(lang or "").split(",")) if c in LANGS]
    if "auto" in codes:
        return "auto"
    return ",".join(codes[:12]) or "en"


def store_settings(new):
    cur = load_settings()
    cur.update({k: v for k, v in new.items() if k in DEFAULTS})
    cur["save_to"] = "same" if cur["save_to"] == "same" else "copy"
    cur["lang"] = clean_lang(cur["lang"])
    cur["initials"] = "".join(c for c in str(cur.get("initials") or "") if c not in "()\r\n").strip()[:8]
    cur["mic"] = str(cur.get("mic") or "")[:200]
    cur["note"] = bool(cur.get("note"))
    cur["auto_dictate"], cur["listen_on_pause"] = bool(cur["auto_dictate"]), bool(cur["listen_on_pause"])
    try:
        cur["read_speed"] = round(min(2.0, max(0.5, float(cur.get("read_speed") or 1.0))), 2)
        cur["read_len"] = int(min(100, max(5, float(cur.get("read_len") or 100))))
    except (TypeError, ValueError):
        cur["read_speed"], cur["read_len"] = 1.0, 100
    cur["read_method"] = "rewrite" if cur.get("read_method") == "rewrite" else "abridge"
    cur["read_voice"] = cur["read_voice"] if cur.get("read_voice") in reader.VOICES else "auto"
    rules = cur.get("rules") if isinstance(cur.get("rules"), list) else DEFAULT_RULES
    cur["rules"] = [{"text": str(r.get("text", ""))[:200], "on": bool(r.get("on")), **({"own": True} if r.get("own") else {})}
                    for r in rules[:30] if isinstance(r, dict)]
    SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS_FILE.write_text(json.dumps(cur, indent=1), encoding="utf-8")
    return cur


def active_rules(st):
    return [r["text"].strip() for r in st.get("rules", DEFAULT_RULES) if r.get("on") and r.get("text", "").strip()]


def signed(content, who):
    """The comment as written in the file ends with the reviewer's initials, "... (DA)", so they survive a
    copy-paste into a rebuttal; readers also show them as the author (Daniel, 2026-10-22)."""
    tag = f" ({who})"
    return content if not (who and content) or content.endswith(tag) else content + tag


def unsigned(content, who):
    tag = f" ({who})"
    return content[:-len(tag)] if who and content.endswith(tag) else content


# The app window's browser, first found wins (Daniel, 2026-10-19: Brave, then Chrome, then Edge, which
# he is removing). All three are Chromium: same --app window, same full-screen behaviour.
_LOCAL = Path(os.environ.get("LOCALAPPDATA", ""))
EDGES = [Path(r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe"),
         Path(r"C:\Program Files (x86)\BraveSoftware\Brave-Browser\Application\brave.exe"),
         _LOCAL / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe",
         Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
         Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
         _LOCAL / "Google" / "Chrome" / "Application" / "chrome.exe",
         Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
         Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe")]
if sys.platform == "darwin":
    EDGES = [Path(f"/Applications/{a}.app/Contents/MacOS/{a}")
             for a in ("Brave Browser", "Google Chrome", "Chromium", "Microsoft Edge")]
elif sys.platform != "win32":  # Linux: the same Chromium browsers by command name; Firefox is the fallback below
    EDGES = [Path(p) for p in map(shutil.which, ("brave-browser", "brave", "google-chrome", "google-chrome-stable",
                                                 "chromium", "chromium-browser", "microsoft-edge")) if p]
IDLE_EXIT_S = 300    # no heartbeat for this long -> window is gone, exit
MIN_CLIP_BYTES = 1500  # as MIN_BLOB in the windows: shorter is a click with nothing said
BYE_EXIT_S = 10      # window closed -> exit unless it pings again (reload)
HANDOVER_WAIT_S = 150  # a session whose file changed waits this long for its last clips before handing over
WINDOW_WAIT_S = 15   # no page request this long after opening the window -> open an isolated one
UNLOAD_AFTER_S = 120  # free the speech model's memory after this long with nothing queued



def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def lower_priority():
    """Below-normal priority: transcription yields to whatever else the machine is doing."""
    if sys.platform == "win32":
        ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), 0x4000)
    else:
        os.nice(10)


def pid_alive(pid):
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    k = ctypes.windll.kernel32
    h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    code = ctypes.c_ulong()
    k.GetExitCodeProcess(h, ctypes.byref(code))
    k.CloseHandle(h)
    return code.value == 259  # STILL_ACTIVE


# A file sent too early must say so (Daniel, 2026-10-21: "I believe I have all my comments transcribed, I email
# it, and the colleague only receives some of the comments. That would be a failure."). While a clip waits, its
# note in the PDF carries PENDING_NOTE; the transcription replaces it. A clip that finally fails leaves
# FAILED_NOTE, so a comment is never silently empty.
PENDING_NOTE = ("\u23f3 [This spoken comment is still being transcribed. If you received this file, it is not "
                "final yet: ask the sender for the finished version.]")
FAILED_NOTE = "\u26a0 [A spoken comment here could not be transcribed. The sender still has the recording.]"


class SaveError(RuntimeError):
    """The review file could not be written (held by Acrobat, Zotero, Dropbox...). Never a transcription error."""


def replace_retry(tmp: Path, out: Path, seconds=8.0):
    """os.replace, retried: Zotero and Dropbox read a PDF for a moment each time it changes (2026-10-22: a
    PDF in a Dropbox folder with "save into the PDF itself" was locked on and off for 20 minutes)."""
    t0 = time.time()
    while True:
        try:
            os.replace(tmp, out)
            return
        except PermissionError:
            if time.time() - t0 > seconds:
                tmp.unlink(missing_ok=True)
                raise SaveError(f"{out.name} is open in another program (Acrobat, Zotero, Dropbox?). "
                                "Nothing is lost: it is saved as soon as the file is free.") from None
            time.sleep(0.4)


def strip_pending(comment):
    return (comment or "").replace(PENDING_NOTE, "").strip()


def append(comment, text):
    # a clip transcribed after all, once put back in the queue (Install.bat does it), replaces its warning
    comment = strip_pending(comment).replace(FAILED_NOTE, "").strip()
    return (comment.rstrip() + " " + text).strip() if comment else text


# Safe mode's rewrites wait for the reviewer's approval (Daniel, 2026-10-29: "what the fuck are you writing here?"
# came back as "Could you please move forward with this revision?": "this is changing my mind"). What he said is
# kept here, privately, next to the rewrite, until he approves it, takes his own words back or edits it; never in
# the reviewed file, which travels. One file per reviewed file; deleted when nothing waits.
APPROVALS = QUEUE.parent / "approvals"
_approvals_lock = threading.Lock()


def _approvals_file(out):
    return APPROVALS / (hashlib.sha1(str(Path(out).resolve()).lower().encode("utf-8")).hexdigest()[:16] + ".json")


def approvals(out):
    """{comment id: {"said": what was spoken, "rewrite": what safe mode wrote}} for one reviewed file."""
    try:
        return json.loads(_approvals_file(out).read_text(encoding="utf-8")).get("items", {})
    except (OSError, ValueError):
        return {}


def _approvals_write(out, items):
    f = _approvals_file(out)
    if not items:
        f.unlink(missing_ok=True)
        return
    APPROVALS.mkdir(parents=True, exist_ok=True)
    tmp = f.with_name(f.name + ".tmp")
    tmp.write_text(json.dumps({"file": str(out), "items": items}, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, f)


def approval_add(out, aid, said, rewrite, replace=False):
    """A second dictation into the same comment before approval: both parts wait, in order.
    `replace`: the whole comment was rewritten at once (Rewrite politely)."""
    with _approvals_lock:
        items = approvals(out)
        old = None if replace else items.get(aid)
        items[aid] = ({"said": append(old["said"], said), "rewrite": append(old["rewrite"], rewrite)} if old
                      else {"said": said, "rewrite": rewrite})
        _approvals_write(out, items)


def approvals_keep(out, waiting):
    """Forget every approval the window no longer shows as waiting (approved, own words taken back, deleted)."""
    with _approvals_lock:
        items = approvals(out)
        kept = {k: v for k, v in items.items() if k in waiting}
        if kept != items:
            _approvals_write(out, kept)


# Every comment's Subject names the app and its maker (Daniel, 2026-10-24); most readers never show it.
# read_annots looks for "check" in it, so the name must not contain that word.
SUBJECT = "Voice Review, Attinger Consulting"  # nor the word "done", for the same reason
NOTE_ID = "voice-review-note"
# A comment ticked Done (Daniel, 2026-10-28) also gets a hidden "Review state" reply, which Acrobat and Foxit
# show as "Completed"; these replies carry an NM starting with this, so each save replaces ours.
DONE_ID = "voice-review-done-"
DONE_STATES = ("Completed", "Accepted")  # also when the reviewer ticked it in Acrobat or Foxit
# Daniel, 2026-10-27: say plainly that the transcription is not always perfect, so a misheard word is blamed on
# the machine, not on the reviewer or the author.
# First, not last (Daniel, 2026-10-27: "people may get angry if it's poorly transcribed"), with the website.
NOTE_TEXT = ("These comments were dictated with Voice Review, a productivity app by attinger-consulting.com, "
             "and transcribed automatically by speech recognition, which is not always perfect: an odd word is "
             "more likely the machine's mistake than the reviewer's. If a comment seems odd, please ask the reviewer.")


def prepare(annots, pending=()):
    """The window's comments as the engine writes them: signed with the initials, PENDING_NOTE on a comment whose
    clip is still queued, our marks in the Subject."""
    sig = load_settings()["initials"]
    out = []
    for a in annots:
        # Comments read from the file keep their author; new ones are signed with the initials in Settings.
        who = a.get("author") or sig
        content = strip_pending(a.get("comment", ""))
        if a.get("signed") or (who and who == sig):
            content = signed(content, who)
        if a["id"] in pending:
            content = (content + "\n" + PENDING_NOTE).strip()
        # someone else's comment keeps its own subject: it was not made with Voice Review
        subject = "; ".join(s for s in (a.get("subject", SUBJECT), "check" if a.get("flag") else "",
                                        "done" if a.get("done") else "") if s)
        out.append({"id": a["id"], "page": a["page"], "kind": a["kind"], "rects": a["rects"], "content": content,
                    "title": who or AUTHOR, "subject": subject, "color": a.get("color"), "done": bool(a.get("done"))})
    return out


def _same_text(a, b):
    return " ".join((a or "").split()) == " ".join((b or "").split())


def written_differences(data, prepared, engine=None):
    """What a written file says differently from what was meant to be written ([] = nothing). Read back by the
    engine that wrote it, or by `engine` (the cross-check)."""
    engine = engine or PDF
    with engine.Doc(data) as d:
        got = {r["id"]: r for r in d.annots_raw()}
    want = {a["id"]: a for a in prepared}
    diffs = [f"missing {i}" for i in want if i not in got] + [f"unexpected {i}" for i in got if i not in want]
    for i, a in want.items():
        r = got.get(i)
        if r is None:
            continue
        for k in ("page", "kind", "title", "subject"):
            if (r[k] or "") != (a[k] or ""):
                diffs.append(f"{i}: {k}")
        if bool(r["done"]) != bool(a["done"]):
            diffs.append(f"{i}: done")
        if not _same_text(r["content"], a["content"]):
            diffs.append(f"{i}: content")
        if engine is not PDF and r.get("rot"):
            continue  # PyMuPDF places comments on turned pages its own way (see pdf_free._legacy)
        if len(r["rects"]) != len(a["rects"]) or any(abs(x - y) > 0.5 for p, q in zip(r["rects"], a["rects"])
                                                     for x, y in zip(p, q)):
            diffs.append(f"{i}: rects")
    return diffs


# Each review file as it was before this session's first save, privately in the data folder (2026-11-18: the
# first weeks of the new PDF engine; a save that damaged a review is the one risk that costs work). The newest 40.
BACKUPS = QUEUE.parent / "backups"
_backed_up = set()


def backup_once(out: Path):
    if out in _backed_up or not out.exists():
        return
    _backed_up.add(out)
    try:
        BACKUPS.mkdir(parents=True, exist_ok=True)
        shutil.copy2(out, BACKUPS / f"{out.stem}-{time.strftime('%Y%m%d-%H%M%S')}{out.suffix}")
        for old in sorted(BACKUPS.glob("*.pdf"), key=lambda f: f.stat().st_mtime)[:-40]:
            old.unlink(missing_ok=True)
    except OSError as e:
        log("backup of", out.name, "failed:", e)


ENGINE_LOG = QUEUE.parent / "engine-check.log"


def engine_check(what, name, fn):
    """While PyMuPDF is still installed on this computer, the old engine reads what the new one read or wrote, in
    the background, and any disagreement goes to ENGINE_LOG (comment ids and field names only, never the text).
    This is the test on real files the proof of concept lacked. Off with config "engine_check": false."""
    if PDF.NAME != "free" or CONFIG.get("engine_check") is False:
        return

    def run():
        try:
            import pdf_mupdf
        except ImportError:
            return
        try:
            diffs = fn(pdf_mupdf)
        except Exception as e:  # noqa: BLE001
            diffs = [f"check failed: {type(e).__name__}: {e}"]
        verdict = "same" if not diffs else f"{len(diffs)} differences: {'; '.join(diffs[:20])}"
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {what} {name}: {verdict}"
        if diffs:
            log("engine check:", line)
        try:
            with open(ENGINE_LOG, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass
    threading.Thread(target=run, daemon=True).start()


def compare_reads(mine, theirs):
    """Differences between two engines' readings of the same file, by comment id and field."""
    a, b = {x["id"]: x for x in mine}, {x["id"]: x for x in theirs}
    diffs = [f"only new {i}" for i in a if i not in b] + [f"only old {i}" for i in b if i not in a]
    for i in a:
        if i not in b:
            continue
        for k in ("page", "kind", "comment", "author", "signed", "flag", "done", "subject", "color"):
            x, y = a[i].get(k), b[i].get(k)
            if k == "color" and x and y:
                if len(x) != len(y) or any(abs(p - q) > 0.01 for p, q in zip(x, y)):
                    diffs.append(f"{i}: color")
            elif (x or None) != (y or None) and not (k == "comment" and _same_text(x, y)):
                diffs.append(f"{i}: {k}")
        if a[i].get("rot") or b[i].get("rot"):
            continue  # turned page: PyMuPDF's positions there are its own (see pdf_free._legacy)
        ra, rb = a[i]["rects"], b[i]["rects"]
        if len(ra) != len(rb) or any(abs(p - q) > 1.0 for r, s in zip(ra, rb) for p, q in zip(r, s)):
            diffs.append(f"{i}: rects")
        if not _same_text(a[i].get("text"), b[i].get("text")):
            diffs.append(f"{i}: words under it")
    return diffs


def write_annots(src_bytes, annots, out: Path, pending=(), source=None):
    """Write annots onto a fresh copy of the source and atomically replace `out`. Comments whose clip is
    still queued (`pending`) carry PENDING_NOTE in the file. `source`: the original's fingerprint, kept in the
    copy so that a rebuilt original is recognised when it is opened again (see new_version).
    The written file is read back before it replaces `out`; if it does not say what was meant, `out` is left
    as it was and the save fails (the window keeps the comments and saves again)."""
    prepared = prepare(annots, pending)
    data = PDF.write(src_bytes, prepared, NOTE_TEXT if load_settings()["note"] else None, source)
    diffs = written_differences(data, prepared)
    if diffs:
        log("save refused, the written file read back differently:", "; ".join(diffs[:20]))
        raise SaveError(f"{out.name} was not saved: the check after writing found a difference. "
                        "Nothing is lost; the previous file is kept.")
    backup_once(out)
    tmp = out.with_name(out.name + ".tmp")
    tmp.write_bytes(data)
    replace_retry(tmp, out)
    engine_check("save", out.name, lambda old: written_differences(data, prepared, old))


def read_annots(doc):
    """The window's comments from a PDF.Doc."""
    out = []
    for r in doc.annots_raw():
        title, content = r["title"], strip_pending(r["content"])
        sgn = bool(title) and content.endswith(f" ({title})")
        item = {"id": r["id"], "page": r["page"], "kind": r["kind"], "rects": r["rects"], "text": r["text"],
                "comment": unsigned(content, title)}
        if r.get("rot"):
            item["rot"] = r["rot"]
        if sgn or (title and title != AUTHOR):  # someone's signed or named comment keeps its author
            item.update(author=title, signed=sgn)
        # our marks are whole parts of the Subject: "...; check" (flagged "may not be courteous", not yet
        # decided) and "...; done" (ticked Done), so a subject such as "Abandoned" is not read as done
        parts = (r["subject"] or "").split("; ")
        if "check" in parts:
            item["flag"] = True
        if "done" in parts or r["done"]:
            item["done"] = True
        if not parts[0].startswith(SUBJECT):  # not made with Voice Review: keep its subject and colour
            item["subject"] = "; ".join(p for p in parts if p not in ("check", "done"))
            if r["color"]:
                item["color"] = r["color"]
        out.append(item)
    return out


class Comments:
    """Comment list + transcription results, shared by the PDF and the video review.

    The window's list is authoritative, except for transcriptions it has not seen yet
    (seq > ack), which are merged into whatever it sends. Subclasses implement _write().
    """

    def __init__(self):
        self.lock = threading.Lock()      # guards annots/results (and MuPDF, which is not thread-safe)
        self.results = []                 # [{seq, id, text}] transcriptions, in arrival order
        self.pending_ids = lambda: ()     # set by the Worker: ids whose clip is still queued
        self.unsaved = False              # a write failed: the worker retries until it goes through
        self.notice = ""                  # said once when the window opens (a new version: earlier review set aside)

    @property
    def shown(self):  # the file the reviewer sends: the PDF's out; a video's .md (VideoReview sets it)
        return self.__dict__.get("_shown", self.out)

    @shown.setter
    def shown(self, v):
        self._shown = v

    def _try_write(self):
        try:
            self._write()
            if self.unsaved:
                log("saved again after the file was busy")
            self.unsaved = False
        except Exception as e:  # noqa: BLE001  (file busy: kept in memory, retried by the worker)
            self.unsaved = True
            log("save failed, will retry:", e)

    def rewrite(self):
        """Write the file again, e.g. so a newly queued comment shows PENDING_NOTE at once."""
        with self.lock:
            self._try_write()

    def seq(self):
        return self.results[-1]["seq"] if self.results else 0

    def save(self, annots, ack):
        with self.lock:
            byid = {a["id"]: a for a in annots}
            for r in self.results:
                if r["seq"] > ack and r["id"] in byid:
                    byid[r["id"]]["comment"] = append(byid[r["id"]].get("comment", ""), r["text"])
                    if r.get("flag"):  # the window has not seen the flag yet either
                        byid[r["id"]]["flag"] = True
                    if r.get("approve"):  # ... nor that this text waits for approval
                        byid[r["id"]]["approve"] = True
            self.annots = annots
            self._write()
            approvals_keep(self.out, {a["id"] for a in annots if a.get("approve")})
        return str(self.shown)

    def mark_approvals(self):
        """The rewrites still waiting for approval, with what was said, for the window that opens."""
        with self.lock:
            items = approvals(self.out)
            for a in self.annots:
                if a["id"] in items:
                    a.update(approve=True, **items[a["id"]])

    def add_result(self, aid, text, flag=False, said=None):
        """Empty text is recorded too: it tells the video window to drop a comment nobody spoke into.
        `flag`: the check found it may not be courteous; the window warns and the reviewer decides.
        `said`: safe mode rewrote it; the window shows what was said and waits for the reviewer's approval."""
        with self.lock:
            r = {"seq": self.seq() + 1, "id": aid, "text": text, "flag": bool(flag)}
            if said is not None:
                r.update(approve=True, said=said)
            self.results.append(r)
            for a in self.annots:
                if a["id"] == aid and text:
                    a["comment"] = append(a.get("comment", ""), text)
                    if flag:
                        a["flag"] = True
                    if said is not None:
                        a.update(approve=True, said=append(a.get("said", "") if a.get("approve") else "", said),
                                 rewrite=append(a.get("rewrite", "") if a.get("approve") else "", text))
                    self._try_write()  # a busy file never loses the text: it is in memory and retried

    def add_flag(self, aid):
        """An earlier comment that may not be courteous: flagged, text unchanged (no text in the result)."""
        with self.lock:
            self.results.append({"seq": self.seq() + 1, "id": aid, "text": "", "flag": True, "recheck": True})
            for a in self.annots:
                if a["id"] == aid:
                    a["flag"] = True
                    self._try_write()

    def results_since(self, seq):
        with self.lock:
            return [r for r in self.results if r["seq"] > seq]


# A review copy whose original has changed since (Daniel, 2026-10-30: he reviewed a slide deck, it was rebuilt
# with his changes, and opening it again showed "the earlier presentation", because the app carried on in the old
# _review.pdf, pages and all). The review copy carries the original's fingerprint; when it no longer matches,
# the old copy is set aside under a dated name, never overwritten, and the new version opens without comments.
SOURCE_KEY = "VoiceReviewSource"


def fingerprint(path: Path, data: bytes = None):
    """sha256 of a document; of a video, its size and the sha256 of its first and last 4 MB (cheap, and a
    re-rendered video differs in both)."""
    if data is not None:
        return hashlib.sha256(data).hexdigest()
    size = path.stat().st_size
    h = hashlib.sha256(str(size).encode())
    with open(path, "rb") as f:
        h.update(f.read(4 << 20))
        if size > 8 << 20:
            f.seek(-(4 << 20), os.SEEK_END)
            h.update(f.read())
    return h.hexdigest()


def set_aside(old: Path, also=()):
    """Rename a review file of an earlier version to <stem>-<its last save, YYYY-MM-DD-HHMM><suffix>, never
    overwriting anything; `also`: files that go with it (a video's .md), renamed with the same stamp. Clips of a
    dead session still queued for it, and its rewrites waiting for approval, follow it. Returns the new paths,
    `old`'s first."""
    stamp = time.strftime("%Y-%m-%d-%H%M", time.localtime(old.stat().st_mtime))
    files = [old] + [f for f in also if f.exists()]
    n = 1
    while True:
        tag = stamp if n == 1 else f"{stamp}-{n}"
        new = [f.with_name(f"{f.stem}-{tag}{f.suffix}") for f in files]
        if not any(f.exists() for f in new):
            break
        n += 1
    for f, g in zip(files, new):
        try:
            f.rename(g)
        except OSError:  # held open (Acrobat, Dropbox): keep a copy; the new review replaces the file at its first save
            shutil.copy2(f, g)
    for j in QUEUE.glob("*.json"):
        try:
            job = json.loads(j.read_text(encoding="utf-8"))
            if job.get("out") == str(old):
                job["out"] = str(new[0])
                j.write_text(json.dumps(job), encoding="utf-8")
        except (OSError, ValueError):
            pass
    with _approvals_lock:
        a = _approvals_file(old)
        if a.exists():
            try:
                a.replace(_approvals_file(new[0]))
            except OSError:
                pass
    log(f"{old.name} is of an earlier version: kept as {', '.join(g.name for g in new)}")
    return new


def new_version_notice(kind, kept):
    return (f"This {kind} has changed since your last review, so it opens without comments. "
            f"Your earlier comments are kept in {kept.name}.")


class Review(Comments):
    kind = "pdf"

    def __init__(self, src: Path):
        super().__init__()
        self.src = src
        self.set_target(load_settings()["save_to"])
        # Read into memory so the file on disk is never held open (Windows can't replace open files).
        # The PDF opened again after a review (2026-10-28): carry on in its _review.pdf, with the comments and
        # whatever someone added there in Acrobat, instead of starting empty and overwriting it. But only if the
        # PDF is the one that was reviewed (2026-10-30); a rebuilt one opens fresh, see set_aside.
        original = src.read_bytes()
        self.source = fingerprint(src, original)
        base = src
        if self.out != src and self.out.exists():
            with PDF.Doc(self.out.read_bytes()) as old:
                mark = old.source_mark()
                if mark is not None:
                    same = mark == self.source
                else:
                    with PDF.Doc(original) as now:
                        same = now.same_pages(old)
            if same:
                base = self.out
                log(f"continuing the review already in {base.name}")
            else:
                self.notice = new_version_notice("PDF", set_aside(self.out)[0])
        self.src_bytes = original if base == src else base.read_bytes()
        self.doc = PDF.Doc(self.src_bytes)
        self.words_cache = {}
        self.annots = read_annots(self.doc)
        data, mine = self.src_bytes, json.loads(json.dumps(self.annots))

        def both(old):
            with old.Doc(data) as d:
                return compare_reads(mine, read_annots(d))
        engine_check("open", base.name, both)

    def set_target(self, save_to):
        """"same" (Daniel, 2026-10-21, for Zotero): comments go into the PDF itself, else into a copy.
        Changing it in an open window applies at once: the next save writes every comment to the new file."""
        src = self.src
        self.out = src if save_to == "same" or src.stem.endswith("_review") else src.with_name(src.stem + "_review.pdf")

    def info(self):
        with self.lock:
            pages = self.doc.pages_info()
            return {"type": "pdf", "name": self.src.name, "src": str(self.src), "out": str(self.out),
                    "pages": pages, "annots": self.annots, "seq": self.seq(), "notice": self.notice}

    def render(self, n, zoom):
        with self.lock:
            return self.doc.render_png(n, zoom)  # capped at ~48 Mpx so a poster-size page can't exhaust memory

    def words(self, n):
        with self.lock:
            if n not in self.words_cache:
                self.words_cache[n] = self.doc.words(n)
            return self.words_cache[n]

    def _write(self):
        write_annots(self.src_bytes, self.annots, self.out, set(self.pending_ids()),
                     source=self.source if self.out != self.src else None)


VIDEO_EXTS = {".mp4", ".m4v", ".mov", ".webm", ".mkv"}


def clock_str(t):
    t = int(round(t))
    return f"{t // 3600}:{t // 60 % 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60}:{t % 60:02d}"


def video_md(video: Path):
    return video.with_name(video.stem + "_review.md")


def video_state(video: Path):
    """Where a video review's comments are kept for the app to reopen. Beside the video, as <name>_review.json,
    only where config.json says "video_json": true (Daniel's own computers, 2026-10-27: "I want on my computers
    to have the JSON, and the customers to only have the MD"); elsewhere privately, in the data folder."""
    if setting("video_json", False):
        return video.with_name(video.stem + "_review.json")
    d = QUEUE.parent / "videos"
    d.mkdir(parents=True, exist_ok=True)
    return d / (hashlib.sha1(str(video).lower().encode("utf-8")).hexdigest()[:16] + ".json")


def write_video_review(video: Path, annots, out: Path, source=None):
    """`out`, the comments as JSON (for the app, and for Claude on Daniel's computers), and <name>_review.md
    beside the video (for reading and sending). `source`: the video's fingerprint (see new_version)."""
    annots = sorted(annots, key=lambda a: a["t"])
    st = load_settings()
    who = st["initials"]
    data = {"video": str(video), **({"source": source} if source else {}), "author": who or AUTHOR, "comments": [
        {"id": a["id"], "t": round(a["t"], 2), "at": clock_str(a["t"]), "comment": a.get("comment", ""),
         **({"done": True} if a.get("done") else {})}
        for a in annots]}
    done = sum(1 for a in annots if a.get("done"))
    if st["note"] and annots:
        data["note"] = NOTE_TEXT
    tmp = out.with_name(out.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    replace_retry(tmp, out)  # Dropbox locks the file now and then (Daniel's promo review, 2026-10-22: red NOT SAVED)
    md = [f"# Review comments: {video.name}", ""]
    if st["note"] and annots:  # first, as in the PDF
        md += [f"*{NOTE_TEXT}*", ""]
    # the file name only: this file is sent to other people, and a full path shows the reviewer's folders (Daniel, 2026-10-29)
    md += [f"Video: `{video.name}`, {len(annots)} comments by {who or AUTHOR}" + (f", {done} of them done." if done else "."),
           "Times are where the video was paused; the comment itself may point earlier (\"10 seconds ago\").", ""]
    for n, a in enumerate(annots, 1):
        md += [f"## {n}. at {clock_str(a['t'])}" + (" (done)" if a.get("done") else ""), "", signed(a.get("comment") or "", who) or "(no comment)", ""]
    tmp = video_md(video).with_name(video_md(video).name + ".tmp")
    tmp.write_text("\n".join(md), encoding="utf-8")
    replace_retry(tmp, video_md(video))


class VideoReview(Comments):
    """Comments anchored to the moment the video was paused."""
    kind = "video"

    def __init__(self, src: Path):
        super().__init__()
        self.src = src
        self.out = video_state(src)
        self.shown = video_md(src)  # what the reviewer sees and sends
        self.annots = []
        self.source = fingerprint(src)
        beside = src.with_name(src.stem + "_review.json")  # also a review made before 2026-10-27c
        for f in (self.out, beside):
            if f.exists():
                data = json.loads(f.read_text(encoding="utf-8"))
                if data.get("source", self.source) != self.source:  # a re-rendered video (2026-10-30); a review
                    # made before then has no fingerprint and carries on as before
                    kept = set_aside(f, also=[self.shown])
                    self.notice = new_version_notice("video", kept[-1])  # the .md, the file he reads and sends
                    break
                self.annots = [{"id": c["id"], "t": c["t"], "comment": c.get("comment", ""), "done": bool(c.get("done"))}
                               for c in data["comments"]]
                break

    def info(self):
        with self.lock:
            return {"type": "video", "name": self.src.name, "src": str(self.src), "out": str(self.shown),
                    "annots": self.annots, "seq": self.seq(), "notice": self.notice}

    def _write(self):
        write_video_review(self.src, self.annots, self.out, self.source)


MD_EXTS = {".md", ".markdown"}
# Pictures a Markdown file shows, served from its folder (and below or beside it); nothing else is served.
MD_MEDIA = {".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".bmp", ".ico", ".avif"}


def md_out(src: Path, save_to):
    return src if save_to == "same" or src.stem.endswith("_review") else src.with_name(src.stem + "_review.md")


def write_md_review(clean, annots, out: Path, pending=()):
    st = load_settings()
    text = md_review.write(clean, annots, st["initials"], pending, PENDING_NOTE, NOTE_TEXT if st["note"] else "")
    tmp = out.with_name(out.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    replace_retry(tmp, out)


class MdReview(Comments):
    """A Markdown file (Daniel, 2026-10-29: "accept markdown files as inputs and outputs"). The window shows it
    rendered, with its pictures; comments go into the Markdown as CriticMarkup ({==words==}{>>comment<<}), so
    anyone can read them in any editor, answer them and update the file. See md_review.py."""
    kind = "md"

    def __init__(self, src: Path):
        super().__init__()
        self.src = src
        self.set_target(load_settings()["save_to"])
        self.clean, self.annots = md_review.parse(src.read_text(encoding="utf-8-sig"), PENDING_NOTE)
        if self.out != src and self.out.exists():  # carry on in an earlier _review.md, if it is of this same text
            clean, annots = md_review.parse(self.out.read_text(encoding="utf-8-sig"), PENDING_NOTE)
            if clean == self.clean:  # comments stripped, the texts are equal: same version (2026-10-30)
                self.annots = annots
                log(f"continuing the review already in {self.out.name}")
            else:
                self.notice = new_version_notice("file", set_aside(self.out)[0])

    def set_target(self, save_to):
        self.out = md_out(self.src, save_to)

    def info(self):
        with self.lock:
            return {"type": "md", "name": self.src.name, "src": str(self.src), "out": str(self.out),
                    "md": self.clean, "html": md_review.render(self.clean), "pages": [],
                    "annots": self.annots, "seq": self.seq(), "notice": self.notice}

    def media(self, rel):
        f = (self.src.parent / rel).resolve()
        return f if f.suffix.lower() in MD_MEDIA and f.is_file() else None

    def _write(self):
        write_md_review(self.clean, self.annots, self.out, set(self.pending_ids()))


# Only the comments, as a separate file (Daniel, 2026-12-30: "a file with just the comments (rather than the comments
# in the pdf)"). Written when he clicks "Save as .md" at the top of the comment list, for a PDF or a Markdown file; a
# video already has its <name>_review.md. The last line is hidden in Markdown viewers and carries a fingerprint of the
# text above it: a file of this name that the app did not write, or that was edited since, is never overwritten.
EXPORT_MARK = re.compile(r"<!--voice-review-comments ([0-9a-f]{16})-->\s*\Z")


def comments_file_text(review, annots):
    """`annots` in the order of the window's list, so that the numbers are the same."""
    st = load_settings()
    sig, pending = st["initials"], set(review.pending_ids())
    done = sum(1 for a in annots if a.get("done"))
    # the file name only, as in a video's .md: this file is sent to other people
    out = [f"# Comments on {review.src.name}", ""]
    if st["note"] and annots:
        out += [f"*{NOTE_TEXT}*", ""]
    out += [f"{len(annots)} comment{'' if len(annots) == 1 else 's'}" + (f", {done} of them done." if done else "."), ""]
    pages = review.doc.pages_info() if review.kind == "pdf" else []
    for n, a in enumerate(annots, 1):
        if review.kind == "md":
            before = review.clean[:a["start"]]
            heads = re.findall(r"^#{1,6}[ \t]+(.+)$", before, re.M)
            where = f"line {before.count(chr(10)) + 1}" + (f", {heads[-1].strip()}" if heads else "")
        else:
            label = pages[a["page"]]["label"]
            where = f"page {a['page'] + 1}" + (f" (printed page {label})" if label and label != str(a["page"] + 1) else "")
        quote = " ".join((a.get("text") or "").split()) or ("[figure / region]" if a["kind"] == "area" else "")
        body = strip_pending(a.get("comment", ""))
        # The reviewer's own initials stay out: a journal review is anonymous, and this is the file for it (a tester,
        # 2026-12-30: "a list of my comments but not the pdf since I can't send that to a journal").
        if body and a.get("author") and a["author"] != sig:
            body = signed(body, a["author"])
        if a["id"] in pending:
            body = (body + "\n" + PENDING_NOTE).strip()
        out += [f"## {n}. {where}" + (" (done)" if a.get("done") else ""), ""]
        out += [f"> {quote}", ""] if quote else []
        out += [body or "(no comment)", ""]
    return "\n".join(out)


def write_comments_file(review, annots):
    """Writes <name>_comments.md beside the document (or -2, -3... see EXPORT_MARK) and returns its path."""
    text = comments_file_text(review, annots)

    def digest(s):
        return hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]

    def ours(f):
        try:
            old = f.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            return False
        m = EXPORT_MARK.search(old)
        return bool(m) and digest(old[:m.start()]) == m.group(1)

    stem, k = re.sub(r"_review$", "", review.src.stem) + "_comments", 1
    out = review.src.with_name(stem + ".md")
    while out.exists() and not ours(out):
        k += 1
        out = review.src.with_name(f"{stem}-{k}.md")
    tmp = out.with_name(out.name + ".tmp")
    tmp.write_text(text + f"<!--voice-review-comments {digest(text)}-->\n", encoding="utf-8", newline="\n")
    try:
        replace_retry(tmp, out)
    except SaveError:
        raise SaveError(f"{out.name} is open in another program. Close it there, then click again.") from None
    return out


def apply_to_file(out: Path, aid, text):
    """For a clip whose window is long gone (crash, reboot): edit that review file directly."""
    if out.suffix == ".json":
        data = json.loads(out.read_text(encoding="utf-8"))
        for c in data["comments"]:
            if c["id"] == aid:
                c["comment"] = append(c.get("comment", ""), text)
                write_video_review(Path(data["video"]), data["comments"], out, data.get("source"))
                return True
        return False
    if out.suffix.lower() in MD_EXTS:
        clean, annots = md_review.parse(out.read_text(encoding="utf-8-sig"), PENDING_NOTE)
        for a in annots:
            if a["id"] == aid:
                a["comment"] = append(a.get("comment", ""), text)
                a.pop("waiting", None)
                write_md_review(clean, annots, out)
                return True
        return False
    def late(who, content):
        said = strip_pending(content)
        sgn = bool(who) and said.endswith(f" ({who})")
        new = append(unsigned(said, who), text)  # append() drops PENDING_NOTE
        return signed(new, who) if sgn else new

    data = PDF.update_comment(out.read_bytes(), aid, late)
    if data is None:
        return False
    with PDF.Doc(data) as d:  # read back before it replaces the file, as every save
        if not any(r["id"] == aid and " ".join(text.split()) in " ".join(r["content"].split()) for r in d.annots_raw()):
            raise SaveError(f"{out.name} was not updated: the check after writing found a difference. "
                            "Nothing is lost; the text stays with its recording.")
    backup_once(out)
    tmp = out.with_name(out.name + ".tmp")
    tmp.write_bytes(data)
    replace_retry(tmp, out)
    return True


class Transcriber:
    """faster-whisper on the CPU, loaded on demand and unloaded when idle. Never touches the GPU."""

    def __init__(self):
        self.model, self.error, self.busy = None, None, False
        self.state, self.spoken = "idle", None

    def _ensure(self):
        if self.model:
            return
        self.state = "loading"
        from faster_whisper import WhisperModel
        kw = dict(device="cpu", compute_type="int8", cpu_threads=CPU_THREADS)
        t0 = time.time()
        try:
            self.model = WhisperModel(MODEL_NAME, local_files_only=True, **kw)
        except Exception:
            log(f"model {MODEL_NAME} not cached, downloading…")
            try:
                self.model = WhisperModel(MODEL_NAME, **kw)
            except Exception as e:
                raise RuntimeError(f"speech model {MODEL_NAME} is not installed and could not be downloaded "
                                   f"(no internet?). Run Install.bat once while online. ({e})") from e
        log(f"speech model loaded in {time.time() - t0:.0f}s: {MODEL_NAME} (cpu, {CPU_THREADS} threads)")

    def transcribe(self, path, lang="en"):
        try:
            self._ensure()
            self.error = None
        except Exception as e:  # noqa: BLE001
            self.error, self.state = f"speech model failed to load: {e}", "error"
            raise
        self.state = "working"
        lang = clean_lang(lang)
        audio, language = str(path), None if lang == "auto" else lang
        if "," in lang:  # several languages ticked: find which of them was spoken, then transcribe in it
            from faster_whisper import decode_audio
            audio = decode_audio(audio)
            _, _, probs = self.model.detect_language(audio=audio, vad_filter=True)
            p = dict(probs)
            language = max(lang.split(","), key=lambda c: p.get(c, 0.0))
        segs, info = self.model.transcribe(audio, language=language, beam_size=BEAM, vad_filter=True)
        self.spoken = info.language  # safe mode answers in that language
        return " ".join(s.text.strip() for s in segs).strip()

    def unload(self):
        if self.model:
            self.model = None
            gc.collect()
            log("speech model unloaded (queue empty)")
        self.state = "idle"


class Worker:
    """One clip at a time from the on-disk queue: ours first, then orphans of dead sessions."""

    def __init__(self, review: Comments, stt: Transcriber):
        self.review, self.stt = review, stt
        self.polisher = Polisher(threads=CPU_THREADS, log=log)
        self.finishing = None  # id whose text is being written right now: no longer "pending"
        review.pending_ids = lambda: [i for i in self.pending() if i != self.finishing]
        self.wake = threading.Event()
        self.failed = []  # [{id, error}] clips of this PDF given up after 3 tries
        # Safe mode switched on in an open PDF (Daniel, 2026-10-28): his earlier comments are checked too,
        # one at a time after any new clip, and the doubtful ones flagged, never rewritten.
        self.recheck, self.rechecked = [], {"run": 0, "checked": 0, "flagged": 0}
        self.was_safe = self.safe_now()
        QUEUE.mkdir(parents=True, exist_ok=True)
        threading.Thread(target=self._run, daemon=True).start()

    def enqueue(self, audio: bytes, aid):
        jid = f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        (QUEUE / f"{jid}.webm").write_bytes(audio)
        st = load_settings()  # the settings when he spoke, not when the clip's turn comes
        job = {"out": str(self.review.out), "id": aid, "pid": os.getpid(), "created": time.time(), "tries": 0,
               "safe": bool(st["safe"]) and self.polisher.available(), "keep": bool(st["keep"]), "lang": st["lang"], "name": self.review.src.stem,
               "rules": active_rules(st), "check": self.polisher.available()}
        (QUEUE / f"{jid}.json").write_text(json.dumps(job), encoding="utf-8")
        self.review.rewrite()  # the PDF now says this comment is still being transcribed
        self.wake.set()

    def _jobs(self):
        jobs = []
        for f in sorted(QUEUE.glob("*.json")):
            try:
                j = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            j["file"] = f
            if j["pid"] == os.getpid() or (j["out"] == str(self.review.out) and not pid_alive(j["pid"])):
                j["mine"] = True  # ours, or left by a dead session of this same document
            elif pid_alive(j["pid"]):
                continue  # another running session owns it, even for this same document: never take its clips
            else:
                j["mine"] = False
            jobs.append(j)
        return sorted(jobs, key=lambda j: (not j["mine"], j["created"]))

    def pending(self):
        return [j["id"] for j in self._jobs() if j["mine"]]

    def has_work(self):
        return bool(self._jobs()) or self.stt.busy or self.review.unsaved

    def safe_now(self):
        return bool(load_settings()["safe"]) and self.polisher.available()

    def start_recheck(self):
        """Every comment of this reviewer already in the PDF, not someone else's and not flagged yet."""
        sig = load_settings()["initials"]
        with self.review.lock:
            self.recheck = [a["id"] for a in self.review.annots if strip_pending(a.get("comment", "")).strip()
                            and not a.get("flag") and (not a.get("author") or a["author"] == sig)]
        # "run" tells the window that safe mode was switched on and the check is over, even one too quick for it
        # to see running, or with nothing to check: it then shows the flagged comments, old ones included
        self.rechecked = {"run": self.rechecked["run"] + 1, "checked": 0, "flagged": 0}
        if self.recheck:
            log(f"safe mode switched on: checking {len(self.recheck)} earlier comments")

    def _recheck_one(self):
        aid = self.recheck[0]  # stays counted as "left" until its check is done
        with self.review.lock:  # the comment as it is now: it may have been edited, deleted or flagged since
            a = next((x for x in self.review.annots if x["id"] == aid), None)
            text = strip_pending(a.get("comment", "")).strip() if a and not a.get("flag") else ""
        if text:
            try:
                bad = self.polisher.flag(text, active_rules(load_settings()))
            except Exception as e:  # noqa: BLE001  (an unchecked comment is better than a stopped worker)
                log("recheck failed:", e)
                bad = False
            self.rechecked["checked"] += 1
            if bad:
                self.rechecked["flagged"] += 1
                self.review.add_flag(aid)
        self.recheck.pop(0)
        if not self.recheck:
            log(f"earlier comments checked: {self.rechecked['checked']}, flagged: {self.rechecked['flagged']}")

    def _run(self):
        lower_priority()
        self.idle_since = time.time()
        while True:
            try:
                self._step()
            except Exception as e:  # noqa: BLE001  (2026-10-22: an error here once stopped all transcription)
                log("worker error, continuing:", e)
                time.sleep(5)

    def _step(self):
        if self.review.unsaved:
            self.review.rewrite()
        safe = self.safe_now()
        if safe and not self.was_safe and self.review.kind in ("pdf", "md"):
            self.start_recheck()
        elif not safe:
            self.recheck = []  # switched off again: new comments are checked as they come, as always
        self.was_safe = safe
        jobs = self._jobs()
        if not jobs and self.recheck:  # new clips first: they are what the reviewer is waiting for
            self._recheck_one()
            self.idle_since = time.time()
            return
        if not jobs:
            if (self.stt.model or self.polisher.llm) and time.time() - self.idle_since > UNLOAD_AFTER_S:
                self.stt.unload()
                self.polisher.unload()
            self.wake.wait(10)
            self.wake.clear()
            return
        self._do(jobs[0])
        self.idle_since = time.time()

    def _do(self, j):
        f, audio = j["file"], j["file"].with_suffix(".webm")
        self.stt.busy = True
        try:
            t0 = time.time()
            if "text" in j:  # transcribed before, only the save was left (orphan whose file was busy)
                said, text = j.get("said", j["text"]), j["text"]
            else:
                self.stt.spoken = None
                said = text = self.stt.transcribe(audio, j.get("lang", "en")) if audio.exists() else ""
            if j.get("safe") and said and "text" not in j:
                # Safe mode: only the polished text reaches the PDF and the log. If polishing fails, the
                # clip is retried and finally parked in failed\, never written as spoken.
                self.stt.state = "polishing"
                text = self.polisher.polish(said, self.stt.spoken or j.get("lang", "en"), j.get("rules"))
            flag = False
            if not j.get("safe") and j.get("check") and said and "text" not in j:
                self.stt.state = "checking"
                try:
                    flag = self.polisher.flag(said, j.get("rules"))
                except Exception as e:  # noqa: BLE001  (no check is better than no comment)
                    log("courtesy check failed:", e)
            log(f"transcribed in {time.time() - t0:.1f}s ({len(self._jobs()) - 1} left)"
                f"{' [safe mode]' if j.get('safe') else ''}: {len(text)} characters")  # never the text (PRIVACY.md)
            if j.get("keep") and audio.exists():
                keep_original(j, audio, said, text)
            # changed by safe mode: waits for the reviewer's approval, with what he said beside it (APPROVALS)
            rewritten = bool(j.get("safe") and said and text and said.strip() != text.strip())
            if rewritten and "text" not in j:  # once: a postponed save comes back with "text" set
                approval_add(j["out"], j["id"], said, text)
            if j["mine"]:
                self.finishing = j["id"]
                self.review.add_result(j["id"], text, flag, said if rewritten else None)
            elif text:
                try:
                    if not apply_to_file(Path(j["out"]), j["id"], text):
                        log(f"comment {j['id']} not found in {j['out']}; text was: {text}")
                except SaveError as e:  # keep the text with the clip; try the file again later
                    j.update(text=text, said=said)
                    f.write_text(json.dumps({k: v for k, v in j.items() if k not in ("file", "mine")}),
                                 encoding="utf-8")
                    log("save postponed:", e)
                    time.sleep(10)
                    return
            f.unlink(missing_ok=True)
            audio.unlink(missing_ok=True)
        except Exception as e:  # noqa: BLE001
            j["tries"] = j.get("tries", 0) + 1
            log(f"transcription failed (try {j['tries']}):", e)
            if j["tries"] >= 3:
                self.finishing = j["id"]
                if j["mine"]:
                    self.failed.append({"id": j["id"], "error": str(e)})
                    self.review.add_result(j["id"], FAILED_NOTE)
                else:
                    try:
                        apply_to_file(Path(j["out"]), j["id"], FAILED_NOTE)
                    except Exception as e2:  # noqa: BLE001
                        log("could not mark the failed comment in the file:", e2)
                failed = QUEUE.parent / "failed"
                failed.mkdir(exist_ok=True)
                for p in (f, audio):
                    if p.exists():
                        os.replace(p, failed / p.name)
            else:
                f.write_text(json.dumps({k: v for k, v in j.items() if k not in ("file", "mine")}), encoding="utf-8")
                time.sleep(5)
        finally:
            self.finishing = None
            self.stt.busy = False
            if self.stt.state == "working":
                self.stt.state = "ready"


def keep_original(j, audio: Path, said, text):
    """The private copy (Daniel's choice, off by default): the recording as mp3 and what was said,
    in %LOCALAPPDATA%\\VoiceReview\\originals\\<document>\\, never beside the PDF."""
    d = ORIGINALS / (j.get("name") or "unknown")
    d.mkdir(parents=True, exist_ok=True)
    try:
        import av
        with av.open(str(audio)) as src, av.open(str(d / f"{audio.stem}.mp3"), "w") as dst:
            st = dst.add_stream("mp3", rate=48000)
            st.bit_rate = 64000
            rs = av.AudioResampler(format="fltp", layout="mono", rate=48000)
            for frame in src.decode(audio=0):
                for f in rs.resample(frame):
                    for pkt in st.encode(f):
                        dst.mux(pkt)
            for pkt in st.encode(None):
                dst.mux(pkt)
    except Exception as e:  # noqa: BLE001
        log("mp3 failed, keeping the original recording:", e)
        shutil.copy2(audio, d / audio.name)
    with open(d / "comments.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"clip": audio.stem, "comment_id": j["id"], "review_file": j["out"], "said": said,
                            "written": text, "safe_mode": bool(j.get("safe"))}, ensure_ascii=False) + "\n")


def make_app(review: Comments, stt: Transcriber, worker: Worker):
    app = Flask(__name__, static_folder=None)
    clock = {"seen": None, "bye": None, "opened": False}
    app.config["clock"] = clock

    @app.after_request
    def no_store(resp):
        # Never let the browser keep anything (Daniel, 2026-10-19): page images are addressed by port,
        # page and zoom only, so a new document on a reused port showed the PREVIOUS document's cached
        # pages in full screen (Brave). Everything is local and fast; nothing is worth caching.
        resp.headers["Cache-Control"] = "no-store, max-age=0"
        return resp

    def touch():
        clock["seen"], clock["bye"] = time.time(), None

    def status(since=0):
        return {"stt": stt.state, "error": stt.error, "pending": worker.pending(), "failed": worker.failed,
                "results": review.results_since(since), "settings": load_settings(),
                "safe_available": worker.polisher.available(),
                "recheck": {"left": len(worker.recheck), **worker.rechecked}}

    @app.get("/")
    def index():
        clock["opened"] = True
        if review.kind == "md":  # the PDF window, with md.js replacing the page images by the rendered text
            html = (STATIC / "index.html").read_text(encoding="utf-8").replace(
                '<script src="/static/settings.js"></script>',
                '<script src="/static/settings.js"></script>\n<script src="/static/md.js"></script>')
            html = html.replace('<link rel="stylesheet" href="/static/style.css">',
                                '<link rel="stylesheet" href="/static/style.css">\n<link rel="stylesheet" href="/static/md.css">')
            return Response(html, mimetype="text/html")
        return send_from_directory(STATIC, "video.html" if review.kind == "video" else "index.html")

    @app.get("/mdfile/<path:rel>")
    def md_file(rel):
        f = review.media(rel) if review.kind == "md" else None
        return send_file(f) if f else ("", 404)

    @app.get("/media")
    def media():
        return send_file(review.src, conditional=True)  # Range requests, so the player can seek

    @app.get("/static/<path:p>")
    def static_files(p):
        r = send_from_directory(STATIC, p)
        r.headers["Cache-Control"] = "no-store"
        return r

    @app.get("/api/doc")
    def doc():
        touch()
        review.mark_approvals()
        return jsonify({**review.info(), **status(10**9), "model": MODEL_NAME, "version": VERSION})

    @app.get("/api/page/<int:n>.png")
    def page(n):
        zoom = min(max(float(request.args.get("zoom", 2)), 0.5), 8)  # 8 = max app zoom 4 x browser zoom 200%
        return Response(review.render(n, zoom), mimetype="image/png",
                        headers={"Cache-Control": "max-age=3600"})

    @app.get("/api/words/<int:n>")
    def words(n):
        return jsonify(review.words(n))

    @app.post("/api/annotations")
    def save():
        # not touch(): the closing window sends this save and /api/bye together, and when the save came second it
        # cancelled the goodbye, so the app lingered 5 minutes and its notifications came late (Daniel, 2026-10-28)
        clock["seen"] = time.time()
        data = request.get_json(force=True)
        if getattr(review, "retired", False):  # a fresh session has the file now; this one must not write over it
            log(f"ignored a save of {len(data.get('annots', []))} comments: this session of {review.src.name} has handed over")
            return jsonify({"ok": True, "out": str(review.shown), "saved_at": time.strftime("%H:%M:%S")})
        try:
            path = review.save(data["annots"], int(data.get("ack", 0)))
        except Exception as e:  # noqa: BLE001
            log("save failed:", e)
            return jsonify({"error": str(e)}), 500
        log(f"saved {len(data['annots'])} comments -> {path}")
        return jsonify({"ok": True, "out": path, "saved_at": time.strftime("%H:%M:%S")})

    @app.post("/api/comments-file")
    def comments_file():
        """"Save as .md" at the top of the comment list: the comments alone, as the list shows them now."""
        touch()
        data = request.get_json(force=True)
        if review.kind not in ("pdf", "md"):
            return jsonify({"error": "A video's comments are already in a file of their own."}), 400
        if getattr(review, "retired", False):
            return jsonify({"error": "This file was opened again in another window: use that one."}), 409
        try:
            review.save(data["annots"], int(data.get("ack", 0)))  # also merges texts the window has not seen yet
        except Exception as e:  # noqa: BLE001  (PDF open in Acrobat: the comments are in memory all the same)
            log("save failed:", e)
        try:
            with review.lock:
                byid = {a["id"]: a for a in review.annots}
                annots = [byid[i] for i in data["order"] if i in byid]
                path = write_comments_file(review, annots)
        except Exception as e:  # noqa: BLE001
            log("comments file failed:", e)
            return jsonify({"error": str(e)}), 500
        log(f"{len(annots)} comments alone -> {path}")
        pending = set(review.pending_ids())
        return jsonify({"path": str(path), "n": len(annots), "pending": sum(a["id"] in pending for a in annots),
                        "flagged": sum(bool(a.get("flag")) for a in annots),
                        "approve": sum(bool(a.get("approve")) for a in annots)})

    # A recording streams its pieces here while it runs (2026-10-29b). Daniel closed the video window in the middle
    # of a comment: the clip was only sent when the recording stopped, so it was lost with the window. Now the
    # pieces received so far are queued as that comment's clip if the window goes away before the whole clip comes.
    partial, kept = {}, set()

    @app.post("/api/chunk")
    def chunk():
        clock["seen"] = time.time()  # not touch(): a piece can arrive after the goodbye of a closing window
        aid, n = request.args.get("id", ""), int(request.args.get("n", 0))
        if aid and aid not in kept:
            partial.setdefault(aid, {})[n] = request.get_data()
        return "", 204

    def keep_partials():
        for aid, parts in list(partial.items()):
            del partial[aid]
            data, n = b"", 0
            while n in parts:  # the unbroken run from the first piece (it carries the header)
                data += parts[n]
                n += 1
            if len(data) >= MIN_CLIP_BYTES:
                kept.add(aid)
                worker.enqueue(data, aid)
                log(f"the window closed during a recording: kept its first {len(data) // 1024} KB as comment {aid}")

    @app.post("/api/transcribe")
    def transcribe():
        touch()
        aid = request.args.get("id", "")
        partial.pop(aid, None)
        if aid in kept:  # the whole clip came after the pieces were already queued for it
            log(f"comment {aid}: the whole clip arrived after its pieces were queued; ignored")
            return jsonify({"queued": len(worker.pending())})
        worker.enqueue(request.get_data(), aid)
        return jsonify({"queued": len(worker.pending())})

    # Close the file, open another in the same window (2026-10-29b, Daniel: "close the file without having to
    # reopen the app ... I don't want multiple files open"). Each document keeps its own server process (queue,
    # registry, crash recovery are built on that); this one hands the window over to a process for the next file
    # and exits once its own queue is done, as it does when its window is closed.
    @app.get("/api/recent")
    def recent():
        return jsonify({"files": [f for f in recent_files() if f != str(review.src)]})

    # The next file is picked in the window itself (2026-11-09c, Daniel: "the dialog box to open the file doesn't
    # appear"): folders and the files Voice Review opens, newest first; a file's path returns {"file": ...}.
    @app.get("/api/browse")
    def browse():
        touch()
        want = (request.args.get("dir") or "").strip().strip('"').strip()
        d = Path(os.path.expandvars(want)).expanduser() if want else review.src.parent
        try:
            if d.is_file():
                return jsonify({"file": str(d.resolve())})
            if not d.is_dir():
                return jsonify({"error": f"No such folder or file: {want}"})
            d = d.resolve()
            dirs, files = [], []
            for e in os.scandir(d):
                try:
                    hidden = getattr(e.stat(follow_symlinks=False), "st_file_attributes", 0) & 6  # hidden, system
                    if hidden or e.name.startswith((".", "$", "~$")):
                        continue
                    if e.is_dir():
                        dirs.append(e.name)
                    elif Path(e.name).suffix.lower() in VIDEO_EXTS | MD_EXTS | {".pdf"}:
                        files.append({"name": e.name, "mtime": e.stat().st_mtime})
                except OSError:
                    pass
        except OSError as ex:
            return jsonify({"error": f"Cannot open {d}: {ex.strerror or ex}"})
        dirs.sort(key=str.lower)
        files.sort(key=lambda f: -f["mtime"])
        return jsonify({"dir": str(d), "parent": str(d.parent) if d.parent != d else "", "sep": os.sep,
                        "dirs": dirs, "files": files, "places": browse_places(review.src.parent)})

    def handover():
        """Step aside if the document changed on disk since this session loaded it (2026-11-11): wait for the clips
        still queued (their text must reach the old review file first), then stop saving, leave the registry and
        let a fresh process open the file, which sets the old review aside as for any new version (2026-10-30a)."""
        if not changed_on_disk(review):
            return {"changed": False}
        t0 = time.time()
        while worker.has_work() and time.time() - t0 < HANDOVER_WAIT_S:
            time.sleep(0.5)
        if worker.has_work():
            log(f"{review.src.name} changed on disk, but comments are still being transcribed: not handing over yet")
            return {"changed": True, "busy": True}
        review.retired = True
        unregister(review.src)
        log(f"{review.src.name} changed on disk since this session loaded it; a fresh session will open it")
        return {"changed": True, "retired": True}

    @app.post("/api/handover")
    def handover_route():
        return jsonify(handover())

    @app.post("/api/open-other")
    def open_other():
        touch()
        path = ((request.get_json(force=True, silent=True) or {}).get("path") or "").strip().strip('"').strip()
        path = path or pick_file(review.src.parent)   # a pasted path may carry Explorer's "Copy as path" quotes
        if not path:
            return jsonify({"cancel": True})
        src = Path(path).resolve()
        if not src.is_file():
            return jsonify({"error": f"Not found: {src}"}), 404
        if src.suffix.lower() not in VIDEO_EXTS | MD_EXTS | {".pdf"}:
            return jsonify({"error": "Voice Review opens PDF, Markdown and video files."}), 400
        if src == review.src.resolve():
            h = handover()
            if not h["changed"]:
                return jsonify({"url": "/"})
            if h.get("busy"):
                return jsonify({"error": busy_message(src)}), 409
            port = None
        else:
            port = running_session(src)
            if port:
                h = ask_handover(port)
                if h.get("busy"):
                    return jsonify({"error": busy_message(src)}), 409
                if h.get("retired"):
                    port = None
        if not port:
            port = free_port(8765)
            exe = Path(sys.executable)
            if exe.with_name("pythonw.exe").exists():  # no console, so it logs to voice-review.log like a launch
                exe = exe.with_name("pythonw.exe")
            subprocess.Popen([str(exe), "-X", "utf8", str(Path(__file__).resolve()), str(src), "--no-browser",
                              "--port", str(port)], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            for _ in range(120):  # it binds its port before anything slow
                with socket.socket() as so:
                    if so.connect_ex(("127.0.0.1", port)) == 0:
                        break
                time.sleep(0.25)
            else:
                return jsonify({"error": f"{src.name} did not open (see the log)."}), 500
        log(f"closed {review.src.name}; the window moves to {src.name} (port {port})")
        return jsonify({"url": f"http://127.0.0.1:{port}/"})

    # ---------- read aloud (2026-11-08) ----------
    reader_dir = Path(setting("reader_dir", ""))

    @app.get("/api/read/status")
    def read_status():
        ok, why = reader.available(reader_dir)
        return jsonify({"available": ok and review.kind in ("pdf", "md"), "why": why, "voice_up": ok and reader.voice_up(0.5)})

    @app.get("/api/read/segments")
    def read_segments():
        if review.kind != "pdf":
            return jsonify({"segments": []})
        if getattr(review, "read_segs", None) is None:
            with review.lock:
                review.read_segs, review.read_secs = reader.pdf_read(review.doc)
        return jsonify({"segments": review.read_segs, "sections": review.read_secs})

    @app.post("/api/read/speak")
    def read_speak():
        clock["seen"] = time.time()
        j = request.get_json(force=True)
        text = " ".join(str(j.get("text", "")).split())[:3000]
        if not text:
            return jsonify({"error": "no text"}), 400
        try:
            wav = reader.speak(reader_dir, text, min(2.0, max(0.5, float(j.get("speed", 1.0)))),
                               min(2000, max(0, int(j.get("pause", 0)))), str(j.get("voice") or ""))
        except Exception as e:  # noqa: BLE001
            log("read aloud:", e)
            return jsonify({"error": str(e)}), 503
        return Response(wav, mimetype="audio/wav")

    @app.post("/api/read/shorten")
    def read_shorten():
        clock["seen"] = time.time()
        j = request.get_json(force=True)
        segs = [{"kind": str(x.get("kind", "p")), "text": str(x.get("text", ""))[:20000]} for x in j.get("segments", [])][:5000]
        pct = min(100.0, max(5.0, float(j.get("percent", 50))))
        method = "rewrite" if j.get("method") == "rewrite" else "abridge"
        lang = reader.LANG_NAMES.get(str(j.get("lang") or ""))
        to = reader.LANG_NAMES.get(str(j.get("to") or ""))      # read in another language (2026-11-09)
        log(f"read aloud: {len(segs)} paragraphs at {pct:.0f}% ({method}, {('into ' + to) if to else lang or 'its own language'})")  # never the text
        return jsonify({"job": reader.start_shorten(reader_dir, segs, pct, method, lang, to)})

    @app.get("/api/read/shorten/<jid>")
    def read_job(jid):
        r = reader.job(jid)
        return (jsonify(r), 200) if r else (jsonify({"error": "no such job"}), 404)

    @app.post("/api/polish")
    def polish_now():
        """The reviewer pressed "Rewrite politely" on a flagged comment."""
        touch()
        j = request.get_json(force=True)
        if not worker.polisher.available():
            return jsonify({"error": "The rewriting model is not installed: run Install.bat once while online."}), 400
        st = load_settings()
        try:
            text = worker.polisher.polish(j.get("text", ""), st["lang"] if st["lang"] != "auto" else "", active_rules(st), force=True)
        except Exception as e:  # noqa: BLE001
            return jsonify({"error": str(e)}), 500
        log(f"rewritten on request ({len(text)} characters)")  # never the text: the log is not private (2026-10-22)
        if j.get("id"):  # the whole comment was rewritten: it waits for approval like any other rewrite
            approval_add(review.out, j["id"], j.get("text", ""), text, replace=True)
        return jsonify({"text": text})

    @app.route("/api/settings", methods=["GET", "POST"])
    def settings():
        if request.method == "GET":
            return jsonify({**load_settings(), "safe_available": worker.polisher.available(),
                            "multilingual": not ENGLISH_ONLY, "model": MODEL_NAME, "version": VERSION, "langs": LANGUAGES,
                            "originals": str(ORIGINALS), "out": str(review.shown)})
        new = request.get_json(force=True)
        if new.get("safe") and not worker.polisher.available():
            return jsonify({"error": "Safe mode needs its model: run Install.bat once while online."}), 400
        cur = store_settings(new)
        worker.wake.set()  # safe mode just switched on: check the earlier comments now, not in 10 s
        if "note" in new:  # add or remove the note now, not at the next comment
            with review.lock:
                review._try_write()
        if "save_to" in new and review.kind in ("pdf", "md"):
            with review.lock:
                review.set_target(cur["save_to"])
                try:
                    review._write()  # all comments of this window go to the chosen file now
                except Exception as e:  # noqa: BLE001  (file open in Acrobat: the next save retries)
                    log("save failed:", e)
            log(f"comments now save to {review.out}")
        return jsonify({**cur, "out": str(review.shown)})

    @app.post("/api/ping")
    def ping():
        touch()
        return jsonify(status(int(request.args.get("since", 0))))

    @app.post("/api/close-window")
    def close_window_route():
        """Finish, once everything is saved: the page cannot close its own --app window (Brave refuses
        window.close() even with one history entry, 2026-10-28), so the window is asked to close from here."""
        return jsonify({"closed": close_window(request.get_json(force=True).get("title", ""))})

    @app.post("/api/bye")
    def bye():
        clock["bye"] = time.time()
        return "", 204

    def watchdog():
        warned = False
        while True:
            time.sleep(2)
            now = time.time()
            gone = clock["bye"] and now - clock["bye"] > BYE_EXIT_S or clock["seen"] and now - clock["seen"] > IDLE_EXIT_S
            if gone and partial:
                keep_partials()
            left = len(worker.pending())
            if gone and left and not warned:  # window closed with comments still queued: say so outside it
                warned = True
                # Daniel closed a window "while it was checking courtesy" and did not know what would happen to it
                # (2026-10-22, TODO item 2): say that both go on without the window and that nothing is lost.
                st = load_settings()
                doing = ("transcribed and rewritten by safe mode" if st.get("safe") else
                         "transcribed and checked for courtesy" if worker.polisher.available() else "transcribed")
                notify(f"Not ready to send: {review.src.name}",
                       f"{left} spoken comment{'s are' if left > 1 else ' is'} still being {doing}. This goes on "
                       "without the window, and nothing will be lost. Don't send the file yet; you will get a message "
                       "when it is complete.")
            if gone and not worker.has_work():  # queued clips are finished and saved first
                flagged = sum(1 for a in review.annots if a.get("flag")) if review.kind in ("pdf", "md") else 0
                try:
                    waiting = len(approvals(review.out))  # safe-mode rewrites not approved yet (2026-10-29f)
                except Exception:  # noqa: BLE001
                    waiting = 0
                if flagged or waiting:  # the window asked once before closing; this reminder outlives it (2026-10-28)
                    parts = []
                    if flagged:
                        parts.append(f"{flagged} comment{'s' if flagged > 1 else ''} may not be courteous: "
                                     f"{'they were' if flagged > 1 else 'it was'} written as you said "
                                     f"{'them' if flagged > 1 else 'it'} and marked ⚠.")
                    if waiting:
                        parts.append(f"{waiting} comment{'s' if waiting > 1 else ''} rewritten by safe mode "
                                     f"wait{'' if waiting > 1 else 's'} for your approval.")
                    notify(f"Check before sending: {review.src.name}",
                           (f"All comments are transcribed and saved in {review.shown.name}. " if warned else "")
                           + " ".join(parts) + f" Reopen {review.src.name} in Voice Review to decide.")
                elif warned:
                    notify(f"Ready to send: {review.src.name}",
                           f"All comments are transcribed and saved in {review.shown.name}."
                           + (" None was flagged by the courtesy check." if worker.polisher.available() else ""))
                log("window closed and queue empty, exiting")
                unregister(review.src)
                os._exit(0)

    threading.Thread(target=watchdog, daemon=True).start()
    return app


def close_window(title):
    """Ask the top-level window titled `title` to close, as its X would (WM_CLOSE). Only a title ending in
    " · voice review" is accepted, so no other program's window can be closed this way. Windows only."""
    # "Voice Review" alone is the title of a window whose file is closed (Quit on that screen, 2026-11-09c)
    if sys.platform != "win32" or not (title.endswith(" · voice review") or title == "Voice Review"):
        return False
    import ctypes
    from ctypes import wintypes
    u = ctypes.windll.user32
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def each(hwnd, _):
        n = u.GetWindowTextLengthW(hwnd)
        if n and u.IsWindowVisible(hwnd):
            buf = ctypes.create_unicode_buffer(n + 1)
            u.GetWindowTextW(hwnd, buf, n + 1)
            if buf.value == title:
                found.append(hwnd)
        return True

    u.EnumWindows(each, 0)
    for hwnd in found:
        u.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
    log(f"closing the window ({len(found)} found)")
    return bool(found)


def notify(title, text):
    """A desktop notification that outlives the window (Windows balloon/toast, or notify-send on Linux)."""
    log(f"notify: {title}: {text}")
    try:
        if sys.platform == "win32":
            q = lambda v: v.replace("'", "''")  # noqa: E731  (PowerShell single-quoted string)
            ps = ("Add-Type -AssemblyName System.Windows.Forms; Add-Type -AssemblyName System.Drawing;"
                  "$n=New-Object System.Windows.Forms.NotifyIcon; $n.Icon=[System.Drawing.SystemIcons]::Information;"
                  "$n.BalloonTipTitle='" + q(title) + "'; $n.BalloonTipText='" + q(text) + "';"
                  "$n.Visible=$true; $n.ShowBalloonTip(15000); Start-Sleep -Seconds 16; $n.Dispose()")
            subprocess.Popen(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        elif sys.platform == "darwin":
            q = lambda v: v.replace("\\", "\\\\").replace('"', '\\"')  # noqa: E731  (AppleScript string)
            subprocess.Popen(["osascript", "-e", f'display notification "{q(text)}" with title "{q(title)}"'])
        elif shutil.which("notify-send"):
            subprocess.Popen(["notify-send", "-u", "critical", title, text])
    except Exception as e:  # noqa: BLE001
        log("notification failed:", e)


def registry(src: Path):
    """One running session per document (2026-10-21). Daniel closed the window while clips were still being
    transcribed and reopened the PDF: a second process read the PDF before the texts were in, and its window
    saved over them. Now the second launch only opens a window onto the session still running."""
    d = QUEUE.parent / "open"
    d.mkdir(parents=True, exist_ok=True)
    return d / (hashlib.sha1(str(src).lower().encode("utf-8")).hexdigest()[:16] + ".json")


def running_session(src: Path):
    """The port of a live session of this document, or None."""
    f = registry(src)
    try:
        r = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if r.get("pid") == os.getpid() or not pid_alive(r.get("pid", 0)):
        return None
    with socket.socket() as s:
        s.settimeout(1.0)
        if s.connect_ex(("127.0.0.1", int(r["port"]))) != 0:
            return None
    return int(r["port"])


def src_stamp(src: Path):
    """When and how big the file was, to notice it being rewritten (2026-11-11)."""
    try:
        st = src.stat()
        return st.st_mtime_ns, st.st_size
    except OSError:
        return None


def changed_on_disk(review):
    """The document was rewritten since this session loaded it (2026-11-11, Daniel: "a real bug: Voice Review opens a
    different file than the one I pasted"). Claude rewrote README.md while Daniel's session of it was still alive; opening
    README.md again reused that session and showed the text loaded before the rewrite, twice. Never when the comments are
    written into the document itself: then the session changes the file and the change is its own."""
    if review.out == review.src:
        return False
    return src_stamp(review.src) != getattr(review, "loaded", None)


def ask_handover(port):
    """Ask the live session on `port` to step aside if its document changed on disk (see handover in make_app)."""
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/handover", data=b"{}", method="POST",
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=HANDOVER_WAIT_S + 20) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception as e:  # noqa: BLE001  (an old version without the route, or a session exiting): reuse as before
        log("handover request failed:", e)
        return {}


def busy_message(src: Path):
    return (f"{src.name} has changed since it was opened, but its last spoken comments are still being transcribed. "
            "Try again in a minute.")


def register(src: Path, port):
    registry(src).write_text(json.dumps({"pid": os.getpid(), "port": port, "src": str(src)}), encoding="utf-8")


def unregister(src: Path):
    try:
        f = registry(src)
        if json.loads(f.read_text(encoding="utf-8")).get("pid") == os.getpid():
            f.unlink()
    except (OSError, ValueError):
        pass


def recent_files():
    """The last files reviewed, newest first, those that still exist (for the "Open another file" screen)."""
    try:
        files = json.loads((QUEUE.parent / "recent.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [f for f in files if Path(f).is_file()][:10]


def remember(src: Path):
    files = [str(src)] + [f for f in recent_files() if f != str(src)]
    try:
        (QUEUE.parent / "recent.json").write_text(json.dumps(files[:10]), encoding="utf-8")
    except OSError:
        pass


def free_port(start):
    for p in range(start, start + 50):
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", p)) != 0:
                return p
    raise SystemExit("no free port")


def browse_places(here):
    """The shortcuts above the in-window file list: this file's folder, the usual user folders, Dropbox, the drives."""
    home = Path.home()
    out = [("This file's folder", here)]
    out += [(n, home / n) for n in ("Desktop", "Documents", "Downloads")]
    out += [("Dropbox", p) for p in [home / "Dropbox"] + [Path(f"{c}:\\Dropbox") for c in "CDEFG"]]
    if sys.platform == "win32":
        import ctypes
        mask = ctypes.windll.kernel32.GetLogicalDrives()   # no disk access, so a slow network drive cannot hang it
        out += [(f"{c}:", Path(f"{c}:\\")) for i, c in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ") if mask >> i & 1 and c > "B"]
    else:
        out.append(("Computer", Path("/")))
    seen, places = set(), []
    for name, p in out:
        try:
            if p.is_dir() and str(p) not in seen and not (name == "Dropbox" and any(x["name"] == "Dropbox" for x in places)):
                seen.add(str(p))
                places.append({"name": name, "path": str(p.resolve()) if len(str(p)) > 3 else str(p)})
        except OSError:
            pass
    return places


def pick_file(start=None):
    if sys.platform == "darwin":
        r = subprocess.run(["osascript", "-e", 'POSIX path of (choose file with prompt "PDF, Markdown or video to review")'],
                           capture_output=True, text=True)
        return r.stdout.strip()
    if sys.platform != "win32":  # Linux: GNOME's own dialog
        r = subprocess.run(["zenity", "--file-selection", "--title=PDF, Markdown or video to review",
                            "--file-filter=PDF, Markdown or video | *.pdf *.md *.markdown *.mp4 *.m4v *.mov *.webm *.mkv",
                            "--file-filter=All files | *"], capture_output=True, text=True)
        return r.stdout.strip()
    # The dialog must open in FRONT of the browser (2026-11-09, Daniel: "that open file window doesn't show up").
    # The app is a background process, and Windows keeps a background process's new windows behind the one in use;
    # an owner form that was never shown was not topmost either (2026-10-29b). Now the owner is SHOWN (invisible,
    # off screen, topmost), an Alt tap lifts the foreground lock, and the dialog it owns is topmost with it.
    folder = str(start).replace("'", "''") if start else ""
    ps = ("Add-Type -AssemblyName System.Windows.Forms;Add-Type -AssemblyName System.Drawing;"
          "Add-Type -Namespace VR -Name U -MemberDefinition '"
          "[DllImport(\"user32.dll\")] public static extern bool SetForegroundWindow(IntPtr h);"
          "[DllImport(\"user32.dll\")] public static extern void keybd_event(byte k, byte s, uint f, UIntPtr e);';"
          "$o=New-Object System.Windows.Forms.Form;$o.TopMost=$true;$o.ShowInTaskbar=$false;$o.Opacity=0;"
          "$o.FormBorderStyle='None';$o.StartPosition='Manual';$o.Size=New-Object System.Drawing.Size(1,1);"
          "$o.Location=New-Object System.Drawing.Point(-32000,-32000);$o.Show();"
          "[VR.U]::keybd_event(0x12,0,0,[UIntPtr]::Zero);[VR.U]::keybd_event(0x12,0,2,[UIntPtr]::Zero);"
          "[void][VR.U]::SetForegroundWindow($o.Handle);$o.Activate();"
          "$d=New-Object System.Windows.Forms.OpenFileDialog;"
          + (f"$d.InitialDirectory='{folder}';" if folder else "") +
          "$d.Filter='PDF, Markdown or video|*.pdf;*.md;*.markdown;*.mp4;*.m4v;*.mov;*.webm;*.mkv|All files|*.*';"
          "$d.Title='PDF, Markdown or video to review';if($d.ShowDialog($o) -eq 'OK'){$d.FileName};$o.Dispose()")
    r = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", ps], capture_output=True, text=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return r.stdout.strip()


# The window's own browser profile (2026-11-11b, TODO item 6). Daniel: "users should be prompted only once to grant
# microphone access." The browser keeps that permission per site, and the port is part of the site, so every file
# opened while another session was still alive (port 8766, 8767...) asked again; his Brave had a lasting "Allow"
# for 8765 only (the others were "this time" answers). The window now always opens in this profile, where the
# microphone is allowed in advance for the app's own ports, 127.0.0.1:8765 to 8814 (free_port's range), and
# nowhere else. It also bypasses proxies and VPNs from the first window (the 2026-10-21 fallback).
# config.json "own_window_profile": false goes back to the browser's normal profile.
WINDOW_PROFILE = QUEUE.parent / "window-profile"
APP_PORTS = range(8765, 8815)


def allow_microphone(profile: Path):
    """Write the microphone exception for the app's ports into the profile, unless that browser is running (it keeps
    its preferences in memory and would write over them; it read them when it started)."""
    if (profile / "lockfile").exists() or (profile / "SingletonLock").exists():
        return
    f = profile / "Default" / "Preferences"
    try:
        prefs = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
    except (OSError, ValueError):
        prefs = {}
    ex = prefs.setdefault("profile", {}).setdefault("content_settings", {}).setdefault("exceptions", {})
    mic = ex.setdefault("media_stream_mic", {})
    stamp = str(int((time.time() + 11644473600) * 1e6))  # Chromium's clock: microseconds since 1601
    added = 0
    for p in APP_PORTS:
        k = f"http://127.0.0.1:{p},*"
        if mic.get(k, {}).get("setting") != 1:
            mic[k] = {"last_modified": stamp, "setting": 1}
            added += 1
    if not added:
        return
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_name("Preferences.voice-review.tmp")
        tmp.write_text(json.dumps(prefs), encoding="utf-8")
        os.replace(tmp, f)
        log(f"  microphone allowed for the app's {added} ports in {profile}")
    except OSError as e:
        log("could not write the window profile's microphone permission:", e)


def open_window(url, window=None, fullscreen=False, isolated=False):
    """window: (x, y, w, h) to place it; fullscreen: the whole screen (two documents, 2026-10-19);
    else maximized. The window has a browser profile of its own (WINDOW_PROFILE: the microphone is never
    asked per port; no proxy). isolated: that profile even where config.json turned it off, for when the
    normal window never reached the app (2026-10-21: a laptop with a VPN on)."""
    edge = next((e for e in EDGES if e.exists()), None)
    if edge:
        place = (["--start-fullscreen"] if fullscreen else
                 [f"--window-position={window[0]},{window[1]}", f"--window-size={window[2]},{window[3]}"]
                 if window else ["--start-maximized"])
        own = []
        if isolated or CONFIG.get("own_window_profile", True) is not False:  # not setting(): its "or default" reads false as unset
            allow_microphone(WINDOW_PROFILE)
            own = [f"--user-data-dir={WINDOW_PROFILE}", "--no-proxy-server",
                   "--proxy-bypass-list=<-loopback>", "--no-first-run", "--no-default-browser-check"]
        subprocess.Popen([str(edge), f"--app={url}", *own, *place])
    elif sys.platform != "win32" and shutil.which("firefox"):
        subprocess.Popen(["firefox", "--new-window", url])
    else:
        webbrowser.open(url)


def make_fullscreen(title, timeout_s=20):
    """Put the window called `title` in full screen (F11), as Daniel would. Edge ignores
    --start-fullscreen when it is already running (measured 2026-10-19). F11 is sent only when that
    window is in front, so a key never lands in another program."""
    if sys.platform != "win32":
        return
    u = ctypes.windll.user32
    found = ctypes.c_void_p(0)
    proto = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def each(h, _):
        n = u.GetWindowTextLengthW(h)
        if n and u.IsWindowVisible(h):
            buf = ctypes.create_unicode_buffer(n + 1)
            u.GetWindowTextW(h, buf, n + 1)
            if buf.value.startswith(title):
                found.value = h
                return False
        return True
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        found.value = 0
        u.EnumWindows(proto(each), 0)
        if found.value:
            break
        time.sleep(0.25)
    if not found.value:
        log("  duo: window not found; press F11 for full screen")
        return
    time.sleep(1.0)                                   # let it finish appearing
    # already full screen (a browser that honours --start-fullscreen)? F11 would switch it OFF
    class RECT(ctypes.Structure):
        _fields_ = [("l", ctypes.c_long), ("t", ctypes.c_long), ("r", ctypes.c_long), ("b", ctypes.c_long)]
    r = RECT()
    u.GetWindowRect(found.value, ctypes.byref(r))
    u.MonitorFromWindow.restype = ctypes.c_void_p
    u.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    mon = u.MonitorFromWindow(ctypes.c_void_p(found.value), 2)
    class MI(ctypes.Structure):
        _fields_ = [("size", ctypes.c_ulong), ("mon", RECT), ("work", RECT), ("flags", ctypes.c_ulong)]
    mi = MI(); mi.size = ctypes.sizeof(MI)
    if mon and u.GetMonitorInfoW(mon, ctypes.byref(mi)) and \
            (r.l, r.t, r.r, r.b) == (mi.mon.l, mi.mon.t, mi.mon.r, mi.mon.b):
        log("  duo: already full screen")
        return
    u.ShowWindow(found.value, 9)
    u.SetForegroundWindow(found.value)
    time.sleep(0.3)
    if u.GetForegroundWindow() == found.value:
        u.keybd_event(0x7A, 0, 0, 0)                  # F11 down
        u.keybd_event(0x7A, 0, 2, 0)                  # F11 up
        log("  duo: full screen")
    else:
        log("  duo: window not in front; press F11 for full screen")


def main():
    if sys.stdout is None:  # pythonw: no console, log to a file instead
        sys.stdout = sys.stderr = open(Path(tempfile.gettempdir()) / "voice-review.log", "a", encoding="utf-8", buffering=1)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pdf", nargs="?")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--fit", action="store_true", help="no header, page at the window's full height")
    ap.add_argument("--window", help="x,y,w,h: place the window there")
    ap.add_argument("--duo", metavar="OTHER.pdf",
                    help="one full-screen window: this PDF on the left, OTHER.pdf on the right, each with its own comments")
    args = ap.parse_args()

    pdf = args.pdf or pick_file()
    if not pdf:
        sys.exit(0)
    src = Path(pdf).resolve()
    if not src.is_file():
        sys.exit(f"not found: {src}")

    live = None if args.duo else running_session(src)
    if live and ask_handover(live).get("retired"):  # its file changed on disk since it opened it (2026-11-11)
        log(f"{src.name} changed on disk; the session on port {live} handed over, starting a fresh one")
        live = None
    if live:
        url = f"http://127.0.0.1:{live}/" + ("?fit=1" if args.fit else "")
        log(f"{src.name} is still open in another session (port {live}), probably finishing its recordings; "
            f"opening a window onto it instead of starting a second one")
        if not args.no_browser:
            open_window(url, tuple(int(v) for v in args.window.split(",")) if args.window else None)
        sys.exit(0)

    remember(src)
    ext = src.suffix.lower()
    review = VideoReview(src) if ext in VIDEO_EXTS else MdReview(src) if ext in MD_EXTS else Review(src)
    review.loaded = src_stamp(src)  # to notice the file being rewritten while this session lives (2026-11-11)
    stt = Transcriber()
    worker = Worker(review, stt)
    port = free_port(args.port)
    url = f"http://127.0.0.1:{port}/" + ("?fit=1" if args.fit else "")
    window = tuple(int(v) for v in args.window.split(",")) if args.window else None
    log(f"reviewing {src}\n  comments save to {review.shown}\n  {url}\n  queue {QUEUE}"
        f"\n  model {MODEL_NAME}, {CPU_THREADS} threads, beam {BEAM}")
    if args.duo and not args.no_browser:
        # Two documents in one full-screen window (Daniel, 2026-10-19): the other PDF gets its own server
        # (its own _review.pdf, its own queue) on the next free port; duo.html shows both halves. Each
        # server exits by itself once the window is closed, as a single window does.
        from urllib.parse import quote
        other = Path(args.duo).resolve()
        if not other.is_file():
            sys.exit(f"not found: {other}")
        port2 = free_port(port + 1)
        subprocess.Popen([sys.executable, "-X", "utf8", str(Path(__file__).resolve()), str(other),
                          "--no-browser", "--port", str(port2)],
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        left = f"http://127.0.0.1:{port}/?fit=1&duo=left"
        right = f"http://127.0.0.1:{port2}/?fit=1&duo=right"
        duo = (f"http://127.0.0.1:{port}/static/duo.html?l={quote(left, safe='')}&r={quote(right, safe='')}"
               f"&t={quote(src.stem + ' + ' + other.stem, safe='')}")
        log(f"  duo: right half {other} on port {port2}")
        title = f"{src.stem} + {other.stem} · voice review"

        def open_duo():
            # the window loads both halves at once: wait until the right half's server answers
            # (measured 2026-10-19: opened too early, the right half stayed empty)
            for _ in range(80):
                with socket.socket() as s:
                    if s.connect_ex(("127.0.0.1", port2)) == 0:
                        break
                time.sleep(0.25)
            open_window(duo, None, True)
            make_fullscreen(title)
        threading.Timer(0.2, open_duo).start()
    # Listen BEFORE the window opens (2026-10-21): on a laptop in airplane mode, the window
    # came up before the server and showed "no connection to 127.0.0.1". Nothing here needs the internet.
    app = make_app(review, stt, worker)
    server = make_server("127.0.0.1", port, app, threaded=True)
    if not args.duo and not args.no_browser:
        def open_and_check():
            # If the window never asks for the page (a VPN or a proxy in the browser's way), open a second
            # one with a browser profile of its own and no proxy. Its microphone permission is asked once.
            open_window(url, window)
            for _ in range(int(WINDOW_WAIT_S * 4)):
                if app.config["clock"]["opened"]:
                    return
                time.sleep(0.25)
            log(f"  the window did not reach the app in {WINDOW_WAIT_S:.0f} s; opening one that bypasses proxies and VPNs")
            open_window(url, window, isolated=True)
        threading.Thread(target=open_and_check, daemon=True).start()
    if not args.duo:
        register(src, port)
    log(f"  listening on {url}  (version {VERSION})")
    server.serve_forever()


if __name__ == "__main__":
    main()
