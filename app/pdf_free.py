# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Daniel Attinger
"""Voice Review's PDF engine without PyMuPDF (2026-11-18; proof of concept of 2026-11-14 in nofitz-poc\\).

Two permissively licensed libraries do the work:
  * pypdfium2 (BSD-3-Clause or Apache-2.0; PDFium, the PDF engine of Chrome, BSD-3-Clause / Apache-2.0)
    shows the pages and reads the words, type sizes and bookmarks (class Doc);
  * pypdf (BSD-3-Clause, pure Python) reads and writes the comments and the Info dictionary.
Pillow (MIT-CMU) packs the rendered page as PNG.

pdf_mupdf.py offers the same functions with PyMuPDF; server.py picks one (config.json "pdf_engine").

Coordinates going in and out are "view space": PDF points, origin at the top-left corner of the page as shown,
page rotation applied; what the window uses. Class Geom converts to and from the PDF's own coordinates.

A comment as the engines exchange it with server.py ("raw" when read, "prepared" when written):
  {"id", "page", "kind": "text" | "area", "rects": [[x0, y0, x1, y1], ...], "text" (read only),
   "title", "content", "subject", "color" (None = the app's default), "done"}
server.py turns these into the window's comments and back (signatures, flags, pending notes).
"""
import ctypes
import io
import math
import re
import threading
import time

import pypdfium2 as pdfium
import pypdfium2.raw as raw
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (ArrayObject, DecodedStreamObject, DictionaryObject, FloatObject, IndirectObject,
                           NameObject, NumberObject, TextStringObject)

NAME = "free"
NOTE_ID = "voice-review-note"
DONE_ID = "voice-review-done-"
DONE_STATES = ("Completed", "Accepted")
SOURCE_KEY = "VoiceReviewSource"
ENGINE_KEY = "VoiceReviewEngine"   # in the Info dictionary of every file this engine wrote (see _legacy)
HIGHLIGHT_COLOR = (1.0, 1.0, 0.0)
AREA_COLOR = (0.93, 0.35, 0.10)
NOTE_COLOR = (1.0, 0.9, 0.2)
NOTE_SUBJECT = "Voice Review, Attinger Consulting"

# PDFium may not be called from two threads at once, not even for two different files.
LOCK = threading.RLock()


# ---------------------------------------------------------------------------------------------- geometry
class Geom:
    """One page's crop box (left, bottom, right, top, in the PDF's own coordinates) and rotation."""

    def __init__(self, left, bottom, right, top, rot):
        self.l, self.b, self.r, self.t, self.rot = float(left), float(bottom), float(right), float(top), int(rot) % 360
        self.W, self.H = self.r - self.l, self.t - self.b            # unrotated width and height

    @property
    def size(self):
        return (self.H, self.W) if self.rot in (90, 270) else (self.W, self.H)

    def to_view(self, X, Y):
        u, v = X - self.l, self.t - Y
        if self.rot == 90:
            return self.H - v, u
        if self.rot == 180:
            return self.W - u, self.H - v
        if self.rot == 270:
            return v, self.W - u
        return u, v

    def to_pdf(self, x, y):
        if self.rot == 90:
            u, v = y, self.H - x
        elif self.rot == 180:
            u, v = self.W - x, self.H - y
        elif self.rot == 270:
            u, v = self.W - y, x
        else:
            u, v = x, y
        return self.l + u, self.t - v

    def rect_to_view(self, l, b, r, t):
        (xa, ya), (xb, yb) = self.to_view(l, t), self.to_view(r, b)
        return [min(xa, xb), min(ya, yb), max(xa, xb), max(ya, yb)]

    def rect_to_pdf(self, x0, y0, x1, y1):
        (xa, ya), (xb, yb) = self.to_pdf(x0, y0), self.to_pdf(x1, y1)
        return [min(xa, xb), min(ya, yb), max(xa, xb), max(ya, yb)]


def _clip_box(box, media):
    """A crop box is only valid inside the media box (PyMuPDF and the PDF standard agree)."""
    return [max(box[0], media[0]), max(box[1], media[1]), min(box[2], media[2]), min(box[3], media[3])]


def _contains(r, x, y):
    return r[0] <= x <= r[2] and r[1] <= y <= r[3]


