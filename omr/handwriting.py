"""Read the handwritten name out of the comb of boxes on the sheet.

The name row is not marks, so none of the bubble machinery applies. What makes
it readable at all is that the form prints one box per character: segmentation
is given to us by the printed rules, so the problem collapses from "recognise
handwriting" to "classify 24 single characters", which is the tractable end of
the subject.

Two properties of the form do the heavy lifting:

* **The rules are printed in red and the candidate writes in dark pen.** Red
  drops out of the red channel (a red line is *bright* there) while neutral
  dark ink stays dark, so the printing and the handwriting separate almost
  perfectly before any shape analysis happens.
* **The pitch is uniform.** Once the rules are located their spacing is
  regular to within a pixel or two, so a rule that a blot or a descender hid
  can be interpolated back rather than lost.

The transcription this produces is explicitly a *machine read*, never
authority. It is written into its own column, its low-confidence characters
are marked, and where a roster exists the read is used to pick and confirm a
roster name rather than to replace it - see :mod:`omr.namematch`.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import cv2
import numpy as np

# A box has to hold this fraction of a "typical" glyph's ink before we call it
# written-in rather than empty. Set low: a thin "I" is much lighter than an
# "M", and a missed character is worse than a stray one a human can see.
MIN_INK_PIXELS = 12

GLYPH_SIZE = 28
GLYPH_PAD = 4


@dataclass
class Glyph:
    """One box of the name comb."""

    index: int                          # 0-based position along the row
    image: np.ndarray | None = None     # GLYPH_SIZE^2 uint8, ink=255; None if empty
    ink: int = 0                        # ink pixels before normalisation


@dataclass
class NameRead:
    """The outcome of reading the name row off one sheet."""

    text: str = ""                      # best guess, "?" for unreadable boxes
    confidence: float = 0.0             # mean over the characters actually read
    per_char: list[float] = field(default_factory=list)
    low_confidence: list[int] = field(default_factory=list)  # positions in text
    boxes: int = 0                      # boxes the comb was split into
    written: int = 0                    # boxes with ink in them
    ok: bool = False                    # segmentation succeeded

    @property
    def marked_text(self) -> str:
        """The read with its shaky characters bracketed, e.g. ``PRA[S]HANT``."""
        if not self.text:
            return ""
        low = set(self.low_confidence)
        return "".join(f"[{c}]" if i in low else c
                       for i, c in enumerate(self.text))


def crop_strip(warped: np.ndarray, name_strip: tuple) -> np.ndarray | None:
    """Cut the name row out of a registered sheet.

    Shared by the reader and by the crop saved for human verification, so the
    two can never drift apart and show different pixels.
    """
    if warped is None or warped.size == 0:
        return None
    h, w = warped.shape[:2]
    x1, y1, x2, y2 = name_strip
    a, b = int(y1 * h), int(y2 * h)
    c, d = int(x1 * w), int(x2 * w)
    a, b = max(0, a), min(h, b)
    c, d = max(0, c), min(w, d)
    if b <= a or d <= c:
        return None
    strip = warped[a:b, c:d]
    return strip if strip.size else None


# ---------------------------------------------------------------- separation
def split_ink_and_print(strip: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Separate dark pen ink from the form's red printing.

    Returns ``(ink, printing)`` as uint8 masks. A red rule has a high red
    channel and low green/blue; pen ink is roughly neutral, so the gap between
    red and ``min(green, blue)`` tells the two apart far more reliably than any
    threshold on brightness alone. A grey/black-printed form yields an empty
    ``printing`` mask, which the caller falls back from.
    """
    if strip.ndim == 2:
        g = strip.astype(np.int16)
        dark = g < _otsu_level(strip)
        return (dark.astype(np.uint8) * 255,
                np.zeros(g.shape, np.uint8))

    b, g, r = cv2.split(strip.astype(np.int16))
    coloured = (r - np.minimum(g, b)) >= 45
    dark = r < 150
    ink = (dark & ~coloured).astype(np.uint8) * 255
    printing = coloured.astype(np.uint8) * 255
    return ink, printing


