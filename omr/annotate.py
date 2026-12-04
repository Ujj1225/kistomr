"""Annotated verification images.

Colour convention (as specified):
    green   - the marked choice, and it matches the answer key
    red     - the marked choice, and it is wrong (the key is ringed in blue)
    yellow  - ambiguous or multi-marked: a human must decide
    grey    - blank (no mark detected)

A header band carries the extracted symbol number and total score so a
reviewer can verify a sheet at a glance without opening any spreadsheet.
"""
from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np

from .config import Config
from .score import AMBIGUOUS, BLANK, MULTI, OK, ScoredSheet, SheetReading
from .template import Template

GREEN = (60, 170, 60)
RED = (48, 48, 220)
YELLOW = (0, 200, 245)
BLUE = (200, 120, 30)
GREY = (170, 170, 170)
DARK = (40, 40, 40)
WHITE = (255, 255, 255)


def _ring(img, cx, cy, rw, rh, colour, thick=2):
    cv2.ellipse(img, (cx, cy), (rw, rh), 0, 0, 360, colour, thick, cv2.LINE_AA)


def annotate_sheet(
    warped: np.ndarray,
    reading: SheetReading,
    scored: ScoredSheet,
    key: list[int | None],
    tpl: Template,
    cfg: Config,
    header_note: str = "",
) -> np.ndarray:
    """Draw the full audit overlay onto a copy of the warped sheet."""
    img = warped.copy() if warped.ndim == 3 else cv2.cvtColor(warped, cv2.COLOR_GRAY2BGR)
    H, W = img.shape[:2]
    ox, oy = reading.offsets.roll

    # ---- roll number ----------------------------------------------------
    g = tpl.roll
    rw = max(3, int(g.bubble_w * 0.5 * W * 1.25))
    rh = max(3, int(g.bubble_h * 0.5 * H * 1.25))
    for col in range(g.n_cols):
        status = reading.roll.statuses[col]
        # The row the reader chose, not the digit it spells: on the older
        # print run of this sheet the same row means a different digit, and
        # the overlay has to ring the bubble the candidate actually filled.
        marked = reading.roll.rows[col] if col < len(reading.roll.rows) else None
        for row in range(g.n_rows):
            if status == OK and row != marked:
                continue
            cx, cy = g.centre(row, col)
            px, py = int(cx * W) + ox, int(cy * H) + oy
            if status == OK:
                _ring(img, px, py, rw, rh, GREEN, 2)
            else:
                _ring(img, px, py, rw, rh, YELLOW, 2)

    if reading.roll.flagged:
        x1, y1, x2, y2 = g.bounds(0.006)
        cv2.rectangle(img, (int(x1 * W) + ox, int(y1 * H) + oy),
                      (int(x2 * W) + ox, int(y2 * H) + oy), YELLOW, 3)

    # ---- questions ------------------------------------------------------
    for q in reading.questions:
        blk, row = tpl.question_location(q.index)
        ox, oy = reading.offsets.block(q.index // tpl.questions_per_block)
        rw = max(3, int(blk.bubble_w * 0.5 * W * 1.25))
        rh = max(3, int(blk.bubble_h * 0.5 * H * 1.25))
        k = key[q.index] if q.index < len(key) else None

        if q.status == OK:
            cx, cy = blk.centre(row, q.choice)
            px, py = int(cx * W) + ox, int(cy * H) + oy
            if k is None:
                _ring(img, px, py, rw, rh, BLUE, 2)
            elif q.choice == k:
                _ring(img, px, py, rw, rh, GREEN, 2)
            else:
                _ring(img, px, py, rw, rh, RED, 2)
                kx, ky = blk.centre(row, k)          # show the right answer
                _ring(img, int(kx * W) + ox, int(ky * H) + oy, rw + 2, rh + 2, BLUE, 1)

        elif q.status == MULTI:
            for c in range(blk.n_cols):
                if q.fills[c] >= cfg.filled_threshold:
                    cx, cy = blk.centre(row, c)
                    _ring(img, int(cx * W) + ox, int(cy * H) + oy, rw, rh, YELLOW, 3)

        elif q.status == AMBIGUOUS:
            top = int(np.argmax(q.fills))
            cx, cy = blk.centre(row, top)
            _ring(img, int(cx * W) + ox, int(cy * H) + oy, rw, rh, YELLOW, 3)

        elif q.status == BLANK:
            cx, cy = blk.centre(row, 0)
            x = int((blk.x0 - blk.bubble_w) * W) + ox
            cv2.line(img, (x - 10, int(cy * H) + oy), (x - 2, int(cy * H) + oy), GREY, 2)

    return _add_header(img, scored, reading, header_note)


def _add_header(img: np.ndarray, scored: ScoredSheet, reading: SheetReading,
                note: str) -> np.ndarray:
    H, W = img.shape[:2]
    bar = int(H * 0.055)
    canvas = np.full((H + bar, W, 3), 255, np.uint8)
    canvas[bar:] = img
    cv2.rectangle(canvas, (0, 0), (W, bar), (250, 246, 240), -1)
    cv2.line(canvas, (0, bar - 1), (W, bar - 1), (200, 200, 200), 2)

    fs = W / 1650.0
    sym = scored.roll or "UNREAD"
    ok = scored.status == "OK"
    cv2.putText(canvas, f"SYMBOL: {sym}", (int(20 * fs), int(bar * 0.62)),
                cv2.FONT_HERSHEY_SIMPLEX, 0.95 * fs, DARK if ok else RED, max(1, int(2 * fs)),
                cv2.LINE_AA)
    cv2.putText(canvas, f"MARKS: {scored.marks:g}", (int(W * 0.40), int(bar * 0.62)),
                cv2.FONT_HERSHEY_SIMPLEX, 0.95 * fs, DARK, max(1, int(2 * fs)), cv2.LINE_AA)

    tag = scored.status if not ok else "OK"
    colour = GREEN if ok else (YELLOW if scored.status != "REGISTRATION_FAILED" else RED)
    cv2.putText(canvas, tag, (int(W * 0.66), int(bar * 0.62)),
                cv2.FONT_HERSHEY_SIMPLEX, 0.8 * fs, colour, max(1, int(2 * fs)), cv2.LINE_AA)

    sub = note or (f"flagged: {scored.flagged_count}   correct: {scored.correct}   "
                   f"wrong: {scored.incorrect}   blank: {scored.blank}   multi: {scored.multi}")
    cv2.putText(canvas, sub, (int(20 * fs), int(bar * 0.93)),
                cv2.FONT_HERSHEY_SIMPLEX, 0.5 * fs, (90, 90, 90), max(1, int(1 * fs)),
                cv2.LINE_AA)
    return canvas


def save_name_strip(warped: np.ndarray, tpl: Template, out_dir: Path,
                    name: str) -> Path | None:
    """Crop the handwritten name row and save it for human verification.

    The name is handwriting, not marks, so it is deliberately NOT decoded -
    a mis-read name attached to a published score is worse than no name. The
    strip is saved under the candidate's symbol number so a person can confirm
    identity in seconds when a sheet is queried.
    """
    from .handwriting import crop_strip

    strip = crop_strip(warped, tpl.name_strip)
    if strip is None:
        return None
    card = crop_strip(warped, tpl.card_strip) if tpl.card_strip else None
    if card is not None:
        # [number as written] | [name as written], one strip, one height, so
        # the reviewer reads both in one glance next to the number read.
        h = strip.shape[0]
        card = cv2.resize(card, (max(1, int(card.shape[1] * h / card.shape[0])), h),
                          interpolation=cv2.INTER_AREA)
        gap = np.full((h, 14, 3), 255, np.uint8)
        gap[:, 6:8] = (120, 120, 120)
        strip = np.hstack([card, gap, strip])
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{name}.jpg"
    ok, buf = cv2.imencode(".jpg", strip, [int(cv2.IMWRITE_JPEG_QUALITY), 90])
    if ok:
        path.write_bytes(buf.tobytes())
        return path
    return None


def save_annotated(img: np.ndarray, out_dir: Path, name: str,
                   max_width: int = 1100, quality: int = 82) -> Path:
    """Write a size-bounded JPEG. 850 full-res PNGs would be gigabytes."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    h, w = img.shape[:2]
    if w > max_width:
        img = cv2.resize(img, (max_width, int(h * max_width / w)), interpolation=cv2.INTER_AREA)
    path = out_dir / f"{Path(name).stem}.jpg"
    ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
    if ok:
        path.write_bytes(buf.tobytes())      # unicode-safe on Windows
    return path