# ------------------------------------------------------------------------------------- opening with pypdf
def _reader(data: bytes):
    """pypdf's view of the file. A file pypdf cannot read is first re-saved by PDFium, which repairs what it
    can (PyMuPDF used to do that silently); the repaired copy is what gets the comments."""
    try:
        r = PdfReader(io.BytesIO(data))
        if r.is_encrypted:
            r.decrypt("")
        len(r.pages)
        return r, data
    except Exception:
        with LOCK:
            pdf = pdfium.PdfDocument(data)
            buf = io.BytesIO()
            pdf.save(buf)
            pdf.close()
        fixed = buf.getvalue()
        return PdfReader(io.BytesIO(fixed)), fixed


def _page_geom(page):
    media = [float(v) for v in page.mediabox]
    crop = _clip_box([float(v) for v in page.cropbox], media)
    return Geom(*crop, page.rotation)


def _annots(page):
    """The page's annotations as (reference or None, dictionary) pairs, in file order."""
    arr = page.get("/Annots")
    try:
        arr = arr.get_object() if arr is not None else []
    except Exception:
        return []
    out = []
    for a in arr or []:
        try:
            d = a.get_object()
        except Exception:
            continue
        if isinstance(d, DictionaryObject):
            out.append((a if isinstance(a, IndirectObject) else None, d))
    return out


def _s(d, key):
    v = d.get(key)
    try:
        v = v.get_object() if v is not None else None
    except Exception:
        return ""
    return str(v) if v is not None else ""


def _ref_num(d, key):
    v = d.raw_get(key) if key in d else None
    return v.idnum if isinstance(v, IndirectObject) else None


def _comment_id(ref, d, pno, k):
    return _s(d, "/NM") or (f"p{pno}x{ref.idnum}" if ref is not None else f"p{pno}k{k}")


def _floats_of(arr):
    try:
        return [float(v) for v in arr.get_object()]
    except Exception:
        return []


def _legacy(reader):
    """True for a file last written by the PyMuPDF engine (no ENGINE_KEY). That engine stored the window's
    rectangles on a turned page without turning them: Acrobat and Chrome showed such a comment elsewhere than
    where it was drawn (2026-11-18, a landscape table of main-private-2026-10-22_review.pdf). Its own comments
    on turned pages are read back the way it wrote them, so they appear where the reviewer drew them; the next
    save writes them correctly."""
    try:
        info = reader.trailer.get("/Info")
        info = info.get_object() if info is not None else None
        return not (info and "/" + ENGINE_KEY in info)
    except Exception:
        return True


def _ours(d):
    return _s(d, "/Subj").startswith("Voice Review") or bool(re.fullmatch(r"[a-z0-9]{9,16}", _s(d, "/NM")))


def _geom_for(g, d, legacy):
    return Geom(g.l, g.b, g.r, g.t, 0) if legacy and g.rot and _ours(d) else g


def _quad_rects(g, d):
    """A markup comment's rectangles in view space, one per QuadPoints group of four corners."""
    q = _floats_of(d.get("/QuadPoints", []))
    rects = []
    for i in range(0, len(q) - 7, 8):
        pts = [g.to_view(q[i + j], q[i + j + 1]) for j in (0, 2, 4, 6)]
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        rects.append([min(xs), min(ys), max(xs), max(ys)])
    return rects