def _otsu_level(gray: np.ndarray) -> int:
    lvl, _ = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    return int(lvl)


# ------------------------------------------------------------- segmentation
def find_rules(strip: np.ndarray) -> list[int]:
    """X positions of the comb's vertical rules, left to right.

    Long vertical runs are isolated from the printing mask by opening with a
    tall 1-pixel-wide kernel, which keeps the rules and discards handwriting
    (no letter is a full-height vertical bar touching both edges).
    """
    h, w = strip.shape[:2]
    if h < 8 or w < 8:
        return []
    ink, printing = split_ink_and_print(strip)
    # Prefer the printing mask; on a monochrome form fall back to all dark ink.
    src = printing if printing.mean() > 2 else ink
    kh = max(9, int(h * 0.6))
    k = cv2.getStructuringElement(cv2.MORPH_RECT, (1, kh))
    lines = cv2.morphologyEx(src, cv2.MORPH_OPEN, k)

    col = (lines > 0).sum(axis=0)
    xs = np.where(col > 0.5 * h)[0]
    if xs.size == 0:
        return []
    groups: list[list[int]] = []
    for x in xs:
        if groups and x - groups[-1][-1] <= 4:
            groups[-1].append(int(x))
        else:
            groups.append([int(x)])
    return [int(round(float(np.mean(g)))) for g in groups]


def _repair_rules(rules: list[int], width: int) -> list[int]:
    """Fill in rules that ink or a blot hid, using the comb's regular pitch.

    A gap of very close to twice (or three times) the median pitch is a missed
    rule, not a wide box, so the missing positions are interpolated back. This
    matters because one lost rule would otherwise merge two characters into a
    single cell and corrupt every position after it.
    """
    if len(rules) < 3:
        return rules
    d = np.diff(rules)
    pitch = float(np.median(d))
    if pitch <= 1:
        return rules
    out = [rules[0]]
    for prev, cur in zip(rules, rules[1:]):
        n = int(round((cur - prev) / pitch))
        if 2 <= n <= 4 and abs((cur - prev) / n - pitch) < 0.2 * pitch:
            for j in range(1, n):
                out.append(int(round(prev + j * (cur - prev) / n)))
        out.append(cur)
    # Extend to the strip edges if the crop cut a rule off.
    while out[0] - pitch > 0.6 * pitch:
        out.insert(0, int(round(out[0] - pitch)))
    while width - out[-1] > 1.6 * pitch:
        out.append(int(round(out[-1] + pitch)))
    return out


def normalise_glyph(cell: np.ndarray, size: int = GLYPH_SIZE,
                    pad: int = GLYPH_PAD) -> np.ndarray | None:
    """Crop a cell to its ink and centre it in a fixed square.

    Aspect ratio is preserved - an "I" must not be stretched into an "H" - and
    the glyph is centred on its bounding box inside a padded square, which is
    the shape the classifier was trained on.
    """
    ys, xs = np.nonzero(cell)
    if ys.size < MIN_INK_PIXELS:
        return None
    y0, y1 = int(ys.min()), int(ys.max()) + 1
    x0, x1 = int(xs.min()), int(xs.max()) + 1
    g = cell[y0:y1, x0:x1]
    gh, gw = g.shape
    box = max(1, size - 2 * pad)
    scale = box / max(gh, gw)
    nw, nh = max(1, int(round(gw * scale))), max(1, int(round(gh * scale)))
    g = cv2.resize(g, (nw, nh), interpolation=cv2.INTER_AREA)
    out = np.zeros((size, size), np.uint8)
    oy, ox = (size - nh) // 2, (size - nw) // 2
    out[oy:oy + nh, ox:ox + nw] = g
    return out


