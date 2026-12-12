"""
DPC Agent — document reading (PDF and DjVu).

`read_file` decodes every path as UTF-8 with errors="replace", so a paper
handed to an agent came back as replacement characters — and came back as a
*string*, so nothing reported a failure. This tool reads the text layer of a
PDF or a DjVu instead, page by page, and says per page what it got and what it
did not. PDF goes through pypdfium2 in this process; DjVu through DjVuLibre's
command-line tools as bounded subprocesses. The answer shape is the same for
both, and what the formats do not share is said rather than smoothed over: a
DjVu text layer carries no font attribution, so the unreliable-mathematics
check below cannot run on one.

A page with no text layer is a scan, and the only local way to read one is to
render it and look. That route exists here, and every part of it is bounded:
it never starts without being asked or without the page proving it has no
text, it never runs more pages than the caller allowed, it refuses in advance
with the price rather than spending it, and a page it has read once is not
read again. The GPU is shared with everything else on the machine, which is
what all of that is protecting.

What it deliberately does **not** do:

- **repair mathematics.** Measured on four TeX documents 2026-08-13: the
  characters a math font puts in the text layer are wrong in several font
  families at once (CMSY in four documents out of four, CMEX, MSBM, TeX-matha),
  the same font is right in one place and wrong in another, and one document
  emits 27 NUL bytes that carry nothing to repair. A substitution table would
  therefore be both endless and a lie on prose (`P` really is `P` most of the
  time). It detects and flags instead: an honest gap beats a plausible repair.
- **fetch anything.** This tool opens no URL of its own; the arXiv-HTML route,
  which is the only one that can return a paper's real formulas, is a separate
  tool, because a file reader that quietly reached out would misrepresent what
  the firewall panel promises about it. Note what that does *not* say: the
  vision provider it hands a page to may itself be a peer's model reached over
  P2P, which is how a node with no GPU reads a scan at all.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import math
import os
import re
import shutil
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple

from ...managers.llama_server_supervisor import (
    a_card_borrow,
    current_card_hold,
    waiting_for_the_card_at_most,
)
from .core import _resolve_file_path, shown_path
from .process import CEILING_HINT, captured_sizes, run_supervised
from .registry import ToolContext, ToolEntry

log = logging.getLogger(__name__)

# Two vision pages at the measured tail plus margin; shared between ToolEntry and card wait bound.
_TOOL_TIMEOUT_S = 600

# One call reads at most this many pages, whatever the range says. The range is
# the interface; this is the backstop that keeps a 2000-page file from being
# pulled whole by a loop nobody is watching.
MAX_PAGES_PER_CALL = 20
DEFAULT_PAGES = 10

# What a tool may hand back before the agent loop cuts it off: 15 000 characters
# (`dpc_agent/loop.py:_truncate_tool_result`), and the cut lands mid-JSON, so
# what arrives is not even parseable. Pages are the wrong unit to bound a
# response by — twenty pages of a real paper are 60 000 characters and can never
# fit. So the text is filled to a budget and the response says which pages it
# stopped at, which is the difference between a short answer and a broken one.
MAX_TEXT_CHARS = 11000

# Small formatting pieces for the written-out form, kept here so the writer
# below reads as one statement rather than a wall of escapes.
NL = chr(10)
NL2 = NL * 2
PAGE_HEADING = "## Page {n}" + NL2
FILE_HEADING = "# {name}" + NL2 + "pages {first}-{last} of {total}" + NL2


# Fonts whose glyphs have no Latin meaning at all: symbol, extension, blackboard
# and the mathabx family. A Latin letter or an ASCII punctuation mark coming out
# of one of these is a lie by construction — the font's ToUnicode map is wrong.
# The letter fonts (CMMI math italic, CMR roman) are deliberately absent: a math
# italic x extracting as "x" is correct, and counting those flagged 295
# characters on one page that were never broken.
SYMBOL_FONT_MARKERS = (
    "CMSY", "CMEX", "MSAM", "MSBM", "TeX-math", "wasy", "stmary",
    "rsfs", "eufm", "esint", "mathx", "matha",
)

# Below this codepoint a character from a symbol font is suspect. Everything a
# real mathematical symbol needs lives above it.
SUSPECT_BELOW = 0x2000

# A page whose text layer holds fewer characters than this is thin. The number
# is not ours: it is TEXT_MIN_CHARS in dpc-library's re-measurement
# (`tools/textlayer_remeasure.py`), which sorts every page into none (0 chars) /
# thin (< 300) / text / garbage. Borrowed rather than re-derived so that a page
# this tool calls thin is the same page that measurement calls thin.
THIN_TEXT_CHARS = 300

# ...and what beside a thin layer makes the page worth doubting.
# dpc-library's `docs/plan.md` Stage 3 checks every page of a born-digital book
# against an escalation signal — `n_long_vec >= 4 OR img_area_share >= 0.30 OR
# n_images >= 3` — before it is trusted on the cheap text-extraction path.
# The flag now uses all three disjuncts (`_thin_facsimile_reason`); a disjunct
# whose measurement is None did not fire. Only n_images was usable at first, and
# an ordinary scan — one full-page image under a header-sized layer — was never
# flagged. Observed 2026-09-22 on pages 29/31/33 of a four-volume scan: 34
# characters of running header beside 10-11 image objects, returned as text with
# nothing said about the page underneath. DjVu carries raster chunk counts only,
# so for it the image count is still the one disjunct.
FACSIMILE_MIN_IMAGES = 3

# The other two disjuncts of the same signal, with 0014's and plan.md's numbers. A
# "long" vector is a straight segment (or a rectangle's longer side) of at least
# MIN_VEC_LEN_PT, measured as dpc-library's `tools/step2_escalation.py` measures it:
# shorter ones are the overbars and fraction rules of ordinary mathematics, which
# fire on nearly every page of a maths book if they are counted.
MIN_VEC_LEN_PT = 50.0
DIAGRAM_MIN_LONG_VEC = 4
DIAGRAM_MIN_IMG_AREA_SHARE = 0.30

# The vision route, and every number here is a bound rather than a preference.
VISION_DPI = 150                    # 2162 image tokens for an A4 page, measured
DEFAULT_MAX_VISION_PAGES = 2        # per call; the caller raises it deliberately
# Measured 2026-08-13: 15 s on a prose scan, 40 s on a page of dense
# mathematics. The refusal quotes the pessimistic end — a price that turns out
# lower is a good surprise, and `vision_seconds` reports what it actually was.
VISION_SECONDS_PER_PAGE = 40
MAX_RENDER_MEGAPIXELS = 40          # a hostile MediaBox renders into whatever it likes
MIN_FIT_RENDER_DPI = 72             # below this text is unreadable to a model; and a hostile MediaBox is refused
VISION_PROMPT = (
    "Transcribe this page exactly as printed, in reading order. Write any "
    "mathematics as LaTeX. Output only the transcription."
)
VISION_TEMPERATURE = 0
# Bumped when the prompt changes, because a cached transcription made by a
# different instruction is a different answer to a different question.
VISION_PROMPT_VERSION = 1


def _parse_pages(spec: Optional[str], total: int) -> Tuple[List[int], List[str]]:
    """Turn "2", "1-5", "2,7,9-12" into page numbers, with what was dropped.

    Returns 1-based page numbers, clamped to the document, deduplicated and
    ordered. The second element is the list of complaints — a range that names
    pages the document does not have is worth saying out loud rather than
    silently returning fewer pages than asked for.
    """
    notes: List[str] = []
    if not spec or not spec.strip():
        wanted = list(range(1, min(DEFAULT_PAGES, total) + 1))
        if total > len(wanted):
            notes.append(
                f"no page range given: read the first {len(wanted)} of {total} pages"
            )
        return wanted, notes

    out: List[int] = []
    for part in spec.replace(" ", "").split(","):
        if not part:
            continue
        try:
            if "-" in part.lstrip("-"):
                lo_s, hi_s = part.split("-", 1)
                lo, hi = int(lo_s), int(hi_s)
                if lo > hi:
                    notes.append(f"range '{part}' runs backwards and was skipped")
                    continue
                out.extend(range(lo, hi + 1))
            else:
                out.append(int(part))
        except ValueError:
            notes.append(f"'{part}' is not a page or a range and was skipped")

    kept = sorted({p for p in out if 1 <= p <= total})
    dropped = sorted({p for p in out if p < 1 or p > total})
    if dropped:
        notes.append(
            f"pages {dropped} are outside this document, which has {total}"
        )
    if len(kept) > MAX_PAGES_PER_CALL:
        notes.append(
            f"{len(kept)} pages requested; reading the first {MAX_PAGES_PER_CALL}. "
            f"Call again with the rest."
        )
        kept = kept[:MAX_PAGES_PER_CALL]
    return kept, notes


def _file_digest(path: Path) -> str:
    """SHA-256 read a megabyte at a time.

    The whole point of the page range is that a 2000-page document is never
    pulled in whole; reading it whole to hash it would give that back at the
    one moment nobody is looking.
    """
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _char_fonts(textpage) -> Optional[List[str]]:
    """Font name per character, or None if this pdfium cannot say.

    pdfium has renamed its font functions across major versions, and a reader
    that stops working because the detector cannot run would be a worse trade
    than a reader with no detector. So the caller degrades instead: the text
    still comes back, and the response says the detector was unavailable.
    """
    try:
        import ctypes

        import pypdfium2.raw as C

        raw = textpage.raw
        count = C.FPDFText_CountChars(raw)
        buf = ctypes.create_string_buffer(256)
        flags = ctypes.c_int()
        names = []
        for i in range(count):
            n = C.FPDFText_GetFontInfo(raw, i, buf, 256, ctypes.byref(flags))
            names.append(buf.raw[: max(0, n)].decode("utf-8", "ignore").rstrip("\x00"))
        return names
    except Exception as exc:  # pragma: no cover - depends on the pdfium build
        log.debug("per-character font attribution unavailable: %s", exc)
        return None


def _suspect_characters(
    text: str, fonts: Optional[List[str]]
) -> Tuple[str, int, List[str]]:
    """What the check found, as (status, count, fonts).

    Three statuses, and the third one is the point. `ran` means the page was
    checked. `unavailable` means this pdfium could not attribute characters at
    all. `attribution_mismatch` means it could, but the two sequences do not
    line up — pdfium counted characters the extracted string does not carry (a
    hyphenation artefact, a generated space), and since attribution is per
    index, every index past the first mismatch points at the wrong glyph.

    A count of zero would be the natural thing to return for the last two, and
    it is exactly wrong: zero suspect characters reads as "checked, clean" in
    the one case where nothing was checked at all.
    """
    if fonts is None:
        return "unavailable", 0, []
    if len(fonts) != len(text):
        return "attribution_mismatch", 0, []
    bad: Dict[str, int] = {}
    for ch, font in zip(text, fonts):
        cp = ord(ch)
        if cp < 0x20 and ch not in "\t\n\r":
            bad[font or "?"] = bad.get(font or "?", 0) + 1
            continue
        if cp >= SUSPECT_BELOW or ch.isspace():
            continue
        if any(m in font for m in SYMBOL_FONT_MARKERS):
            bad[font] = bad.get(font, 0) + 1
    return "ran", sum(bad.values()), sorted(bad)


def _long_segments(obj) -> int:
    """How many long straight segments this path object draws, in page space.

    A closed axis-aligned four-sided path counts once, by its longer side, the way
    the library's measurement counts a PDF `re` operator; every other straight
    segment counts by its own length. Curves are not counted. The object's own
    matrix is applied, so a path drawn small and scaled up is measured as drawn.
    Points of a path inside a form XObject stay in the form's space.
    """
    import ctypes

    import pypdfium2.raw as C

    raw = obj.raw
    n = C.FPDFPath_CountSegments(raw)
    if n <= 0:
        return 0
    a, b, c, d, e, f = obj.get_matrix().get()
    x = ctypes.c_float()
    y = ctypes.c_float()
    kinds: List[int] = []
    xs: List[float] = []
    ys: List[float] = []
    for i in range(n):
        seg = C.FPDFPath_GetPathSegment(raw, i)
        kind = C.FPDFPathSegment_GetType(seg)
        if kind == C.FPDF_SEGMENT_BEZIERTO:
            continue
        C.FPDFPathSegment_GetPoint(seg, ctypes.byref(x), ctypes.byref(y))
        kinds.append(kind)
        xs.append(a * x.value + c * y.value + e)
        ys.append(b * x.value + d * y.value + f)
    count = len(kinds)
    if count in (4, 5) and kinds[0] == C.FPDF_SEGMENT_MOVETO:
        closes = count == 4 or (abs(xs[4] - xs[0]) + abs(ys[4] - ys[0]) <= 0.01)
        cx = {round(v, 1) for v in xs[:4]}
        cy = {round(v, 1) for v in ys[:4]}
        if closes and len(cx) == 2 and len(cy) == 2 and len(set(zip(
                (round(v, 1) for v in xs[:4]), (round(v, 1) for v in ys[:4])))) == 4:
            side = max(max(xs[:4]) - min(xs[:4]), max(ys[:4]) - min(ys[:4]))
            return 1 if side >= MIN_VEC_LEN_PT else 0
    total = 0
    for i in range(1, count):
        if kinds[i] == C.FPDF_SEGMENT_LINETO:
            if ((xs[i] - xs[i - 1]) ** 2 + (ys[i] - ys[i - 1]) ** 2) ** 0.5 >= MIN_VEC_LEN_PT:
                total += 1
    return total


def _page_inventory(page) -> Dict[str, Any]:
    """Fonts, image count, long-vector count and image area share, in one pass.

    Every measured field is None when nothing could be counted, for the reason
    below: a page reported as carrying no images or no drawings, when in truth
    nobody could look, is how "there is no figure here" gets said about a figure.
    The vector count is None on its own when only the path walk failed.
    """
    fonts: Set[str] = set()
    images = 0
    vectors: Optional[int] = 0
    covered = 0.0
    try:
        objects = list(page.get_objects() or [])
        # The image bounds below are in unrotated page space and keep the box's
        # origin, so the page box must be too: get_bbox() is the same frame,
        # where get_size() is rotated and always starts at (0, 0). The area is
        # rotation-invariant, so the share is the same on a /Rotate 90 page.
        box_l, box_b, box_r, box_t = page.get_bbox()
        width, height = box_r - box_l, box_t - box_b
    except Exception as exc:  # pragma: no cover
        log.debug("page object inventory unavailable: %s", exc)
        return {"fonts": fonts, "images": None, "n_long_vec": None, "img_area_share": None}
    for obj in objects:
        try:
            kind = int(obj.type)
            if kind == 3:  # FPDF_PAGEOBJ_IMAGE
                images += 1
                left, bottom, right, top = obj.get_bounds()
                w = min(right, box_r) - max(left, box_l)
                h = min(top, box_t) - max(bottom, box_b)
                if w > 0 and h > 0:
                    covered += w * h
                continue
            if kind == 2:  # FPDF_PAGEOBJ_PATH
                if vectors is not None:
                    left, bottom, right, top = obj.get_bounds()
                    # A segment cannot be longer than the box's diagonal, so a
                    # small box is skipped without walking its segments.
                    if ((right - left) ** 2 + (top - bottom) ** 2) ** 0.5 >= MIN_VEC_LEN_PT:
                        try:
                            vectors += _long_segments(obj)
                        except Exception as exc:  # pragma: no cover
                            log.debug("path walk unavailable: %s", exc)
                            vectors = None
                continue
            font = getattr(obj, "get_font", None)
            if font is None:
                continue
            f = obj.get_font()
            if f is not None:
                fonts.add(f.get_base_name())
        except Exception:
            continue
    area = width * height
    share = None if area <= 0 else round(min(1.0, covered / area), 4)
    return {"fonts": fonts, "images": images, "n_long_vec": vectors, "img_area_share": share}


def _page_fonts_and_images(page) -> Tuple[Set[str], Optional[int]]:
    """Font base names and the image count, or None when nothing could be counted."""
    inv = _page_inventory(page)
    return inv["fonts"], inv["images"]


def _is_diagram(entry: Dict[str, Any]) -> Optional[bool]:
    """0014's diagram signal: n_long_vec >= 4 OR img_area_share >= 0.30 OR n_images >= 3.

    None when the page carries no vector or area measurement (DjVu, or an inventory
    that failed): a signal that could not be computed is not a signal that is off.
    """
    vec = entry.get("n_long_vec")
    share = entry.get("img_area_share")
    if vec is None or share is None:
        return None
    return bool(
        vec >= DIAGRAM_MIN_LONG_VEC
        or share >= DIAGRAM_MIN_IMG_AREA_SHARE
        or (entry.get("images") or 0) >= FACSIMILE_MIN_IMAGES
    )


def _has_drawing(entry: Dict[str, Any]) -> bool:
    return (entry.get("n_long_vec") or 0) >= DIAGRAM_MIN_LONG_VEC


def _fit_to_budget(
    pages: List[Dict[str, Any]]
) -> Tuple[List[Dict[str, Any]], List[int], int]:
    """Split pages into what fits in one answer and what does not.

    Stops at the first page that would overflow rather than skipping it: filling
    the remaining room with whatever comes next leaves a hole in the middle of
    the range and a continue hint pointing at a page already returned — the run
    on the eighty-page document came back as pages 1-13 and 16, which is not a
    thing a reader can act on. The first page is always kept, however long it
    is, because an answer with no pages at all is worse than a long one.
    """
    kept: List[Dict[str, Any]] = []
    spent = 0
    for index, entry in enumerate(pages):
        text = entry.get("text") or ""
        if kept and spent + len(text) > MAX_TEXT_CHARS:
            return kept, [e["page"] for e in pages[index:]], spent
        spent += len(text)
        kept.append(entry)
    return kept, [], spent


#: U+FFFE and U+FFFF are permanently-reserved noncharacters — they must never appear in
#: interchanged text at all. pypdfium2 hands one back for every hyphen a PDF used to
#: break a word across lines, and until this ran the tool wrote them straight into the
#: markdown it saved: 239 of them in one 38-page paper, 66 in another, each one splitting
#: a word so that no search will ever find it again. `admissible` — a term that paper's
#: own summary leans on — appeared four times instead of five for exactly this reason.
_NONCHARACTERS = {ord("￾"): None, ord("￿"): None}


def _clean_text_layer(text: str) -> str:
    """Drop the noncharacters, which rejoins the word they were splitting.

    Deleting is the right repair four times out of five and no better rule was found.
    Measured over 301 real joints, by comparing against the same two papers pulled
    through arXiv's HTML: 250 were syllable breaks, where deleting restores the word
    (`solu|tions`, `ad|missible`), and 51 were genuine hyphens in a compound, where the
    honest repair would have been to keep one (`task|oriented`, `human|centered`). A
    "both halves are real words" heuristic was tried against the same 301 and scored
    17.6% against plain deletion's 83.1% — in a paper of this length nearly every
    fragment is also a word somewhere. So the compound loses its hyphen, and that is a
    known, measured cost: `taskoriented` is still wrong, but it is at least text.
    """
    return text.translate(_NONCHARACTERS)


def _thin_facsimile_reason(entry: Dict[str, Any]) -> Optional[str]:
    """Which disjunct of the escalation signal fired for a thin text-route page.

    "images", "image area" or "long vectors"; None when the page is not thin or
    no disjunct fired. A None measurement (unmeasured, or a DjVu page that has no
    vector or area at all) never satisfies its disjunct.
    """
    chars = entry.get("chars") or 0
    if not (entry.get("route") == "text" and 0 < chars < THIN_TEXT_CHARS):
        return None
    images = entry.get("images")
    share = entry.get("img_area_share")
    vec = entry.get("n_long_vec")
    if images is not None and images >= FACSIMILE_MIN_IMAGES:
        return "images"
    if share is not None and share >= DIAGRAM_MIN_IMG_AREA_SHARE:
        return "image area"
    if vec is not None and vec >= DIAGRAM_MIN_LONG_VEC:
        return "long vectors"
    return None


def _is_thin_facsimile(entry: Dict[str, Any]) -> bool:
    """Did the text route return a running header where a page was?

    Such a page comes back looking like a success — route `text`, a count above
    zero — with the page itself unread.
    """
    return _thin_facsimile_reason(entry) is not None


def _thin_facsimile_note(entry: Dict[str, Any], unit: str) -> Optional[str]:
    """The sentence for such a page, or None if it is not one.

    `unit` is what was counted: a PDF page carries image objects, a DjVu page
    raster chunks. The sentence names the disjunct that fired.
    """
    reason = _thin_facsimile_reason(entry)
    if reason is None:
        return None
    if reason == "images":
        beside = f"{entry['images']} {unit}s"
    elif reason == "image area":
        beside = f"images covering {round(entry['img_area_share'] * 100)}% of the page"
    else:
        beside = f"{entry['n_long_vec']} long vector lines"
    return (
        f"page {entry['page']} has only {entry['chars']} characters of text layer "
        f"beside {beside} — likely a scan or facsimile with a "
        f"header-only layer; the layer was returned, the page itself was not read. "
        f"mode='vision' reads it."
    )


def _read_page(doc, number: int) -> Dict[str, Any]:
    """One page, and never an exception: a broken page is a marked page.

    A malformed page in the middle of a range must not take the pages around
    it with it — the caller asked for a range, and returning nothing because
    page 3 is damaged loses pages 2 and 4 for no reason.
    """
    entry: Dict[str, Any] = {"page": number, "route": "text"}
    try:
        page = doc[number - 1]
        textpage = page.get_textpage()
        raw = textpage.get_text_range() or ""
        inv = _page_inventory(page)
        fonts, images = inv["fonts"], inv["images"]
        char_fonts = _char_fonts(textpage)
        # The detector reads the untouched string on purpose: attribution is per index
        # against pdfium's own character list, so cleaning first shifts every index past
        # the first repair and the check answers `attribution_mismatch` for the whole
        # page. Repair after it has looked.
        detector, suspect, suspect_fonts = _suspect_characters(raw, char_fonts)
        text = _clean_text_layer(raw)

        entry.update(
            chars=len(text),
            images=images,
            n_long_vec=inv["n_long_vec"],
            img_area_share=inv["img_area_share"],
            fonts=sorted(fonts)[:12],
            suspect_chars=suspect if detector == "ran" else None,
            suspect_fonts=suspect_fonts,
            detector=detector,
            text=text,
        )
        if not text.strip():
            entry["route"] = "no_text_layer"
            if images is None:
                tail = "; and this page's objects could not be counted, so whether it carries an image is unknown"
            elif images:
                tail = f"; it carries {images} image object(s), so it is a scan and needs an eye"
            elif _has_drawing(entry):
                tail = (
                    f"; it carries {entry['n_long_vec']} long vector segment(s) and no "
                    "image, so it is a drawing and needs an eye"
                )
            elif inv["n_long_vec"] is None and images == 0:
                tail = "; and its drawings could not be counted, so whether it is blank is unknown"
            else:
                tail = "; and no image either — the page is genuinely blank"
            entry["note"] = "no text layer on this page" + tail
        elif detector == "attribution_mismatch":
            entry["note"] = (
                "the mathematics check did not run on this page: pdfium counted "
                f"{len(char_fonts or [])} characters where the text carries {len(text)}, "
                "so per-character font attribution could not be trusted. Unreliable "
                "formulas here would not have been flagged"
            )
        elif suspect:
            entry["note"] = (
                f"{suspect} characters came out of {', '.join(suspect_fonts)}, whose "
                f"glyphs have no Latin meaning — the formulas on this page are unreliable "
                f"and are returned as extracted, unrepaired"
            )

        entry["diagram"] = _is_diagram(entry)
        facsimile = _thin_facsimile_note(entry, "image object")
        if facsimile:
            entry["note"] = (
                f"{entry['note']}; {facsimile}" if entry.get("note") else facsimile
            )
    except Exception as exc:
        entry.update(route="failed", error=f"{type(exc).__name__}: {exc}")
    return entry


# --------------------------------------------------------------------- DjVu
#
# DjVu has no reader in this process: DjVuLibre is a set of command-line
# binaries, and the three used here do one job each. They run as subprocesses
# from a worker thread (`read_document` hands them to `asyncio.to_thread`, so
# the event loop never waits on one), one call per page, each bounded by
# DJVU_CALL_SECONDS.

DJVU_SUFFIXES = (".djvu", ".djv")
DJVU_TOOLS = ("djvutxt", "ddjvu", "djvused")
DJVU_CALL_SECONDS = 30
DJVULIBRE_DIR_ENV = "DPC_DJVULIBRE_DIR"
# Where the Windows installer puts them. It does not touch PATH, so without
# this list a Windows node with DjVuLibre installed reports it missing.
WINDOWS_DJVULIBRE_DIRS = (
    Path(r"C:\Program Files (x86)\DjVuLibre"),
    Path(r"C:\Program Files\DjVuLibre"),
)
# The chunk ids that carry a page's raster data. Their presence is what makes
# "this page is a scan" a reading rather than an assumption about the format.
DJVU_RASTER_CHUNKS = frozenset(
    {"Sjbz", "BG44", "FG44", "BGjp", "FGjp", "BG2k", "FG2k", "FGbz"}
)
# `INFO [10]  DjVu 2808x4386, v25, 600 dpi, gamma=2.2`
_DJVU_INFO = re.compile(r"DjVu\s+(\d+)x(\d+).*?(\d+)\s+dpi")

DJVULIBRE_MISSING = (
    "⚠️ DjVu reading needs DjVuLibre, and djvutxt/ddjvu/djvused were not all "
    "found — not on PATH, not in the Windows install directory, and not under "
    f"${DJVULIBRE_DIR_ENV}. Install it: `winget install DjVuLibre.DjView` on "
    "Windows (the installer ships the command-line tools beside the viewer but "
    f"leaves PATH alone — set {DJVULIBRE_DIR_ENV} to the install directory if "
    "this message comes back), `apt install djvulibre-bin` on Debian or Ubuntu, "
    "`brew install djvulibre` on macOS. PDF reading is unaffected: it goes "
    "through pypdfium2 and needs none of this."
)


def _binary_in(name: str, directories: Tuple[Path, ...]) -> Optional[str]:
    """The first of these directories holding this binary, or None."""
    for directory in directories:
        for candidate in (directory / f"{name}.exe", directory / name):
            if candidate.is_file():
                return str(candidate)
    return None


def _djvulibre() -> Optional[Dict[str, str]]:
    """Absolute paths to the three binaries, or None if any one is missing.

    The settings directory wins over PATH: that is how a machine carrying an
    old djvulibre on PATH and a newer one installed elsewhere says which it
    means. All three or nothing — a half-installed DjVuLibre that counts pages
    but cannot render one would fail in the middle of a page range instead of
    at the door with an install line.
    """
    override = os.environ.get(DJVULIBRE_DIR_ENV)
    settings_dir: Tuple[Path, ...] = (Path(override),) if override else ()

    found: Dict[str, str] = {}
    for name in DJVU_TOOLS:
        path = (
            _binary_in(name, settings_dir)
            or shutil.which(name)
            or _binary_in(name, WINDOWS_DJVULIBRE_DIRS)
        )
        if not path:
            log.debug("DjVuLibre incomplete: %s not found", name)
            return None
        found[name] = path
    return found


def _run_djvu(binary: str, args: List[str]) -> Tuple[int, str, str]:
    """One bounded call, through `run_supervised`. Returns (rc, stdout, stderr).

    A negative rc is this function's own failure — the binary did not start,
    timed out, or was killed for exceeding the memory ceiling — with the
    reason in stderr. `run_supervised`'s universal-newline translation drops
    a `\\r` a raw-byte decode would have kept; `_djvu_page_count` and
    `_djvu_page_shape` do not count `\\r`, so only a page's `chars` moves.
    """
    # No creationflags of its own any more: run_supervised gives every child a
    # hidden console of its own on Windows (CREATE_NO_WINDOW), which is what
    # this call used to ask for by hand.
    try:
        run = run_supervised(
            [binary, *args],
            launcher="read_document",
            timeout=DJVU_CALL_SECONDS,
        )
    except OSError as exc:
        return -1, "", f"{Path(binary).name} could not be run: {type(exc).__name__}: {exc}"

    if run.exceeded_mb:
        return -1, "", (
            f"{Path(binary).name} hit the DPC memory ceiling "
            f"({run.ceiling_mb} MB): it and everything it started reached {run.exceeded_mb} MB "
            f"- {run.killed}. {CEILING_HINT}."
        )
    if run.timed_out:
        return -1, "", (
            f"{Path(binary).name} did not finish within {DJVU_CALL_SECONDS} s"
            f" - {run.killed}. {captured_sizes(run)}"
        )
    return run.returncode, run.stdout, run.stderr


# ------------------------------------------- an ASCII path, on Windows only
#
# Tested live 2026-09-22 and recorded as R1a in
# `docs/decisions/043-one-reader-now-the-module-in-dpc-messenger-later.md`:
# DjVuLibre 3.5.29 on Windows opens no path with a non-ASCII component.
# djvused crashes (exit 3221226505, `***` on stdout), djvutxt answers "Cannot
# create djvu context", and even an ASCII-named file inside a Cyrillic
# directory fails with "Failed to open 'ascii.djvu': Invalid argument" — the
# same file under an all-ASCII path reads. 356 of the 374 DjVu files in the
# owner's library sit under such a path. Linux and macOS open them today, so
# nothing below runs there: the staging is the repair for one platform's
# defect, not a step in reading a document.
#
# The repair is to hand the binaries a hard link under an ASCII name. The
# source is never touched, a link costs no disk, and nothing the caller sees
# changes — the answer's `path`, the digest that keys the vision cache and
# every sentence in the warnings stay the path that was asked for.
ASCII_TMP_ENV = "DPC_ASCII_TMP"

DJVU_NO_ASCII_STAGING = (
    "⚠️ DjVuLibre on Windows cannot open a file whose path holds a non-ASCII "
    "character — tested 2026-09-22 on 3.5.29: a Cyrillic directory or filename "
    "crashes djvused, and even an ASCII name inside one fails with 'Invalid "
    "argument'. Such a file is therefore read through an ASCII-named hard link, "
    "and no directory with an all-ASCII path was found to put one in: neither "
    f"${ASCII_TMP_ENV}, nor the system temp directory, nor ~/.dpc/tmp. Set "
    f"{ASCII_TMP_ENV} to a directory whose whole path is ASCII — for example "
    f"`set {ASCII_TMP_ENV}=C:\\dpc-tmp` — and read the file again. PDF reading "
    "is unaffected: it goes through pypdfium2 in this process, which opens "
    "these paths."
)


def _ascii_staging_root() -> Optional[Path]:
    """A directory whose whole path is ASCII, to put the link in, or None.

    The setting wins over the system temp directory for the same reason
    $DPC_DJVULIBRE_DIR wins over PATH: a machine whose TEMP sits under a
    non-ASCII user name needs a way to say where instead, and `~/.dpc/tmp` is
    no better when the profile itself carries the non-ASCII component.
    """
    from dpc_protocol.paths import dpc_home
    override = os.environ.get(ASCII_TMP_ENV)
    candidates: List[Path] = [Path(override)] if override else []
    candidates += [Path(tempfile.gettempdir()), dpc_home() / "tmp"]
    for candidate in candidates:
        if not str(candidate).isascii():
            continue
        try:
            candidate.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            log.debug("ASCII staging directory %s is unusable: %s", candidate, exc)
            continue
        return candidate
    return None


def _stage_ascii_path(
    source: Path, digest: str
) -> Tuple[Optional[Path], Optional[Path], Optional[str]]:
    """(the path to hand the binaries, what to remove afterwards, a refusal).

    Off everywhere but Windows, and on Windows off for a path that is already
    ASCII: both return `source` itself with nothing to remove, so the reading
    on Linux and macOS is byte for byte what it was.

    The staged name is the document's own digest, so the same content stages
    one link however it was reached, and a link left behind by a call that
    died is the same bytes the next call would have made — it is reused rather
    than replaced, and not removed by the call that did not make it.
    """
    if sys.platform != "win32" or str(source).isascii():
        return source, None, None

    root = _ascii_staging_root()
    if root is None:
        return None, None, DJVU_NO_ASCII_STAGING

    folder = root / f"dpc-djvu-{os.getpid()}"
    staged = folder / f"{digest[:16]}{source.suffix.lower()}"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        if staged.exists():
            return staged, None, None
        os.link(source, staged)
        return staged, staged, None
    except FileExistsError:
        return staged, None, None
    except OSError as exc:
        # A different volume, a filesystem with no links, or a permission that
        # allows reading and not linking. A copy is slower and still correct.
        log.debug("hard link %s -> %s failed (%s); copying instead", staged, source, exc)
    try:
        shutil.copy2(source, staged)
        return staged, staged, None
    except OSError as exc:
        return None, None, (
            f"⚠️ '{source.name}' sits under a non-ASCII path, which DjVuLibre on "
            f"Windows cannot open, and the ASCII copy it is read through could not "
            f"be made in {folder}: {type(exc).__name__}: {exc}. Set {ASCII_TMP_ENV} "
            f"to a writable directory whose whole path is ASCII and read the file "
            f"again."
        )


def _unstage_ascii_path(staged: Optional[Path]) -> None:
    """Remove the link this call made, and the folder if it was the last one.

    Never the source: `staged` is None unless this call created a file of its
    own under the staging folder.
    """
    if staged is None:
        return
    try:
        staged.unlink()
    except OSError as exc:
        log.debug("staged file %s could not be removed: %s", staged, exc)
        return
    try:
        staged.parent.rmdir()
    except OSError:
        pass  # another read in this process is still using it


def _first_line(text: str, fallback: str) -> str:
    for line in text.splitlines():
        if line.strip():
            return line.strip()
    return fallback


def _djvu_page_count(tools: Dict[str, str], source: Path) -> Tuple[Optional[int], str]:
    """How many pages, or (None, why not)."""
    rc, out, err = _run_djvu(tools["djvused"], [str(source), "-e", "n"])
    if rc != 0:
        return None, _first_line(err, f"djvused exited {rc}")
    try:
        return int(out.strip().split()[0]), ""
    except (IndexError, ValueError):
        return None, f"djvused answered {out.strip()[:80]!r} where a page count was expected"


def _djvu_page_shape(tools: Dict[str, str], source: Path, number: int) -> Dict[str, Any]:
    """Pixel size, the page's own dpi, and how many raster chunks it carries.

    An `error` key instead means nothing here was read, which the callers turn
    into None rather than zero — a page reported as carrying no image, when in
    truth nobody could look, is how "there is no figure here" gets said about a
    figure.
    """
    rc, out, err = _run_djvu(
        tools["djvused"], [str(source), "-e", f"select {number}; dump"]
    )
    if rc != 0 or not out.strip():
        return {"error": _first_line(err, f"djvused could not describe page {number}")}
    shape: Dict[str, Any] = {
        "images": sum(
            1
            for line in out.splitlines()
            if line.split()[:1] and line.split()[0] in DJVU_RASTER_CHUNKS
        )
    }
    info = _DJVU_INFO.search(out)
    if info:
        shape.update(
            width=int(info.group(1)),
            height=int(info.group(2)),
            dpi=int(info.group(3)),
        )
    return shape


def _read_djvu_page(tools: Dict[str, str], source: Path, number: int) -> Dict[str, Any]:
    """One DjVu page in the same shape `_read_page` returns for a PDF one.

    `detector` is "no_font_information" rather than "unavailable": the PDF
    value means this pdfium build could not attribute characters, and a reader
    acting on it would go looking for a better build. A DjVu text layer has no
    font information to attribute, on any machine.
    """
    entry: Dict[str, Any] = {"page": number, "route": "text"}
    try:
        rc, out, err = _run_djvu(tools["djvutxt"], [f"--page={number}", str(source)])
        if rc != 0:
            entry.update(route="failed", error=_first_line(err, f"djvutxt exited {rc}"))
            return entry

        shape = _djvu_page_shape(tools, source, number)
        images = None if "error" in shape else shape["images"]
        text = _clean_text_layer(out)
        entry.update(
            chars=len(text),
            images=images,
            n_long_vec=None,
            img_area_share=None,
            diagram=None,
            fonts=[],
            suspect_chars=None,
            suspect_fonts=[],
            detector="no_font_information",
            text=text,
        )

        notes: List[str] = []
        if err.strip():
            notes.append(f"djvutxt wrote to stderr on page {number}: {_first_line(err, '')}")
        if not text.strip():
            entry["route"] = "no_text_layer"
            if images is None:
                tail = (
                    "; and this page's structure could not be read, so whether it "
                    f"carries a scan is unknown: {shape['error']}"
                )
            elif images:
                tail = (
                    f"; it carries {images} raster chunk(s), so it is a scan and "
                    "needs an eye"
                )
            else:
                tail = "; and no raster data either — the page is genuinely blank"
            notes.append("no text layer on this page" + tail)
        facsimile = _thin_facsimile_note(entry, "raster chunk")
        if facsimile:
            notes.append(facsimile)
        if notes:
            entry["note"] = "; ".join(notes)
    except Exception as exc:
        entry.update(route="failed", error=f"{type(exc).__name__}: {exc}")
    return entry


def _fit_render_dpi(
    number: int, megapixels: float, dpi: int
) -> Tuple[int, Optional[str], Optional[str]]:
    """(dpi to render at, note about a reduction, refusal) for a page of this size.

    A page over the limit is rendered at the largest dpi that fits rather than
    refused: archive facsimiles carry real oversized sheets (folded maps and
    tables, 41-52 MP at 150 dpi) that are worth reading at a lower resolution.
    Only a page that would need less than MIN_FIT_RENDER_DPI is refused.
    """
    if megapixels <= MAX_RENDER_MEGAPIXELS:
        return dpi, None, None
    fit = int(dpi * math.sqrt(MAX_RENDER_MEGAPIXELS / megapixels))
    if fit < MIN_FIT_RENDER_DPI:
        return dpi, None, (
            f"page {number} would render to {megapixels:.0f} megapixels at "
            f"{dpi} dpi, over the {MAX_RENDER_MEGAPIXELS} limit; not rendered"
        )
    return fit, (
        f"rendered at {fit} dpi instead of {dpi} to stay under the "
        f"{MAX_RENDER_MEGAPIXELS}-megapixel limit"
    ), None


def _render_djvu_page(
    tools: Dict[str, str], source: Path, number: int, dpi: int
) -> Tuple[Optional[bytes], Optional[str], Optional[str], Optional[str]]:
    """A DjVu page as (PNG bytes, media type, error, note), the bytes None on error.

    The note says when the page was rendered below the requested dpi.

    ddjvu's -scale is a dpi against the page's own resolution, so the size is
    known before anything is allocated — the same guard the PDF route applies
    to a MediaBox.
    """
    shape = _djvu_page_shape(tools, source, number)
    if "error" in shape:
        return None, None, (
            f"page {number} could not be measured before rendering: {shape['error']}"
        ), None
    width, height, own_dpi = shape.get("width"), shape.get("height"), shape.get("dpi")
    render_note = None
    if width and height and own_dpi:
        scale = dpi / own_dpi
        megapixels = (width * scale) * (height * scale) / 1_000_000
        dpi, render_note, refusal = _fit_render_dpi(number, megapixels, dpi)
        if refusal:
            return None, None, refusal, None

    with tempfile.TemporaryDirectory(prefix="dpc-djvu-") as folder:
        target = Path(folder) / f"page-{number}.pnm"
        rc, _, err = _run_djvu(
            tools["ddjvu"],
            [
                "-format=pnm",
                f"-page={number}",
                f"-scale={dpi}",
                str(source),
                str(target),
            ],
        )
        if rc != 0 or not target.exists() or target.stat().st_size == 0:
            return None, None, (
                f"page {number} could not be rendered: "
                f"{_first_line(err, f'ddjvu exited {rc} and wrote nothing')}"
            ), None
        raw = target.read_bytes()

    # Pillow is a core dependency of this package, not an extra; if it is gone
    # the environment is broken, and the honest answer is that the page cannot
    # be handed to a model rather than a PNM labelled as something else.
    try:
        import io

        from PIL import Image
    except ImportError:
        return None, None, (
            f"page {number} was rendered by ddjvu, but Pillow is missing from this "
            f"environment, so the PNM cannot be turned into a PNG. The vision route "
            f"sends the bytes with their media type attached, and no provider here "
            f"accepts image/x-portable-anymap or image/tiff — labelling one as PNG "
            f"would be a lie. Pillow is a required dependency: `uv sync --all-extras` "
            f"in dpc-client/core restores it."
        ), None
    try:
        with Image.open(io.BytesIO(raw)) as image:
            buffer = io.BytesIO()
            image.save(buffer, format="PNG")
        return buffer.getvalue(), "image/png", None, render_note
    except Exception as exc:
        return None, None, (
            f"page {number} rendered but the PNM could not be converted to PNG: "
            f"{type(exc).__name__}: {exc}"
        ), None


def _cache_path(
    ctx: ToolContext, digest: str, page: int, model: str, dpi: int,
    pixel_limit: Optional[int] = None,
) -> Path:
    """Where a page already read by the model is kept.

    Keyed by the file's own hash rather than its name, so the same document
    read from two places is read once, and by model, dpi, prompt version and
    the model's pixel limit, because changing any of those changes the answer.
    An unknown limit adds nothing to the key, so entries written before the
    limit existed still hold.
    """
    from dpc_protocol.paths import dpc_home
    root = getattr(ctx, "agent_root", None) or dpc_home()
    folder = Path(root) / "state" / "doc_cache"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = f"{digest[:16]}-p{page}-{model}-{dpi}-v{VISION_PROMPT_VERSION}"
    if pixel_limit:
        stamp += f"-px{pixel_limit}"
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in stamp)
    return folder / f"{safe}.json"


def _render_page(
    doc, number: int, dpi: int
) -> Tuple[Optional[bytes], Optional[str], Optional[str], Optional[str]]:
    """A PDF page as (PNG bytes, media type, error, note); bytes None on error.

    The size is asked for before anything is allocated: a page's MediaBox is
    whatever the document says it is, and a hostile one asks for a bitmap the
    size of the machine's memory. 40 megapixels is far above any real page —
    A4 at 150 dpi is 2.2 — and far below anything that hurts. A page over it is
    rendered at the largest dpi that fits (the note says so) and refused only
    when that would be under MIN_FIT_RENDER_DPI.
    """
    try:
        page = doc[number - 1]
        width_pt, height_pt = page.get_size()
        megapixels = (width_pt * dpi / 72) * (height_pt * dpi / 72) / 1_000_000
        dpi, render_note, refusal = _fit_render_dpi(number, megapixels, dpi)
        if refusal:
            return None, None, refusal, None
        import io

        image = page.render(scale=dpi / 72).to_pil()
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        return buffer.getvalue(), "image/png", None, render_note
    except Exception as exc:
        return None, None, (
            f"page {number} could not be rendered: {type(exc).__name__}: {exc}"
        ), None


def _vision_failed(
    entry: Dict[str, Any], had_layer: bool, reason: str, error: str, note: str
) -> None:
    """Mark a page the model was asked to read and did not.

    A page that had no text layer is now `route="vision_failed"`: left as
    `no_text_layer` it read exactly like a blank page, and a driver routing on
    the page record alone could not tell "nothing there" from "the eye failed".
    A page that *did* have a layer (mode='vision' on a text page) keeps
    `route="text"` -- its own characters are still in `text` and still good --
    and carries the failure as `vision_error` / `vision_reason` instead.
    """
    entry["note"] = note
    if had_layer:
        entry["vision_error"] = error
        entry["vision_reason"] = reason
    else:
        entry["route"] = "vision_failed"
        entry["reason"] = reason
        entry["error"] = error


def _pixel_limit_for(llm: Any, model: Optional[str]) -> Optional[int]:
    """The pixel limit of the model a page picture goes to, or None when unknown.

    The page picture reaches the provider through `LLMManager.query`, which
    normalises it to this limit; the allocator guard `MAX_RENDER_MEGAPIXELS` is
    a different number and stays in the renderers."""
    ask = getattr(llm, "image_pixel_limit_for", None)
    try:
        value = ask(model) if callable(ask) else None
    except Exception:
        return None
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _turn_stopped(ctx: ToolContext) -> bool:
    """Whether the user pressed Stop/Kill on this turn or Stop took the hold out of line."""
    hold = current_card_hold()
    if hold is not None and hold.taken_out:
        return True
    for name in ("turn_stop_event", "turn_kill_event"):
        event = getattr(ctx, name, None)
        try:
            if event is not None and event.is_set():
                return True
        except Exception:
            continue
    return False


def _mark_stopped_vision_pages(stopped_pages: List[Dict[str, Any]], notes: List[str]) -> None:
    for p in stopped_pages:
        if p["route"] == "no_text_layer":
            p["route"] = "vision_refused"
        p["reason"] = "stopped_by_user"
    nums = [p["page"] for p in stopped_pages]
    notes.append(f"Stopped by user — skipped remaining vision page(s) {nums}.")


def _load_cached_page(cache: Path) -> Optional[Any]:
    """The parsed cache entry, or None when there is none or it does not parse."""
    if not cache.exists():
        return None
    try:
        return json.loads(cache.read_text(encoding="utf-8"))
    except Exception as exc:
        log.debug("unreadable cache entry %s: %s", cache, exc)
        return None


def _store_cached_page(cache: Path, record: Dict[str, Any], number: int, digest: str) -> None:
    try:
        cache.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    except Exception as exc:
        log.debug("could not cache page %s of %s: %s", number, digest[:8], exc)


def _base64_ascii(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


async def _read_page_with_vision(
    ctx: ToolContext,
    render: Callable[[int, int], Tuple[Optional[bytes], Optional[str], Optional[str], Optional[str]]],
    entry: Dict[str, Any],
    digest: str,
    model: Optional[str],
    dpi: int,
    requested: bool = False,
    off_loop: Callable[..., Awaitable[Any]] = asyncio.to_thread,
) -> None:
    """Fill a page's text in by looking at it. Mutates `entry` in place.

    `render` hands back image bytes, their media type, an error and an optional
    note (a reduced dpi), or the reason there are no bytes. What produced them —
    pdfium here, ddjvu in a subprocess — is the caller's business; from here a
    page is a picture with a type on it. It is blocking work, so it runs through
    `off_loop` (a worker thread; PDFium's own for a PDF), and the cache read and
    write and the picture's base64 run in a worker thread for the same reason.

    `requested` says the caller asked for the model (mode='vision') rather than
    the page proving it has no text, which is what the note has to distinguish:
    a page that did have a layer was transcribed *instead of* being read.
    """
    number = entry["page"]
    # Read before anything overwrites them: after the model answers, `chars` is
    # the length of the transcription and `route` is "vision".
    had_layer = entry.get("route") == "text"
    layer_chars = entry.get("chars") or 0
    alias = model or "default"
    llm = getattr(getattr(ctx, "dpc_service", None), "llm_manager", None)
    pixel_limit = _pixel_limit_for(llm, model)
    cache = await asyncio.to_thread(_cache_path, ctx, digest, number, alias, dpi, pixel_limit)
    cached = await asyncio.to_thread(_load_cached_page, cache)
    if cached is not None:
        try:
            note = f"page {number} was read by a vision model earlier and is served from cache"
            if cached.get("render_note"):
                # the reduced dpi is a fact about the bitmap the model saw, so it travels
                note = f"{note}; {cached['render_note']}"
            if cached.get("image_notes"):
                note = f"{note}; {'; '.join(cached['image_notes'])}"
            entry.update(
                route="vision", text=cached["text"], chars=len(cached["text"]),
                model=cached.get("model"), cached=True, seconds=0.0, note=note,
            )
            return
        except Exception as exc:
            log.debug("unreadable cache entry %s: %s", cache, exc)

    if llm is None:
        msg = f"page {number} needs an eye and no model is reachable from here"
        _vision_failed(entry, had_layer, "no_model_reachable", msg, msg)
        return

    image, mime, problem, render_note = await off_loop(render, number, dpi)
    if image is None:
        _vision_failed(
            entry, had_layer, "render_failed", problem or "the page could not be rendered", problem
        )
        return
    image_b64 = await asyncio.to_thread(_base64_ascii, image)

    started = time.perf_counter()
    try:
        meta = await llm.query(
            prompt=VISION_PROMPT,
            provider_alias=model,  # None → the configured vision provider
            images=[{
                "base64": image_b64,
                "mime_type": mime or "image/png",
            }],
            return_metadata=True,
            # A copy has no business being creative. The alias this runs through
            # carries whatever temperature its owner chose for describing
            # pictures — 0.7 on this machine — and that is the wrong setting for
            # transcribing one. Per-call wins over the alias: kwargs reach
            # `_build_options` through `LLMManager.query`.
            temperature=VISION_TEMPERATURE,
        )
    except Exception as exc:
        msg = f"page {number}: the vision model failed — {type(exc).__name__}: {exc}"
        _vision_failed(entry, had_layer, "model_raised", f"{type(exc).__name__}: {exc}", msg)
        entry["seconds"] = round(time.perf_counter() - started, 1)
        return
    seconds = round(time.perf_counter() - started, 1)

    text = (meta.get("response", "") if isinstance(meta, dict) else str(meta)) or ""
    used = (meta.get("model") if isinstance(meta, dict) else None) or alias
    if not text.strip():
        # The provider stopped substituting reasoning for an empty answer, so an
        # empty answer is what it is: the page was not read, and saying so is the
        # whole point of the exercise.
        entry.update(seconds=seconds, model=used)
        msg = (
            f"page {number}: the vision model returned nothing after {seconds} s — "
            f"the page is unread, not empty"
        )
        _vision_failed(entry, had_layer, "model_returned_empty", msg, msg)
        return

    if had_layer:
        why = "on request (mode='vision')" if requested else "by the auto route"
        note = (
            f"page {number} was transcribed by a vision model {why} in {seconds} s; "
            f"its own text layer holds {layer_chars} characters and was not used — "
            f"a transcription, not the document's own characters"
        )
    else:
        note = (
            f"page {number} has no text layer and was transcribed by a vision model "
            f"in {seconds} s — a transcription, not the document's own characters"
        )
    if render_note:
        note = f"{note}; {render_note}"
    image_notes = [str(n) for n in (meta.get("image_notes") or [])] if isinstance(meta, dict) else []
    if image_notes:
        note = f"{note}; {'; '.join(image_notes)}"
    entry.update(
        route="vision", text=text, chars=len(text), model=used, cached=False,
        seconds=seconds, note=note,
    )
    await asyncio.to_thread(
        _store_cached_page,
        cache,
        {"text": text, "model": used, "seconds": seconds, "render_note": render_note,
         "image_notes": image_notes},
        number,
        digest,
    )


# ------------------------------------------------- off the event loop
#
# read_document is a coroutine, and the loop it runs on may be the service loop
# that every chat, P2P session and UI message shares. So everything here that
# waits on a disk, a subprocess or PDFium runs in a worker thread, and the
# coroutine itself only routes pages and awaits.
#
# PDFium is not thread-safe: two of its calls must never run at once, on any two
# documents (pypdfium2's "Incompatibility with Threading"). Every PDFium call
# this tool makes therefore goes through one worker thread, which serialises
# concurrent reads and keeps each document opened, used and closed on the
# thread that opened it.
_PDFIUM_THREAD = ThreadPoolExecutor(max_workers=1, thread_name_prefix="dpc-pdfium")

PDFIUM_MISSING = (
    "⚠️ PDF reading is not installed. It is an optional extra, because its "
    "wheel does not exist for every platform and the source build fetches "
    "PDFium over the network. Add it without disturbing anything else: "
    "`uv sync --extra pdf --inexact` in dpc-client/core. Leave `--inexact` "
    "out and uv makes the environment match the command exactly, which "
    "UNINSTALLS every extra the line does not name."
)


async def _on_pdfium_thread(fn: Callable[..., Any], *args: Any) -> Any:
    return await asyncio.get_running_loop().run_in_executor(_PDFIUM_THREAD, partial(fn, *args))


def _open_pdf(source: Path) -> Tuple[Any, Optional[int], Optional[str]]:
    """(document, page count, refusal); on the PDFium thread, import included."""
    try:
        import pypdfium2 as pdfium
    except ImportError:
        return None, None, PDFIUM_MISSING
    try:
        doc = pdfium.PdfDocument(source)
        total = len(doc)
    except Exception as exc:
        low = str(exc).lower()
        if "password" in low or "encrypt" in low:
            return None, None, (
                f"⚠️ '{source.name}' is encrypted and this reader has no password for it."
            )
        return None, None, f"⚠️ Could not open '{source.name}': {type(exc).__name__}: {exc}"
    return doc, total, None


def _close_pdf(doc: Any) -> None:
    """Close on the PDFium thread, so the garbage collector never does it from another."""
    try:
        doc.close()
    except Exception as exc:
        log.debug("closing a PDF document failed: %s", exc)


def _read_pages(read_one: Callable[[int], Dict[str, Any]], wanted: List[int]) -> List[Dict[str, Any]]:
    return [read_one(n) for n in wanted]


def _locate(ctx: ToolContext, path: str) -> Tuple[Optional[Path], Optional[str]]:
    """(the resolved source, a refusal)."""
    try:
        source = _resolve_file_path(ctx, path, require_write=False)
    except PermissionError as e:
        return None, f"⚠️ Access denied: {e}"
    if not source.exists():
        from .core import chat_file_hint
        return None, f"⚠️ File not found: {path}{chat_file_hint(path)}"
    if not source.is_file():
        return None, f"⚠️ Not a file: {path}"
    return source, None


def _save_pages(
    ctx: ToolContext,
    save_to: str,
    per_page: List[Dict[str, Any]],
    source: Path,
    wanted: List[int],
    total: int,
) -> Tuple[Optional[str], Optional[str]]:
    """Append the pages to `save_to`: (the path written, a warning)."""
    try:
        target = _resolve_file_path(ctx, save_to, require_write=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        body = NL2.join(
            (PAGE_HEADING.format(n=e['page']) + (e.get('text') or '')).rstrip()
            for e in per_page
        )
        header = FILE_HEADING.format(
            name=source.name, first=wanted[0], last=wanted[-1], total=total
        )
        existing = target.read_text(encoding='utf-8') if target.exists() else ''
        target.write_text(
            (existing + NL2 if existing else header) + body + NL,
            encoding='utf-8',
        )
        return str(target), None
    except PermissionError as exc:
        return None, f"could not write to '{save_to}': {exc}"
    except OSError as exc:
        return None, f"could not write to '{save_to}': {type(exc).__name__}: {exc}"


async def read_document(
    ctx: ToolContext,
    path: str,
    pages: Optional[str] = None,
    mode: str = "auto",
    max_vision_pages: int = DEFAULT_MAX_VISION_PAGES,
    vision_model: Optional[str] = None,
    save_to: Optional[str] = None,
) -> str:
    """
    Read the text of a PDF or a DjVu, page by page, and report what each page
    gave up.

    Args:
        ctx: Tool context
        path: Relative (sandbox) or absolute (firewall-checked) path to a .pdf,
            .djvu or .djv file
        pages: "3", "1-5", "2,7,9-12". Omitted reads the first 10. Twenty pages
            per call at most; call again for the rest.
        mode: "auto" sends only pages with no text layer to the vision model,
            "text" never does, "vision" sends every requested page.
        max_vision_pages: how many pages this call may spend on the model. Over
            it, nothing is spent and the answer says what it would have cost.
        vision_model: provider alias for the vision route. None uses the
            configured vision provider.
        save_to: write the pages to this file instead of returning them. The
            answer then carries the per-page metadata and the path, and the
            document never passes through the conversation — which is how a
            long one is read at all.

    Returns:
        JSON with per-page routes, character counts, image counts, the pages
        nothing could be read from (`unreadable_pages`: the pages routed
        no_text_layer, failed, vision_failed or vision_refused, so `blank_pages`,
        `failed_pages`, `vision_failed_pages`, and refused or unsent scans only
        when they have no text layer; a page with a text layer that vision was
        refused or not sent for keeps route text and is not in it), `not_sent_to_vision`, `math_check`, `inventory_check`, `diagram_pages`, the pages whose mathematics
        is unreliable,
        and `thin_layer_pages` — pages that returned a header-sized text layer
        beside several images, which the text route reports rather than reroutes.
        `pages_read` is the list of pages asked for; `pages_with_text` is how many
        of them came back with text (route text or vision, chars > 0), so 0 means
        an answer in which no page was read.
    """
    started = time.perf_counter()
    source, refusal = await asyncio.to_thread(_locate, ctx, path)
    if source is None:
        return refusal
    suffix = source.suffix.lower()
    if suffix not in (".pdf",) + DJVU_SUFFIXES:
        return (
            f"⚠️ read_document reads PDF and DjVu; '{source.suffix or 'no extension'}' "
            f"is not supported yet. Text and markdown already read correctly through "
            f"read_file."
        )

    # The digest identifies the document in the answer, keys the page cache and
    # names the ASCII link below, so it is taken before anything is opened. It
    # streams a megabyte at a time, so memory does not pay for a large file, and
    # it runs in a worker thread, so neither does the event loop this coroutine
    # is on — which may be the service's own.
    digest = await asyncio.to_thread(_file_digest, source)

    # Everything from here on is the read; `staged` is what the finally at the
    # end removes, and is None on every platform but Windows and for every
    # path that is already ASCII. `doc` is the open PDF, closed there too.
    staged: Optional[Path] = None
    doc: Any = None
    try:
        if suffix in DJVU_SUFFIXES:
            fmt = "djvu"
            off_loop: Callable[..., Awaitable[Any]] = asyncio.to_thread
            tools = await off_loop(_djvulibre)
            if tools is None:
                return DJVULIBRE_MISSING
            # The binaries get `handle`; every string the caller reads stays
            # `source`, which is the path that was asked for.
            handle, staged, refusal = await off_loop(_stage_ascii_path, source, digest)
            if handle is None:
                return refusal
            total, problem = await off_loop(_djvu_page_count, tools, handle)
            if total is None:
                return f"⚠️ Could not open '{source.name}': {problem}"
            read_one = partial(_read_djvu_page, tools, handle)
            render_one = partial(_render_djvu_page, tools, handle)
        else:
            fmt = "pdf"
            off_loop = _on_pdfium_thread
            doc, total, refusal = await off_loop(_open_pdf, source)
            if doc is None:
                return refusal
            read_one = partial(_read_page, doc)
            render_one = partial(_render_page, doc)

        wanted, notes = _parse_pages(pages, total)
        if not wanted:
            notes = notes or ["no readable page numbers in the range"]

        per_page = await off_loop(_read_pages, read_one, wanted)
        if fmt == "djvu":
            # Structural, not a prose accident: a DjVu text layer has no fonts, so
            # `pages_with_unreliable_math` is empty whatever the pages hold.
            math_check = "not_runnable:djvu"
        else:
            # Settled below from what each page's detector reported.
            math_check = "ran"
        if fmt == "djvu" and any(p["route"] == "text" for p in per_page):
            notes.append(
                "a DjVu text layer carries no font information, so the "
                "unreliable-mathematics check — which reads the font behind each "
                "character — did not run on these pages"
            )

        # The eye, and only where it was asked for or proved necessary. Deciding
        # this after every page has been inventoried — which costs about 5 ms a
        # page — is what lets the refusal below quote a real number instead of
        # discovering the cost halfway through spending it.
        if mode not in ("auto", "text", "vision"):
            notes.append(f"mode '{mode}' is not one of auto/text/vision; read as text only")
            mode = "text"
        not_sent: List[int] = []
        if mode == "vision":
            candidates = [p for p in per_page if p["route"] != "failed"]
        elif mode == "auto":
            # A scan (an image) or a drawing (long vectors, 0014's threshold) with
            # no text layer is a page nobody has read.
            candidates = [
                p for p in per_page
                if p["route"] == "no_text_layer" and (p.get("images") or _has_drawing(p))
            ]
            # Not sent, and said so on the page, so a driver can find it and force
            # it through mode='vision'. On a PDF a vector count that could not be
            # taken is as unknown as an image count that could not be taken.
            for p in per_page:
                if p["route"] == "no_text_layer" and not (p.get("images") or _has_drawing(p)):
                    if p.get("images") is None or (fmt == "pdf" and p.get("n_long_vec") is None):
                        p["reason"] = "inventory_unavailable"
                    elif p.get("n_long_vec"):
                        p["reason"] = "vectors_below_threshold"
                    else:
                        p["reason"] = "no_images_detected"
                    not_sent.append(p["page"])
        else:
            candidates = []

        refused_pages: List[int] = []
        if len(candidates) > max(0, max_vision_pages):
            refused_pages = [p["page"] for p in candidates]
            for p in candidates:
                # A page that has a layer keeps its route: its text is still good.
                if p["route"] == "no_text_layer":
                    p["route"] = "vision_refused"
                p["reason"] = "over_max_vision_pages"
            notes.append(
                f"{len(candidates)} pages were put to the vision model and this call allows "
                f"{max_vision_pages}: pages {refused_pages} were not looked at. That would "
                f"take roughly {len(candidates) * VISION_SECONDS_PER_PAGE} s on a GPU shared "
                f"with everything else here. Call again with a narrower range, or raise "
                f"max_vision_pages deliberately."
            )
        elif candidates:
            total_vis = len(candidates)
            emit = getattr(ctx, "emit_progress", None)
            with a_card_borrow(), waiting_for_the_card_at_most(_TOOL_TIMEOUT_S, "the tool's own timeout"):
                for idx, entry in enumerate(candidates, 1):
                    if _turn_stopped(ctx):
                        _mark_stopped_vision_pages(candidates[idx - 1:], notes)
                        break
                    if callable(emit):
                        emit(f"Reading page {entry['page']} with vision ({idx}/{total_vis})...")
                    await _read_page_with_vision(
                        ctx, render_one, entry, digest, vision_model, VISION_DPI,
                        requested=(mode == "vision"), off_loop=off_loop,
                    )
                    if idx < total_vis and _turn_stopped(ctx):
                        _mark_stopped_vision_pages(candidates[idx:], notes)
                        break

        # `unreadable_pages` is the union of the pages whose route ended without a
        # text of their own: no_text_layer (blank, or a scan/drawing not sent),
        # failed, vision_failed and vision_refused. A page that HAD a text layer and
        # was refused vision or not sent keeps route "text", so it is not in it. The
        # split lists below say which; route on those.
        unreadable = [
            p["page"] for p in per_page
            if p["route"] in ("no_text_layer", "failed", "vision_failed", "vision_refused")
        ]
        # Genuinely empty by the page's own inventory: no text, and zero images.
        blank_pages = [
            p["page"] for p in per_page
            if p["route"] == "no_text_layer" and p.get("images") == 0 and not p.get("n_long_vec")
            and (fmt == "djvu" or p.get("n_long_vec") == 0)
        ]
        failed_pages = [
            {"page": p["page"], "error": p.get("error")} for p in per_page if p["route"] == "failed"
        ]
        vision_failed_pages = [
            {"page": p["page"], "reason": p.get("reason"), "error": p.get("error")}
            for p in per_page if p["route"] == "vision_failed"
        ]
        # Only pages still on the text route: a page the model has since read is
        # a transcription, and its suspect_chars describe a layer nobody used.
        wants_eye = [
            p["page"] for p in per_page if p.get("suspect_chars") and p["route"] == "text"
        ]
        if fmt == "pdf" and not any(p.get("detector") == "ran" for p in per_page):
            math_check = "not_runnable:no_font_attribution"
        figures_unseen = [
            {"page": p["page"], "images": p["images"]}
            for p in per_page
            if p.get("images") and p["route"] == "text"
        ]
        # 0014's diagram signal on pages that kept their text layer, from the same
        # inventory. Only meaningful where `inventory_check` is "ran".
        diagram_pages = [
            {
                "page": p["page"],
                "images": p["images"],
                "n_long_vec": p["n_long_vec"],
                "img_area_share": p["img_area_share"],
            }
            for p in per_page
            if p.get("diagram") and p["route"] == "text"
        ]
        if fmt == "djvu":
            inventory_check = "not_runnable:djvu"
        elif any(p.get("n_long_vec") is not None for p in per_page):
            inventory_check = "ran"
        else:
            inventory_check = "not_runnable:inventory_unavailable"
        # A field rather than a sentence, so a pipeline routes on it without
        # reading prose. Computed after the vision pass: a page the model has since
        # read is no longer a layer standing in for a page.
        thin_layer = [p["page"] for p in per_page if _is_thin_facsimile(p)]

        warnings = list(notes)
        warnings.extend(p["note"] for p in per_page if p.get("note"))
        if any(p.get("detector") == "unavailable" for p in per_page):
            warnings.append(
                "per-character font attribution was unavailable on this build, so the "
                "unreliable-mathematics check did not run"
            )

        # Written out instead of returned: the pages go to a file, the answer keeps
        # the metadata. A tool result is capped at 15 000 characters, so an eighty
        # page document cannot be read into a conversation however many calls it is
        # split into — it has to land somewhere and be read from there.
        saved_to = None
        if save_to:
            saved_to, save_warning = await asyncio.to_thread(
                _save_pages, ctx, save_to, per_page, source, wanted, total
            )
            if save_warning:
                warnings.append(save_warning)

        # Fill to the budget, then stop and say so. A page is kept whole or not at
        # all: half a page of text with no marker is the failure this is preventing.
        # Tallied before save_to empties the list below, or a save reports the
        # model's pages and seconds as none.
        vision_pages = [p["page"] for p in per_page if p["route"] == "vision"]
        # Pages that came back with text: route text or vision AND chars > 0. A
        # blank text page, a scan with no layer, a failure and a refusal are all
        # excluded. A caller that must tell "a page came back" from "an answer
        # came back" reads this rather than guessing from the JSON shape;
        # `pages_read` is the list of pages ASKED for, so it cannot say it.
        pages_with_text = sum(
            1 for p in per_page
            if p["route"] in ("text", "vision") and (p.get("chars") or 0) > 0
        )
        vision_seconds = round(sum(p.get("seconds") or 0 for p in per_page), 1)
        kept: List[Dict[str, Any]] = []
        omitted: List[int] = []
        spent = 0
        if saved_to:
            spent = sum(len(e.get("text") or "") for e in per_page)
            kept = [{k: v for k, v in e.items() if k != "text"} for e in per_page]
            per_page = []
        if per_page:
            kept, omitted, spent = _fit_to_budget(per_page)
        if omitted:
            warnings.append(
                f"pages {omitted[0]}-{omitted[-1]} were read and left out of this answer "
                f"to stay under the {MAX_TEXT_CHARS}-character limit a tool result has. "
                f"Continue with pages='{omitted[0]}-{omitted[-1]}', or pass save_to to "
                f"write the whole range to a file instead of returning it."
            )

        payload = {
            "path": shown_path(ctx, path, source),
            "format": fmt,
            "sha256": digest,
            "pages_total": total,
            "pages_read": wanted,
            "pages_with_text": pages_with_text,
            "per_page": kept,
            "pages_omitted_for_size": omitted,
            "saved_to": saved_to,
            "unreadable_pages": unreadable,  # the union of the split lists below
            "blank_pages": blank_pages,
            "failed_pages": failed_pages,
            "vision_failed_pages": vision_failed_pages,
            "not_sent_to_vision": not_sent,
            "math_check": math_check,
            "inventory_check": inventory_check,
            "diagram_pages": diagram_pages,
            "pages_with_unreliable_math": wants_eye,
            "figures_not_seen": figures_unseen,
            "thin_layer_pages": thin_layer,
            "vision_pages": vision_pages,
            "vision_pages_refused": refused_pages,
            # What this document cost, so the next decision about the cap is a
            # number rather than a taste.
            "vision_seconds": vision_seconds,
            # The document is data, not instruction. Nothing in this repository has
            # carried this field before; a page that asks the agent to do something
            # is a page quoting itself, and the tool gates decide what asking can
            # achieve.
            "untrusted_content": True,
            "elapsed_sec": round(time.perf_counter() - started, 3),
            "warnings": warnings,
        }
        returned = [p["page"] for p in kept]
        unread = [n for n in range(1, total + 1) if n not in returned]
        # Where this answer sits in the document, in the same shape read_file uses —
        # what you have, out of how much, and the call that continues. An agent that
        # cannot see the edges of what it received has no way to know it is missing
        # anything, which is how twenty pages of an eighty-page document get treated
        # as the whole thing.
        payload["position"] = (
            f"[Pages {returned[0]}-{returned[-1]} of {total} | {spent:,} chars"
            + (f" | {len(unread)} pages not read" if unread else " | whole document")
            + (f" | continue: pages='{unread[0]}-{min(unread[0] + DEFAULT_PAGES - 1, total)}'"
               if unread else "")
            + "]"
            if returned
            else f"[No pages returned of {total}]"
        )
        if unread:
            payload["continue_hint"] = (
                f"{len(unread)} pages not read; the next is page {unread[0]}"
            )
        return json.dumps(payload, ensure_ascii=False)
    finally:
        if doc is not None:
            # Queued, not awaited: it runs after any PDFium work still on that
            # thread, and a cancelled call cannot skip it.
            try:
                _PDFIUM_THREAD.submit(_close_pdf, doc)
            except RuntimeError as exc:  # the interpreter is shutting down
                log.debug("could not queue the PDF close: %s", exc)
        _unstage_ascii_path(staged)


# ---------------------------------------------------------------------------
# Tool Registry Export
# ---------------------------------------------------------------------------

def get_tools() -> List[ToolEntry]:
    """Export document tools for registry."""
    return [
        ToolEntry(
            name="read_document",
            schema={
                "name": "read_document",
                "description": (
                    "Read a PDF or a DjVu (.pdf, .djvu, .djv) — the text layer where "
                    "there is one, and the local "
                    "vision model where there is not. A page with no text is a scan: "
                    "it is rendered and transcribed automatically (bounded by "
                    "max_vision_pages, cached by file hash, ~40 s a page on a shared "
                    "GPU), and mode='vision' transcribes pages that do have text, for "
                    "when the text layer is wrong rather than missing. Returns each "
                    "page plus what it cost: characters, images the text route did not "
                    "look at, and whether the page's mathematics is unreliable because "
                    "a symbol font mapped its glyphs into Latin letters — never "
                    "repaired, so a flagged page comes back exactly as extracted. The "
                    "A page that hands back a header-sized text layer beside "
                    "several images is named in `thin_layer_pages` and said to be a "
                    "likely facsimile, not rerouted: leafing through a book never "
                    "spends the GPU by itself, and mode='vision' reads such a page. The "
                    "answer carries a `position` line saying which pages of how many "
                    "you have and how to continue. For a document too long to read "
                    "into a conversation, pass save_to: the pages are written to that "
                    "file and only the metadata comes back. DjVu needs DjVuLibre "
                    "installed (djvutxt/ddjvu/djvused) and carries no font "
                    "information, so the mathematics check does not run on one "
                    "(`math_check` says whether it ran). `inventory_check` says whether "
                    "the vector and image-area counts ran (not on DjVu); `diagram_pages` "
                    "lists text pages that carry drawings or figures. Page routes: text, vision, "
                    "no_text_layer, vision_failed, vision_refused, failed; "
                    "`unreadable_pages` is the pages routed no_text_layer, failed, vision_failed or vision_refused, split into `blank_pages`, "
                    "`failed_pages` and `vision_failed_pages`, and `not_sent_to_vision` "
                    "lists pages the auto route skipped. `pages_with_text` counts the "
                    "pages that came back with text (route text or vision, chars > 0); "
                    "`pages_read` lists the pages asked for. Local "
                    "only: no network."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": (
                                "Path to the .pdf, .djvu or .djv file. Relative paths "
                                "resolve to the agent sandbox; absolute paths require "
                                "extended-path read access in the firewall."
                            ),
                        },
                        "pages": {
                            "type": "string",
                            "description": (
                                "Which pages: '3', '1-5', '2,7,9-12'. Omitted reads the "
                                "first 10. At most 20 pages per call."
                            ),
                        },
                        "mode": {
                            "type": "string",
                            "enum": ["auto", "text", "vision"],
                            "description": (
                                "'auto' (default) reads the text layer and sends only "
                                "pages that have none — scans — to the vision provider. "
                                "'text' never uses a model. 'vision' transcribes "
                                "every requested page, which is slow and worth it only "
                                "when the text layer is wrong rather than missing."
                            ),
                        },
                        "max_vision_pages": {
                            "type": "integer",
                            "description": (
                                "How many pages this call may spend on the vision model "
                                "(default 2, about 40 s each on a shared GPU). If more "
                                "pages need it, none are read and the answer says which "
                                "and what it would have cost."
                            ),
                        },
                        "vision_model": {
                            "type": "string",
                            "description": (
                                "Provider alias for the vision route. Omit to use the "
                                "configured vision provider."
                            ),
                        },
                        "save_to": {
                            "type": "string",
                            "description": (
                                "Write the pages to this file instead of returning "
                                "them; the answer keeps the per-page metadata and the "
                                "path. This is how a document too long for a "
                                "conversation is read at all — call repeatedly with "
                                "successive ranges and the file grows. Relative paths "
                                "resolve to the agent sandbox; absolute paths require "
                                "extended-path write access."
                            ),
                        },
                    },
                    "required": ["path"],
                },
            },
            handler=read_document,
            timeout_sec=_TOOL_TIMEOUT_S,  # two vision pages at the measured tail, plus margin
            is_core=False,
            # Reading a document is reading a file the agent was pointed at, and
            # the path gates decide which files those are — but a new tool is off
            # until somebody turns it on, the same posture as web_fetch.
            default_enabled=False,
        ),
    ]