# ------------------------------------------------------------------------- showing pages and reading words
class Doc:
    """A PDF opened from bytes: pages as images, words with their boxes, bookmarks, and its comments."""

    name = NAME

    def __init__(self, data: bytes):
        self.data = data
        with LOCK:
            self.pdf = pdfium.PdfDocument(data)
            self.page_count = len(self.pdf)
        self._geom, self._words = {}, {}

    def __len__(self):
        return self.page_count

    def close(self):
        with LOCK:
            self.pdf.close()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    def geom(self, n, page=None):
        if n not in self._geom:
            with LOCK:
                p = page or self.pdf[n]
                media = p.get_mediabox()
                self._geom[n] = Geom(*_clip_box(p.get_cropbox(), media), p.get_rotation())
        return self._geom[n]

    def page_size(self, n):
        return self.geom(n).size

    def pages_info(self):
        """[{w, h, label}] as /api/info gives them."""
        out = []
        for n in range(self.page_count):
            w, h = self.geom(n).size
            with LOCK:
                label = self.pdf.get_page_label(n) or ""
            out.append({"w": round(w, 2), "h": round(h, 2), "label": label})
        return out

    def render_png(self, n, zoom, max_pixels=48e6, compress_level=1):
        """Page n as PNG bytes at `zoom` (1 = 72 dpi), without the comments (the window draws them).
        Capped at ~48 megapixels so a poster-size page cannot exhaust memory. The picture is
        ceil(points x zoom) pixels wide and high, the size the window expects."""
        w, h = self.geom(n).size
        zoom = min(zoom, (max_pixels / max(w * h, 1)) ** 0.5)
        with LOCK:
            img = self.pdf[n].render(scale=zoom, draw_annots=False, may_draw_forms=False,
                                     rev_byteorder=True).to_pil()
        buf = io.BytesIO()
        img.save(buf, "PNG", compress_level=compress_level)
        return buf.getvalue()

    def render_pil(self, n, zoom):
        with LOCK:
            return self.pdf[n].render(scale=zoom, draw_annots=False, may_draw_forms=False,
                                      rev_byteorder=True).to_pil()

    def text(self, n):
        """The page's plain text (to recognise a rebuilt PDF)."""
        with LOCK:
            tp = self.pdf[n].get_textpage()
            try:
                return tp.get_text_bounded()
            finally:
                tp.close()

    def _chars(self, n, fonts=False):
        """Words of page n in the PDF's reading order, each [l, b, r, t, text, break_before, size, bold, angle]
        in the PDF's own coordinates. `break_before`: PDFium saw a line end before this word."""
        with LOCK:
            page = self.pdf[n]
            tp = page.get_textpage()
            words = []
            try:
                cnt = raw.FPDFText_CountChars(tp)
                rect = raw.FS_RECTF()
                get_u, get_box = raw.FPDFText_GetUnicode, raw.FPDFText_GetLooseCharBox
                name_buf, flags = ctypes.create_string_buffer(256), ctypes.c_int()
                mtx = raw.FS_MATRIX()
                cur, brk = None, True
                for i in range(cnt):
                    u = get_u(tp, i)
                    if u in (32, 160, 9, 13, 10, 0, 0xFFFE, 0xFEFF):
                        if cur:
                            words.append(cur)
                            cur = None
                        if u in (13, 10):
                            brk = True
                        continue
                    ch = "-" if u == 2 else chr(u)       # 2: PDFium's mark for a hyphen at a line end
                    if not get_box(tp, i, rect) or (rect.right <= rect.left and rect.top <= rect.bottom):
                        if cur:
                            cur[4] += ch
                        if u == 2 and cur:               # "configura-" ends its line; "tions" is the next word
                            words.append(cur)
                            cur, brk = None, True
                        continue
                    if cur is None:
                        size, bold, angle = 0.0, False, 0.0
                        if fonts:
                            # the size as printed: Word and Acrobat draw at a nominal 1 pt scaled by the text
                            # matrix, and FPDFText_GetFontSize gives the nominal size (PyMuPDF gives this one)
                            size = raw.FPDFText_GetFontSize(tp, i)
                            if raw.FPDFText_GetMatrix(tp, i, mtx):
                                size *= math.hypot(mtx.c, mtx.d) or 1.0
                            k = raw.FPDFText_GetFontInfo(tp, i, name_buf, 256, flags)
                            name = name_buf.raw[:max(k - 1, 0)].decode("utf-8", "replace").lower() if 0 < k <= 256 else ""
                            bold = (raw.FPDFText_GetFontWeight(tp, i) >= 600 or bool(flags.value & 0x40000)
                                    or bool(re.search(r"bold|black|heavy|cmbx|sfbx|-bd|bx\d", name)))
                            angle = raw.FPDFText_GetCharAngle(tp, i)
                        cur = [rect.left, rect.bottom, rect.right, rect.top, ch, brk, size, bold, angle]
                        brk = False
                    else:
                        cur[0], cur[1] = min(cur[0], rect.left), min(cur[1], rect.bottom)
                        cur[2], cur[3] = max(cur[2], rect.right), max(cur[3], rect.top)
                        cur[4] += ch
                    if u == 2:
                        words.append(cur)
                        cur, brk = None, True
                if cur:
                    words.append(cur)
            finally:
                tp.close()
        for w in words:                                  # letters outside the basic plane arrive in two halves
            if any(0xD800 <= ord(c) <= 0xDFFF for c in w[4]):
                w[4] = w[4].encode("utf-16", "surrogatepass").decode("utf-16", "replace")
        return words, self.geom(n)

    def _all_words(self, n):
        """[[x0, y0, x1, y1, word, block, line, size, bold, angle, aside]] in view space. Block and line numbers
        are worked out here from the positions (PDFium does not give them), in two passes. Lines: a word level
        with the line continues it. Blocks, with PyMuPDF's rule: a line whose foot is further below the last
        line's than 1.5 times its own main type size starts a new block, as does a line higher up or right of
        the block (another column). `aside`: a lone number in small type, such as the line numbers in a journal's
        review copy; reading aloud skips it. Measured 2026-11-18 on 55 PDFs against PyMuPDF; splitting lines at
        wide gaps as well matched its paragraphs less often. Lines run along the text's own direction."""
        if n in self._words:
            return self._words[n]
        raw_words, g = self._chars(n, True)
        vw, vh = g.size
        lines, cur = [], None                             # pass 1: words into lines
        top = bot = right = None
        for w in raw_words:
            x0, y0, x1, y1 = g.rect_to_view(w[0], w[1], w[2], w[3])
            if not (-0.5 <= (x0 + x1) / 2 <= vw + 0.5 and -0.5 <= (y0 + y1) / 2 <= vh + 0.5):
                continue                                  # outside the visible (cropped) page
            t, b = -w[3], -w[1]                           # top and foot, downwards, in the text's direction
            hgt = max(b - t, 0.1)
            item = (w, [round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)], t, b, w[6] if w[6] > 0.5 else hgt)
            # a new line: no longer level with the line, or PDFium saw a line end and the word starts to the
            # left of where the last one stopped (it also "ends a line" at a raised 3 in 10^3)
            if cur is None or (min(b, bot) - max(t, top) < 0.4 * min(hgt, max(bot - top, 0.1))
                               or (w[5] and w[0] < right - 1)):
                cur = [item]
                lines.append(cur)
                top, bot = t, b
            else:
                cur.append(item)
                top, bot = min(top, t), max(bot, b)
            right = w[2]
        out, block, line, prev, bx0, bx1 = [], 0, 0, None, None, None
        for ln in lines:                                  # pass 2: lines into blocks
            weight = {}
            for it in ln:
                weight[round(it[4], 1)] = weight.get(round(it[4], 1), 0) + len(it[0][4])
            main = max(weight, key=weight.get)            # the type size of most of its letters
            aside = [it[0][4].isdigit() and it[4] < 0.75 * main for it in ln]
            body = [it for it, a in zip(ln, aside) if not a] or ln
            t, b = min(it[2] for it in body), max(it[3] for it in body)
            x0, x1 = min(it[0][0] for it in body), max(it[0][2] for it in body)
            if prev is not None:
                if b - prev[1] > 1.5 * main or b < prev[0] or x0 > bx1 + 2:
                    block, line, bx0, bx1 = block + 1, 0, x0, x1
                else:
                    line += 1
            else:
                bx0, bx1 = x0, x1
            bx0, bx1 = min(bx0, x0), max(bx1, x1)
            prev = (t, b)
            for it, a in zip(ln, aside):
                w = it[0]
                out.append(it[1] + [w[4], block, line, round(w[6], 2), w[7], w[8], a])
        self._words[n] = out
        return out

    def words(self, n):
        """[[x0, y0, x1, y1, word, block, line]]: the shape the window receives."""
        return [w[:7] for w in self._all_words(n)]

    def text_blocks(self, n):
        """The page's text as blocks of lines of spans, in the shape of PyMuPDF's get_text("dict")["blocks"]
        (only what reader.py uses: bbox, lines, dir, spans with text, size and the bold flag 16)."""
        blocks = {}
        for w in self._all_words(n):
            if w[10]:
                continue                                  # a line number in the margin is not read
            b = blocks.setdefault(w[5], {"type": 0, "bbox": list(w[:4]), "lines": {}})
            bb = b["bbox"]
            b["bbox"] = [min(bb[0], w[0]), min(bb[1], w[1]), max(bb[2], w[2]), max(bb[3], w[3])]
            ln = b["lines"].get(w[6])
            if ln is None:
                ln = b["lines"][w[6]] = {"dir": (math.cos(w[9]), -math.sin(w[9])), "spans": []}
            elif ln["spans"]:
                ln["spans"][-1]["text"] += " "
            ln["spans"].append({"text": w[4], "size": w[7], "flags": 16 if w[8] else 0})
        out = []
        for k in sorted(blocks):
            b = blocks[k]
            b["lines"] = [b["lines"][j] for j in sorted(b["lines"])]
            out.append(b)
        return out

    def toc(self):
        """[[level, title, page number from 1]], as PyMuPDF's get_toc()."""
        out = []
        with LOCK:
            for bm in self.pdf.get_toc():
                dest = bm.get_dest()
                idx = dest.get_index() if dest else None
                out.append([bm.level + 1, bm.get_title(), (idx + 1) if idx is not None else -1])
        return out

    def crop_png(self, n, rect, dpi=150, pad=6):
        """A picture of one region of a page, `rect` in view space."""
        z = dpi / 72
        img = self.render_pil(n, z)
        x0, y0, x1, y1 = rect
        box = (max(int((x0 - pad) * z), 0), max(int((y0 - pad) * z), 0),
               min(int((x1 + pad) * z + 0.999), img.width), min(int((y1 + pad) * z + 0.999), img.height))
        buf = io.BytesIO()
        img.crop(box).save(buf, "PNG")
        return buf.getvalue()

    # ---------------------------------------------------------------------------------- the comments
    def source_mark(self):
        """The fingerprint of the original PDF kept in a review copy, or None. Works whether the Info
        dictionary sits in the trailer or is an object of its own (pdfTeX)."""
        try:
            info = _reader(self.data)[0].trailer.get("/Info")
            info = info.get_object() if info is not None else None
            v = info.get("/" + SOURCE_KEY) if info else None
            return str(v.get_object()) if v is not None else None
        except Exception:
            return None

    def same_pages(self, other):
        """The same number of pages, the same sizes and the same words (comments change none of these)."""
        if len(self) != len(other):
            return False
        return all(self.page_size(n) == other.page_size(n) and self.text(n) == other.text(n)
                   for n in range(len(self)))

    def annots_raw(self):
        """Every highlight and box of the file, with the words under it ("raw" comments, see the top)."""
        reader = _reader(self.data)[0]
        legacy = _legacy(reader)
        out = []
        for pno, page in enumerate(reader.pages):
            annots = _annots(page)
            if not annots:
                continue
            g0 = _page_geom(page)
            states = {}                                   # object number of a comment: its latest review state
            for ref, d in annots:
                if d.get("/Subtype") == "/Text" and "/State" in d and _ref_num(d, "/IRT"):
                    states[_ref_num(d, "/IRT")] = _s(d, "/State")
            words = None
            for k, (ref, d) in enumerate(annots):
                sub = d.get("/Subtype")
                if sub not in ("/Highlight", "/Square"):
                    continue
                rect = _floats_of(d.get("/Rect", [0, 0, 0, 0]))
                if len(rect) != 4:
                    continue
                g = _geom_for(g0, d, legacy)
                if sub == "/Highlight":
                    rects, kind = _quad_rects(g, d) or [g.rect_to_view(*rect)], "text"
                else:
                    rects, kind = [g.rect_to_view(*rect)], "area"
                rects = [[round(c, 2) for c in r] for r in rects]
                if pno < self.page_count:
                    words = words if words is not None else self.words(pno)
                    text = " ".join(w[4] for w in words
                                    if any(_contains(r, (w[0] + w[2]) / 2, (w[1] + w[3]) / 2) for r in rects))
                else:
                    text = ""
                color = _floats_of(d["/C"]) if "/C" in d else []
                out.append({"id": _comment_id(ref, d, pno, k), "page": pno, "kind": kind, "rects": rects,
                            "text": text, "title": _s(d, "/T"), "content": _s(d, "/Contents"),
                            "subject": _s(d, "/Subj"), "color": [round(c, 3) for c in color] or None,
                            "done": ref is not None and states.get(ref.idnum) in DONE_STATES, "rot": g0.rot})
        return out

    def annots_all(self):
        """Every comment of every kind, for extract_review.py: [{page, kind, rects (view space), rect, title,
        content, words, context}]. `words`: the words under it; `context`: the text of their blocks."""
        kinds = {"/Highlight": "highlight", "/Underline": "underline", "/StrikeOut": "strike-out",
                 "/Squiggly": "squiggly", "/Square": "region", "/Circle": "region", "/Text": "note",
                 "/FreeText": "text box"}
        reader = _reader(self.data)[0]
        legacy = _legacy(reader)
        out = []
        for pno, page in enumerate(reader.pages):
            annots = _annots(page)
            if not annots or pno >= self.page_count:
                continue
            g0 = _page_geom(page)
            words = self.words(pno)
            blocks = {}
            for w in words:
                blocks.setdefault(w[5], []).append(w[4])
            for ref, d in annots:
                kind = kinds.get(d.get("/Subtype"))
                rect = _floats_of(d.get("/Rect", [0, 0, 0, 0]))
                if kind is None or len(rect) != 4:
                    continue
                g = _geom_for(g0, d, legacy)
                box = g.rect_to_view(*rect)
                rects = (_quad_rects(g, d) if kind in ("highlight", "underline", "strike-out", "squiggly")
                         else []) or [box]
                hit = [w for w in words if any(_contains(r, (w[0] + w[2]) / 2, (w[1] + w[3]) / 2) for r in rects)]
                out.append({"page": pno, "kind": kind, "rects": rects, "rect": box, "title": _s(d, "/T"),
                            "content": _s(d, "/Contents"), "words": [w[4] for w in hit],
                            "context": " ".join(" ".join(blocks[b]) for b in sorted({w[5] for w in hit}))})
        return out