def segment(strip: np.ndarray, min_boxes: int = 6) -> list[Glyph]:
    """Split the name strip into one normalised glyph per printed box.

    Returns an empty list when the comb cannot be found, so the caller can fall
    back to showing the crop rather than transcribing nonsense.
    """
    if strip is None or strip.size == 0:
        return []
    h, w = strip.shape[:2]
    rules = _repair_rules(find_rules(strip), w)
    if len(rules) < min_boxes + 1:
        return []

    ink, _ = split_ink_and_print(strip)
    # Trim a couple of pixels off every edge so the rules themselves, and the
    # box's top and bottom borders, cannot be mistaken for pen strokes.
    inset_y = max(2, int(h * 0.06))
    inset_x = 3
    out: list[Glyph] = []
    for i in range(len(rules) - 1):
        a, b = rules[i] + inset_x, rules[i + 1] - inset_x
        if b - a < 4:
            out.append(Glyph(i))
            continue
        cell = ink[inset_y:h - inset_y, a:b]
        cell = _drop_edge_blobs(cell)
        out.append(Glyph(i, normalise_glyph(cell), int((cell > 0).sum())))
    return out


def _drop_edge_blobs(cell: np.ndarray) -> np.ndarray:
    """Remove specks that are really the neighbouring rule or a stray mark.

    Anything smaller than a plausible stroke is dropped; without this, JPEG
    fringing along a rule reads as a full stop and turns an empty box into a
    character.
    """
    if cell.size == 0:
        return cell
    n, labels, stats, _ = cv2.connectedComponentsWithStats(cell, 8)
    if n <= 1:
        return cell
    keep = np.zeros_like(cell)
    biggest = max(stats[1:, cv2.CC_STAT_AREA].max(), 1)
    for i in range(1, n):
        area = stats[i, cv2.CC_STAT_AREA]
        if area >= max(MIN_INK_PIXELS, 0.12 * biggest):
            keep[labels == i] = 255
    return keep


# ------------------------------------------------------------------ reading
# Below this softmax probability a character is reported but bracketed. Chosen
# so that roughly the worst one character in ten is queried: high enough to
# catch the letters that genuinely are coin tosses (O/D, I/1, U/V) and low
# enough that a clean sheet is not covered in brackets nobody then reads.
LOW_CONFIDENCE = 0.55


def read_name(strip: np.ndarray) -> NameRead:
    """Transcribe the handwritten name row, best-effort.

    Every box that contains ink gets its most likely letter, so the result is
    always a readable string; the characters the classifier was unsure of are
    listed in ``low_confidence`` and bracketed in
    :attr:`NameRead.marked_text`. Trailing empty boxes are dropped and a run of
    empty boxes inside the name becomes a single space.
    """
    from . import charnet

    out = NameRead()
    glyphs = segment(strip)
    if not glyphs:
        return out
    out.boxes = len(glyphs)
    out.written = sum(1 for g in glyphs if g.image is not None)
    out.ok = True

    net = charnet.load()
    if net is None or out.written == 0:
        return out

    filled = [g for g in glyphs if g.image is not None]
    idx, prob = net.predict(np.stack([g.image for g in filled]))
    letters = {g.index: (net.classes[i], float(p))
               for g, i, p in zip(filled, idx, prob)}

    last = max(letters)                      # ignore the unused tail of the comb
    chars: list[str] = []
    confs: list[float] = []
    low: list[int] = []
    for i in range(last + 1):
        if i in letters:
            ch, p = letters[i]
            if p < LOW_CONFIDENCE:
                low.append(len(chars))
            chars.append(ch)
            confs.append(p)
        elif chars and chars[-1] != " ":
            chars.append(" ")                # a gap between words
            confs.append(1.0)

    out.text = "".join(chars).strip()
    out.per_char = confs
    out.low_confidence = [i for i in low if i < len(out.text)]
    scored = [c for c, ch in zip(confs, chars) if ch != " "]
    out.confidence = float(np.mean(scored)) if scored else 0.0
    return out
