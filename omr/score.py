"""Bubble reading, decision logic and scoring.

Design goals, in priority order:
  1. Never silently emit a wrong answer. When evidence is weak the bubble is
     flagged for a human, not guessed.
  2. Be robust to pen-pressure variation between students.
  3. Be fast enough for 850 sheets x 480 bubbles.

The rules that decide whether a mark counts live in :mod:`omr.rules` (R1-R12)
and nowhere else, so they can be audited without reading this module.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache

import cv2
import numpy as np

from .config import Config
from .rules import AMBIGUOUS, BLANK, MULTI, OK, classify
from .template import BandedGrid, Template


@dataclass
class QuestionResult:
    index: int                       # 0-based question number
    fills: list[float]
    choice: int | None               # 0..3, None when not confidently read
    status: str
    margin: float

    @property
    def flagged(self) -> bool:
        """Needs a human eye.

        Only AMBIGUOUS qualifies. An over-marked question (MULTI) is not
        uncertain - rule R4 rejects it outright and it scores zero, so there
        is nothing for a reviewer to decide. It is still reported and ringed
        in yellow on the annotated sheet.
        """
        return self.status == AMBIGUOUS

    @property
    def over_marked(self) -> bool:
        return self.status == MULTI

    @property
    def best_guess(self) -> int | None:
        """For an unclear mark: the darkest bubble, the most likely answer."""
        if self.status != AMBIGUOUS or not self.fills:
            return None
        return int(max(range(len(self.fills)), key=lambda i: self.fills[i]))


@dataclass
class RollResult:
    digits: list[int | None]
    fills: list[list[float]]
    statuses: list[str]
    value: str | None                # 8-char string, None when incomplete
    # The grid row chosen in each column, before it was turned into a digit.
    # Which digit a row *means* depends on which print run of the sheet it is
    # (see ``Config.roll_row_digits_alt``), so the row is what the reader
    # actually observed and the digit is an interpretation of it.
    rows: list[int | None] = field(default_factory=list)

    @property
    def flagged(self) -> bool:
        return self.value is None or any(s != OK for s in self.statuses)

    def value_with(self, order: list[int]) -> str | None:
        """The number this sheet spells if its roll block prints ``order``."""
        if not self.rows or any(r is None for r in self.rows):
            return None
        return "".join(str(order[r]) for r in self.rows)

    def reinterpret(self, order: list[int]) -> None:
        """Re-read the same marks under a different printed row order."""
        value = self.value_with(order)
        if value is None:
            return
        self.digits = [order[r] for r in self.rows]
        self.value = value


@dataclass
class SetResult:
    """The "Question SET" bubble row: which paper the candidate sat."""
    choice: int | None               # 0..3, None when not cleanly read
    status: str                      # OK / BLANK / MULTI / AMBIGUOUS
    fills: list[float]

    def letter(self, labels: list[str]) -> str | None:
        return labels[self.choice] if self.choice is not None else None


@dataclass
class Offsets:
    """Per-grid pixel corrections applied on top of the homography."""
    roll: tuple[int, int] = (0, 0)
    blocks: list[tuple[int, int]] = field(default_factory=list)
    qset: tuple[int, int] = (0, 0)

    def block(self, i: int) -> tuple[int, int]:
        return self.blocks[i] if i < len(self.blocks) else (0, 0)


@dataclass
class SheetReading:
    roll: RollResult
    questions: list[QuestionResult]
    offsets: Offsets = field(default_factory=Offsets)
    qset: SetResult | None = None    # None when the sheet prints no SET row

    @property
    def flagged_questions(self) -> list[int]:
        return [q.index for q in self.questions if q.flagged]

    @property
    def over_marked_questions(self) -> list[int]:
        return [q.index for q in self.questions if q.over_marked]

    @property
    def flagged_count(self) -> int:
        return len(self.flagged_questions) + (1 if self.roll.flagged else 0)


# ------------------------------------------------------------------ sampling
@lru_cache(maxsize=64)
def _disc(rw: int, rh: int) -> np.ndarray:
    """Elliptical sampling mask of half-width rw and half-height rh."""
    m = np.zeros((rh * 2 + 1, rw * 2 + 1), np.uint8)
    cv2.ellipse(m, (rw, rh), (rw, rh), 0, 0, 360, 255, -1)
    return m


def _fill_at(ink: np.ndarray, cx: int, cy: int, rw: int, rh: int) -> float:
    """Ink fraction inside the ellipse centred at (cx, cy)."""
    H, W = ink.shape[:2]
    x1, y1 = cx - rw, cy - rh
    x2, y2 = cx + rw + 1, cy + rh + 1
    if x1 < 0 or y1 < 0 or x2 > W or y2 > H:
        # Clamp at the border rather than crashing; a bubble that falls off
        # the page is reported as empty and will fail the margin test.
        xs1, ys1 = max(0, x1), max(0, y1)
        xs2, ys2 = min(W, x2), min(H, y2)
        if xs2 <= xs1 or ys2 <= ys1:
            return 0.0
        patch = ink[ys1:ys2, xs1:xs2]
        return float(patch.mean() / 255.0)
    patch = ink[y1:y2, x1:x2]
    disc = _disc(rw, rh)
    total = int(cv2.countNonZero(disc))
    if total == 0:
        return 0.0
    inked = int(cv2.countNonZero(cv2.bitwise_and(patch, disc)))
    return inked / total


def grid_fills(ink: np.ndarray, g: BandedGrid, cfg: Config,
               off: tuple[int, int] = (0, 0)) -> np.ndarray:
    """Fill ratios for every bubble of a grid -> shape (n_rows, n_cols)."""
    H, W = ink.shape[:2]
    # bubble_w/h are DIAMETERS -> halve them before applying the ratio.
    rw = max(2, int(g.bubble_w * 0.5 * W * cfg.sample_radius_ratio))
    rh = max(2, int(g.bubble_h * 0.5 * H * cfg.sample_radius_ratio))
    out = np.zeros((g.n_rows, g.n_cols), np.float32)
    for r in range(g.n_rows):
        for c in range(g.n_cols):
            cx, cy = g.centre(r, c)
            out[r, c] = _fill_at(ink, int(cx * W) + off[0], int(cy * H) + off[1], rw, rh)
    return out


# --------------------------------------------------------------- refinement
def _ring_points(g: BandedGrid, W: int, H: int, n: int = 12) -> np.ndarray:
    """Points sampled on each bubble's printed *ring*, not its centre.

    The pre-printed bubble is an outline. Scoring ink at bubble centres has no
    sharp optimum - the grid happily slides sideways until the centres land on
    neighbouring rings. Sampling the ring perimeter instead gives a single,
    sharp peak exactly where the template lines up with the print.
    """
    rw = g.bubble_w * 0.5 * W
    rh = g.bubble_h * 0.5 * H
    ang = np.linspace(0, 2 * np.pi, n, endpoint=False)
    dx = (rw * np.cos(ang)).astype(np.int32)
    dy = (rh * np.sin(ang)).astype(np.int32)
    pts = []
    for r in range(g.n_rows):
        for c in range(g.n_cols):
            cx, cy = g.centre(r, c)
            px, py = int(cx * W), int(cy * H)
            pts.append(np.stack([px + dx, py + dy], axis=1))
    return np.concatenate(pts, axis=0)


def refine_grid_offset(print_mask: np.ndarray, g: BandedGrid,
                       search: int = 8, coarse: int = 2) -> tuple[int, int]:
    """Best (dx, dy) aligning one grid's rings to the printed rings beneath.

    Refining each block separately absorbs residual rotation and scale that a
    single global translation cannot: over one small block, any smooth warp is
    well approximated by a shift.
    """
    H, W = print_mask.shape[:2]
    pa = _ring_points(g, W, H)
    px, py = pa[:, 0], pa[:, 1]

    def score(dx: int, dy: int) -> float:
        xs = np.clip(px + dx, 0, W - 1)
        ys = np.clip(py + dy, 0, H - 1)
        return float(print_mask[ys, xs].mean())

    best, best_s = (0, 0), -1.0
    for dy in range(-search, search + 1, coarse):
        for dx in range(-search, search + 1, coarse):
            v = score(dx, dy)
            if v > best_s:
                best_s, best = v, (dx, dy)
    cx, cy = best
    for dy in range(cy - coarse, cy + coarse + 1):
        for dx in range(cx - coarse, cx + coarse + 1):
            v = score(dx, dy)
            if v > best_s:
                best_s, best = v, (dx, dy)
    return best


def refine_offsets(print_mask: np.ndarray, tpl: Template, cfg: Config,
                   search: int = 8) -> Offsets:
    return Offsets(
        roll=refine_grid_offset(print_mask, tpl.roll, search),
        blocks=[refine_grid_offset(print_mask, g, search) for g in tpl.question_blocks],
        qset=(refine_grid_offset(print_mask, tpl.set_grid, search)
              if tpl.set_grid is not None else (0, 0)),
    )


# ----------------------------------------------------------------- decisions
def decide(fills: np.ndarray, cfg: Config) -> tuple[int | None, str, float]:
    """Delegate to :mod:`omr.rules` - the single, auditable home of the
    marking rules. Kept as a thin alias so callers need not know that."""
    return classify(fills, cfg)


def read_roll(ink: np.ndarray, tpl: Template, cfg: Config,
              off: tuple[int, int] = (0, 0), ref=None) -> RollResult:
    """Read the roll/symbol number column by column."""
    f = grid_fills(ink, tpl.roll, cfg, off)     # (10 rows, 8 cols)
    if ref is not None:
        f = ref.correct_roll(f)
    digits: list[int | None] = []
    statuses: list[str] = []
    fills: list[list[float]] = []
    rows: list[int | None] = []
    for c in range(tpl.roll.n_cols):
        col = f[:, c]
        fills.append([float(v) for v in col])
        row, status, _ = decide(col, cfg)
        statuses.append(status)
        rows.append(row)
        digits.append(cfg.roll_row_digits[row] if row is not None else None)
    value = "".join(str(d) for d in digits) if all(d is not None for d in digits) else None
    return RollResult(digits, fills, statuses, value, rows)


def read_set(ink: np.ndarray, tpl: Template, cfg: Config,
             off: tuple[int, int] = (0, 0), ref=None) -> SetResult | None:
    """Read the Question SET row, held to the same rules as an answer."""
    if tpl.set_grid is None:
        return None
    f = grid_fills(ink, tpl.set_grid, cfg, off)          # (1, 4)
    correct = getattr(ref, "correct_set", None)
    if correct is not None:
        f = correct(f)
    else:
        # No batch baseline for this row: at most one of the four is marked,
        # so the row median is an unmarked bubble (as SelfBaseline does).
        base = np.minimum(np.median(f, axis=1, keepdims=True), cfg.filled_threshold)
        f = np.clip((f - base) / np.maximum(1.0 - base, 0.15), 0.0, 1.0)
    choice, status, _ = decide(f[0], cfg)
    return SetResult(choice, status, [float(v) for v in f[0]])


def read_questions(ink: np.ndarray, tpl: Template, cfg: Config,
                   offs: "Offsets | None" = None, ref=None) -> list[QuestionResult]:
    out: list[QuestionResult] = []
    offs = offs or Offsets()
    for b, g in enumerate(tpl.question_blocks):
        f = grid_fills(ink, g, cfg, offs.block(b))
        if ref is not None:
            f = ref.correct_block(b, f)
        for r in range(g.n_rows):
            idx = b * tpl.questions_per_block + r
            choice, status, margin = decide(f[r], cfg)
            out.append(QuestionResult(idx, [float(v) for v in f[r]], choice, status, margin))
    out.sort(key=lambda q: q.index)
    return out


def read_sheet(ink: np.ndarray, print_mask: np.ndarray, tpl: Template,
               cfg: Config, ref=None) -> SheetReading:
    """Read one registered sheet. ``ref`` supplies per-bubble baselines."""
    offs = refine_offsets(print_mask, tpl, cfg)
    return SheetReading(
        roll=read_roll(ink, tpl, cfg, offs.roll, ref),
        questions=read_questions(ink, tpl, cfg, offs, ref),
        offsets=offs,
        qset=read_set(ink, tpl, cfg, offs.qset, ref),
    )


# ------------------------------------------------------------------- scoring
@dataclass
class ScoredSheet:
    roll: str | None
    marks: float
    correct: int
    incorrect: int
    blank: int
    multi: int
    ambiguous: int
    flagged_questions: list[int] = field(default_factory=list)
    # Over-marked questions are reported separately from flagged ones: they
    # are not uncertain (R4 settles them), but with review_on_multi set they
    # are what a reviewer is being asked to look at, so they have to be named.
    over_marked_questions: list[int] = field(default_factory=list)
    status: str = "OK"
    notes: str = ""

    @property
    def flagged_count(self) -> int:
        return len(self.flagged_questions)


def score_sheet(reading: SheetReading, key: list[int | None], cfg: Config) -> ScoredSheet:
    """Compare a reading against the answer key. Blank/multi/ambiguous = 0."""
    correct = incorrect = blank = multi = ambiguous = 0
    marks = 0.0
    # An exam may use only the first N questions of the sheet; the key's
    # length says how many. Bubbles past that are not part of the exam, so
    # they neither score nor send a sheet to review. (A full-length key -
    # the normal case - changes nothing here.)
    n = len(key)
    # A question with no key entry has been left out of the exam: it neither
    # scores nor counts against anyone, and a messy mark on it is no reason
    # to send the sheet to a human.
    live = {i for i in range(n) if key[i] is not None}
    for q in reading.questions:
        if q.index not in live:
            continue
        k = key[q.index]
        if q.status == MULTI:
            multi += 1
            marks += cfg.marks_multi
        elif q.status == BLANK:
            blank += 1
            marks += cfg.marks_blank
        elif q.status == AMBIGUOUS and cfg.guess_unclear and q.best_guess is not None:
            # Scored as the darkest bubble; still listed in flagged_questions
            # so the report names it for checking.
            ambiguous += 1
            if q.best_guess == k:
                correct += 1
                marks += cfg.marks_correct
            elif k is not None:
                incorrect += 1
                marks += cfg.marks_incorrect
        elif q.status == AMBIGUOUS:
            ambiguous += 1
            marks += cfg.marks_blank
        elif k is None:
            # No key for this question (e.g. dropped question): award nothing
            # but do not count it as an error.
            pass
        elif q.choice == k:
            correct += 1
            marks += cfg.marks_correct
        else:
            incorrect += 1
            marks += cfg.marks_incorrect

    return ScoredSheet(
        roll=reading.roll.value,
        marks=marks,
        correct=correct,
        incorrect=incorrect,
        blank=blank,
        multi=multi,
        ambiguous=ambiguous,
        flagged_questions=[i for i in reading.flagged_questions if i in live],
        over_marked_questions=[i for i in reading.over_marked_questions if i in live],
    )