# ---------------------------------------------------------------------------------- writing the comments
def _name(s):
    return NameObject(s)


def _floats(vals):
    return ArrayObject(FloatObject(round(float(v), 3)) for v in vals)


def _pdf_date(t=None):
    t = time.localtime(t)
    off = time.strftime("%z", t) or "+0000"
    return time.strftime("D:%Y%m%d%H%M%S", t) + f"{off[:3]}'{off[3:5]}'"


def _form(writer, bbox, content, resources=None):
    """A small drawing (PDF "appearance stream"): how the comment looks in readers that do not draw
    comments themselves."""
    s = DecodedStreamObject()
    s.set_data(content.encode("ascii"))
    s.update({_name("/Type"): _name("/XObject"), _name("/Subtype"): _name("/Form"),
              _name("/FormType"): NumberObject(1), _name("/BBox"): _floats(bbox)})
    if resources is not None:
        s[_name("/Resources")] = resources
    return writer._add_object(s.flate_encode())


def _n(v):
    return f"{v:.3f}".rstrip("0").rstrip(".")


def _highlight_look(writer, quads, bbox, color):
    ops = ["/GS0 gs", " ".join(_n(c) for c in color) + " rg"]
    for q in quads:                                       # each: top-left, top-right, bottom-left, bottom-right
        (x1, y1), (x2, y2), (x3, y3), (x4, y4) = q
        ops.append(f"{_n(x1)} {_n(y1)} m {_n(x2)} {_n(y2)} l {_n(x4)} {_n(y4)} l {_n(x3)} {_n(y3)} l h f")
    gs = DictionaryObject({_name("/Type"): _name("/ExtGState"), _name("/BM"): _name("/Multiply")})
    res = DictionaryObject({_name("/ExtGState"): DictionaryObject({_name("/GS0"): gs})})
    return _form(writer, bbox, "\n".join(ops), res)


def _square_look(writer, bbox, color, width):
    x0, y0, x1, y1 = bbox
    h = width / 2
    ops = (f"{' '.join(_n(c) for c in color)} RG {_n(width)} w "
           f"{_n(x0 + h)} {_n(y0 + h)} {_n(x1 - x0 - width)} {_n(y1 - y0 - width)} re S")
    return _form(writer, bbox, ops)


def _note_look(writer, bbox, color):
    x0, y0, x1, y1 = bbox
    w, h = x1 - x0, y1 - y0
    ops = [f"{' '.join(_n(c) for c in color)} rg 0 0 0 RG 1 w",
           f"{_n(x0 + 1)} {_n(y0 + 1)} {_n(w - 2)} {_n(h - 2)} re B", "0.6 w"]
    for f in (0.3, 0.5, 0.7):
        ops.append(f"{_n(x0 + 0.2 * w)} {_n(y0 + f * h)} m {_n(x0 + 0.8 * w)} {_n(y0 + f * h)} l S")
    return _form(writer, bbox, "\n".join(ops))


def _set_text(d, key, value):
    d[_name(key)] = TextStringObject(value)


def _set_contents(d, content):
    if _s(d, "/Contents") != content or "/Contents" not in d:
        _set_text(d, "/Contents", content)
        d.pop("/RC", None)                                # Acrobat's formatted copy of the old text would win


def _fill_comment(writer, d, page_ref, g, a, now):
    """Put one prepared comment into the annotation dictionary `d` (new, or the one the file already had:
    then its replies, pop-up window and creation date stay valid)."""
    if a["kind"] == "text":
        quads, xs, ys = [], [], []
        for r in a["rects"]:
            x0, y0, x1, y1 = r
            q = [g.to_pdf(x0, y0), g.to_pdf(x1, y0), g.to_pdf(x0, y1), g.to_pdf(x1, y1)]
            quads.append(q)
            xs += [p[0] for p in q]
            ys += [p[1] for p in q]
        bbox = [min(xs), min(ys), max(xs), max(ys)]
        color = a.get("color") or HIGHLIGHT_COLOR
        d[_name("/Subtype")] = _name("/Highlight")
        d[_name("/QuadPoints")] = _floats(c for q in quads for p in q for c in p)
        d.pop("/BS", None)
        look = _highlight_look(writer, quads, bbox, color)
    else:
        bbox = g.rect_to_pdf(*a["rects"][0])
        color = a.get("color") or AREA_COLOR
        d[_name("/Subtype")] = _name("/Square")
        d.pop("/QuadPoints", None)
        d[_name("/BS")] = DictionaryObject({_name("/W"): FloatObject(1.5)})
        look = _square_look(writer, bbox, color, 1.5)
    d[_name("/Type")] = _name("/Annot")
    d[_name("/Rect")] = _floats(bbox)
    d[_name("/C")] = _floats(color)
    d[_name("/F")] = NumberObject(4)                      # printed with the page
    d[_name("/P")] = page_ref
    d[_name("/AP")] = DictionaryObject({_name("/N"): look})
    _set_text(d, "/T", a["title"])
    _set_text(d, "/Subj", a["subject"])
    _set_text(d, "/NM", a["id"])
    _set_text(d, "/M", now)
    if "/CreationDate" not in d:
        _set_text(d, "/CreationDate", now)
    _set_contents(d, a["content"])


def _drop_orphans(writer):
    """Leave out of the file every object the document no longer reaches: a deleted comment must not stay
    readable inside it. A walk from the catalogue and the Info dictionary that never decodes a stream; pypdf's
    own compress_identical_objects decompressed every picture to compare them (2.5 s for a 58-page paper)."""
    objs = writer._objects
    seen = [False] * len(objs)
    stack = [writer.root_object.indirect_reference]
    info = getattr(writer, "_info", None)
    if info is not None:
        stack.append(info if isinstance(info, IndirectObject) else getattr(info, "indirect_reference", None))
    while stack:
        v = stack.pop()
        if isinstance(v, IndirectObject):
            i = v.idnum - 1
            if v.pdf is not writer or not (0 <= i < len(objs)) or seen[i]:
                continue
            seen[i] = True
            v = objs[i]
        if isinstance(v, DictionaryObject):               # streams too: their dictionary, never their data
            stack.extend(dict.values(v))
        elif isinstance(v, ArrayObject):
            stack.extend(list.__iter__(v))
    for i, ok in enumerate(seen):
        if not ok:
            objs[i] = None


def _write(writer):
    _drop_orphans(writer)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def write(src_bytes: bytes, comments, note_text=None, source=None) -> bytes:
    """A copy of the PDF `src_bytes` carrying exactly `comments` (prepared, see the top) as its highlights and
    boxes. Every highlight and box of the file is replaced by the list; our own corner note and "Done" marks are
    written afresh; everything else someone added (replies, strike-outs, sticky notes, drawings, links) is left
    as it was. A comment that stays keeps its place in the file, so replies made to it in Acrobat stay attached;
    replies to a comment that was deleted go with it. `source`: the original's fingerprint, written to the Info
    dictionary. `note_text`: the sticky note in the top-right corner of the first page."""
    reader, src_bytes = _reader(src_bytes)
    old_ids = []                                          # per page: the id of each annotation, from the source
    for pno, page in enumerate(reader.pages):
        old_ids.append([_comment_id(ref, d, pno, k) for k, (ref, d) in enumerate(_annots(page))])
    writer = PdfWriter(clone_from=reader)
    now = _pdf_date()
    want = {}
    for a in comments:
        want.setdefault(a["page"], []).append(a)
    by_id = {a["id"]: a for a in comments}
    for pno, page in enumerate(writer.pages):
        annots = _annots(page)
        mine = want.get(pno, [])
        if not annots and not mine and not (pno == 0 and note_text and comments):
            continue
        g = _page_geom(page)
        page_ref = page.indirect_reference
        keep, gone, reused = [], set(), {}
        for k, (ref, d) in enumerate(annots):
            sub, aid = d.get("/Subtype"), old_ids[pno][k] if k < len(old_ids[pno]) else ""
            nm = _s(d, "/NM")
            ours = sub == "/Text" and (nm == NOTE_ID or nm.startswith(DONE_ID) or "/State" in d)
            if sub in ("/Highlight", "/Square"):
                a = by_id.get(aid)
                if a is not None and a["page"] == pno and ref is not None and aid not in reused:
                    _fill_comment(writer, d, page_ref, g, a, now)
                    reused[aid] = ref
                    keep.append(ref)
                elif ref is not None:
                    gone.add(ref.idnum)
            elif ours:
                if ref is not None:
                    gone.add(ref.idnum)
            else:
                keep.append(ref if ref is not None else d)
        changed = True                                    # replies and pop-ups of a removed comment go with it
        while changed:
            changed = False
            for item in list(keep):
                if not isinstance(item, IndirectObject):
                    continue
                d = item.get_object()
                if _ref_num(d, "/IRT") in gone or _ref_num(d, "/Parent") in gone:
                    gone.add(item.idnum)
                    keep.remove(item)
                    changed = True
        # Empty what was removed. pypdf only drops an object nothing points to, and a removed comment and
        # its removed "Done" reply point to each other: without this the deleted text stayed in the file.
        for num in gone:
            dead = writer.get_object(num)
            if isinstance(dead, DictionaryObject):
                dead.clear()
        for a in sorted(mine, key=lambda a: (a["rects"][0][1], a["rects"][0][0])):
            ref = reused.get(a["id"])
            if ref is None:
                d = DictionaryObject()
                _fill_comment(writer, d, page_ref, g, a, now)
                ref = writer._add_object(d)
                keep.append(ref)
            if a.get("done"):                             # a hidden "review state" reply: Acrobat shows "Completed"
                r = ref.get_object()["/Rect"]
                s = DictionaryObject({
                    _name("/Type"): _name("/Annot"), _name("/Subtype"): _name("/Text"), _name("/Name"): _name("/Note"),
                    _name("/Rect"): _floats([r[0], float(r[3]) - 20, float(r[0]) + 20, r[3]]),
                    _name("/F"): NumberObject(30), _name("/P"): page_ref, _name("/IRT"): ref,
                    _name("/StateModel"): TextStringObject("Review"), _name("/State"): TextStringObject("Completed")})
                _set_text(s, "/Contents", "Done")
                _set_text(s, "/T", a["title"])
                _set_text(s, "/Subj", NOTE_SUBJECT)
                _set_text(s, "/NM", DONE_ID + a["id"])
                _set_text(s, "/M", now)
                keep.append(writer._add_object(s))
        if pno == 0 and note_text and comments:
            w, _h = g.size
            bbox = g.rect_to_pdf(w - 28, 14, w - 8, 34)
            s = DictionaryObject({
                _name("/Type"): _name("/Annot"), _name("/Subtype"): _name("/Text"), _name("/Name"): _name("/Note"),
                _name("/Rect"): _floats(bbox), _name("/C"): _floats(NOTE_COLOR), _name("/F"): NumberObject(28),
                _name("/P"): page_ref, _name("/AP"): DictionaryObject({_name("/N"): _note_look(writer, bbox, NOTE_COLOR)})})
            _set_text(s, "/Contents", note_text)
            _set_text(s, "/T", "Voice Review")
            _set_text(s, "/Subj", NOTE_SUBJECT)
            _set_text(s, "/NM", NOTE_ID)
            _set_text(s, "/M", now)
            keep.append(writer._add_object(s))
        if keep:
            page[_name("/Annots")] = ArrayObject(keep)
        elif "/Annots" in page:
            del page["/Annots"]
    meta = {"/" + ENGINE_KEY: NAME}
    if source:
        meta["/" + SOURCE_KEY] = source
    writer.add_metadata(meta)
    return _write(writer)


def update_comment(data: bytes, aid: str, fn):
    """The file with comment `aid`'s text replaced by fn(title, content), or None if it is not there
    (a late transcription for a window long gone)."""
    reader, data = _reader(data)
    hits = []
    for pno, page in enumerate(reader.pages):
        for k, (ref, d) in enumerate(_annots(page)):
            if d.get("/Subtype") in ("/Highlight", "/Square") and _comment_id(ref, d, pno, k) == aid:
                hits.append((pno, k))
    if not hits:
        return None
    writer = PdfWriter(clone_from=reader)
    pno, k = hits[0]
    _ref, d = _annots(writer.pages[pno])[k]
    _set_contents(d, fn(_s(d, "/T"), _s(d, "/Contents")))
    _set_text(d, "/M", _pdf_date())
    if not _s(d, "/NM"):
        _set_text(d, "/NM", aid)
    return _write(writer)
