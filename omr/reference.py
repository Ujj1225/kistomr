"""Blank-sheet reference and per-bubble baseline subtraction.

Every bubble on this sheet is pre-printed with its option letter (a/b/c/d) or
digit *inside* the ring, in dark ink. An empty bubble therefore already reads
around 0.28 ink density, which eats most of the headroom between "blank" and
"filled" and forces the reader to flag far too much.

The fix is to learn, per bubble position, how much ink is there before the
student touches the sheet, and report only what they added:

    net = (fill - baseline) / (1 - baseline)      clipped to [0, 1]

Measured effect on real geometry: empty bubbles fall from 0.28 to ~0.00 and
filled ones rise to ~0.89, restoring the full dynamic range that the
thresholds in Config assume.

How the baseline is learned
---------------------------
Critically, the baseline is measured **in fill space, not image space**: each
sample sheet is registered and refined independently, then its per-bubble
fills are recorded. The baseline is the per-position *median* across sheets.

Because at most one option of four (and one row of ten in the roll block) is
ever marked, the median across enough sheets is by construction the unmarked
value. Measuring this way means every sheet contributes a fill sampled at its
own refined grid position, so a sheet that sits two pixels off does not poison
the baseline - which is exactly what goes wrong if you subtract a fixed image.

That median holds only while no single bubble dominates the sample, and on a
real batch two ordinary situations break it (see :func:`_repair`): a run of
consecutive symbol numbers shares its leading digits, and an easy question is
answered the same way by most candidates. In both cases the median *is* the
mark, and subtracting it erases the answer it was meant to reveal. Every
learned baseline is therefore checked against what pre-printing can physically
be, and the ones that are really marks are re-estimated.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

from .config import Config
from .preprocess import binarise, normalise, pen_channel, ring_mask
from .register import outline_mask, register_sheet
from .score import grid_fills, refine_offsets
from .template import Template

# Minimum sheets before a median is trustworthy.
MIN_SHEETS = 5


def _repair(base: np.ndarray, cap: float, pool_axis: int,
            period: int = 1) -> tuple[np.ndarray, int]:
    """Replace learned baselines that are really marks with a pooled estimate.

    The per-position median across sheets is the unmarked value only while no
    single bubble dominates the sample. Two ordinary situations break that:

      * the roll block, where a lot of consecutive symbol numbers shares its
        leading digits, so every sheet in the sample fills the same bubble;
      * an easy question, where most candidates choose the same option.

    The median is then a *filled* bubble, the correction subtracts the
    candidate's own mark, and the bubble reads blank - the sheet loses its
    symbol number, or the answer, silently.

    The tell is the value itself. Pre-printing is faint by construction: if an
    untouched bubble were as dark as ``cap`` (the filled threshold) the form
    would be unreadable by design, so a baseline that reaches it cannot be
    pre-printing. Those positions are re-estimated from the other positions
    carrying the same printed glyph - a row of the roll block prints one digit
    across all 8 columns, a column of a question block prints one letter down
    all 25 rows - and fall back to the grid's credible median when a whole
    line is poisoned.

    ``period`` > 1 (question blocks only, ``pool_axis=0``) pools a row only
    with rows that share its print: on the KIST sheet every other row is
    shaded, and a shaded row's empty bubble carries ~10x the ink of a plain
    one, so pooling down the whole column mixes the two and gets both wrong.

    Returns the repaired baseline and the number of positions replaced.
    """
    if period > 1 and pool_axis == 0:
        out = base.copy()
        total = 0
        for k in range(period):
            out[k::period], n = _repair(base[k::period], cap, 0)
            total += n
        return out, total
    bad = base >= cap
    n = int(bad.sum())
    if not n:
        return base, 0
    credible = np.where(bad, np.nan, base)
    with np.errstate(invalid="ignore"):
        line = np.nanmedian(credible, axis=pool_axis, keepdims=True)
        grid = np.nanmedian(credible)
    grid = 0.0 if np.isnan(grid) else float(grid)
    line = np.where(np.isnan(line), grid, line)
    return np.where(bad, np.broadcast_to(line, base.shape), base), n


@dataclass
class Reference:
    """Per-bubble baseline ink fractions in the canonical frame."""

    roll: np.ndarray                  # (10, 8)
    blocks: list[np.ndarray]          # 4 x (25, 4)
    n_sheets: int = 0
    source: str = ""
    # Positions where the learned median was a mark, not pre-printing, and had
    # to be re-estimated by :func:`_repair`. Reported so the operator can see
    # how homogeneous the calibration sample was.
    repaired: int = 0
    # The best-registered sheet of the calibration sample, in the canonical
    # frame. Kept because registering it cost nothing here and a later sheet
    # whose corner marks come out badly can be matched against it feature by
    # feature instead - see ``register_sheet``'s ORB fallback, which is
    # otherwise unreachable in a normal run because nothing had a reference
    # to give it.
    align: "np.ndarray | None" = None
    # Baseline for the Question SET row, on sheets that print one.
    qset: "np.ndarray | None" = None

    # ---- persistence ----------------------------------------------------
    def save(self, path: Path) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(
            p, roll=self.roll, n_sheets=np.int32(self.n_sheets),
            source=np.array(self.source),
            **{f"block{i}": b for i, b in enumerate(self.blocks)},
            **({"qset": self.qset} if self.qset is not None else {}),
        )

    @classmethod
    def load(cls, path: Path) -> "Reference":
        d = np.load(Path(path), allow_pickle=False)
        blocks, i = [], 0
        while f"block{i}" in d:
            blocks.append(d[f"block{i}"])
            i += 1
        return cls(d["roll"], blocks, int(d["n_sheets"]), str(d["source"]),
                   qset=d["qset"] if "qset" in d else None)

    # ---- application ----------------------------------------------------
    @staticmethod
    def _apply(fills: np.ndarray, base: np.ndarray) -> np.ndarray:
        head = np.maximum(1.0 - base, 0.15)
        return np.clip((fills - base) / head, 0.0, 1.0)

    # NOTE: an earlier version rescaled ``base`` to each sheet's own median
    # fill, to track exposure drift. Measured over the stress set it recovered
    # only 0.4% of flags on under-exposed sheets but introduced a silent error
    # on an erased answer - an erasure ghost lifts the sheet median, which
    # shifts the baseline and can tip a marginal decision. Trading a silent
    # error for fewer flags is the wrong direction for a published exam, so
    # the baseline is deliberately left un-adapted.

    def correct_roll(self, fills: np.ndarray) -> np.ndarray:
        return self._apply(fills, self.roll)

    def correct_block(self, i: int, fills: np.ndarray) -> np.ndarray:
        return self._apply(fills, self.blocks[i])

    def correct_set(self, fills: np.ndarray) -> np.ndarray:
        if self.qset is None or self.qset.shape != fills.shape:
            base = np.minimum(np.median(fills, axis=1, keepdims=True), 0.45)
            return self._apply(fills, base)
        return self._apply(fills, self.qset)


# ------------------------------------------------------------------ helpers
def print_mask_of(warped: np.ndarray, tpl: Template, cfg: Config) -> np.ndarray:
    """Thin-structure mask used to lock the grid onto the printed bubbles."""
    return outline_mask(warped, tpl, cfg)


def raw_fills(warped: np.ndarray, tpl: Template, cfg: Config):
    """Uncorrected fills for one registered sheet, at its own refined grid."""
    ink = binarise(normalise(pen_channel(warped, cfg), cfg), cfg)
    offs = refine_offsets(print_mask_of(warped, tpl, cfg), tpl, cfg)
    roll = grid_fills(ink, tpl.roll, cfg, offs.roll)
    blocks = [grid_fills(ink, g, cfg, offs.block(i))
              for i, g in enumerate(tpl.question_blocks)]
    qset = (grid_fills(ink, tpl.set_grid, cfg, offs.qset)
            if tpl.set_grid is not None else None)
    return roll, blocks, qset


# ------------------------------------------------------------- construction
def from_pages(pages, tpl: Template, cfg: Config,
               max_sheets: int = 30) -> Reference | None:
    """Learn baselines from a sample of the batch itself (recommended).

    ``pages`` is any iterable of :class:`omr.loader.Page`.
    """
    rolls: list[np.ndarray] = []
    blocks: list[list[np.ndarray]] = []
    qsets: list[np.ndarray] = []
    align: np.ndarray | None = None
    align_score = 0.0
    for page in pages:
        reg = register_sheet(page.image, tpl, cfg)
        if reg.failed:
            continue
        if reg.score > align_score:
            align, align_score = reg.warped, reg.score
        r, b, q = raw_fills(reg.warped, tpl, cfg)
        rolls.append(r)
        blocks.append(b)
        if q is not None:
            qsets.append(q)
        if len(rolls) >= max_sheets:
            break
    if len(rolls) < MIN_SHEETS:
        return None
    roll_base = np.median(np.stack(rolls, axis=0), axis=0)
    block_base = [
        np.median(np.stack([b[i] for b in blocks], axis=0), axis=0)
        for i in range(len(blocks[0]))
    ]
    # A roll row prints one digit across its 8 columns; a question column
    # prints one letter down its 25 rows. Pool along the line that shares a
    # glyph when a median turns out to be a mark rather than pre-printing.
    cap = cfg.filled_threshold
    roll_base, repaired = _repair(roll_base, cap, pool_axis=1)
    fixed_blocks = []
    for b in block_base:
        b, n = _repair(b, cap, pool_axis=0, period=tpl.row_shading_period)
        repaired += n
        fixed_blocks.append(b)
    # The SET row: one bubble per paper, and a batch can be mostly one set,
    # so a median may be a mark - the same repair applies.
    qset_base = None
    if qsets:
        qset_base, n = _repair(np.median(np.stack(qsets, axis=0), axis=0),
                               cap, pool_axis=1)
        repaired += n
    # Only a sheet that registered cleanly is worth matching others against.
    return Reference(roll_base, fixed_blocks, len(rolls),
                     f"median of {len(rolls)} sheets", repaired,
                     align if align_score >= 0.95 else None, qset_base)


def from_blank_sheet(img: np.ndarray, tpl: Template, cfg: Config) -> Reference | None:
    """Learn baselines from one unmarked copy of the sheet.

    Simpler, but less robust than :func:`from_pages`: a single sheet carries
    its own registration error into every baseline.
    """
    reg = register_sheet(img, tpl, cfg)
    if reg.failed:
        return None
    roll, blocks, qset = raw_fills(reg.warped, tpl, cfg)
    # An unmarked form should trip nothing here; the guard catches the case
    # where the "blank" sheet handed in was not actually blank.
    cap = cfg.filled_threshold
    roll, repaired = _repair(roll, cap, pool_axis=1)
    fixed = []
    for b in blocks:
        b, n = _repair(b, cap, pool_axis=0, period=tpl.row_shading_period)
        repaired += n
        fixed.append(b)
    return Reference(roll, fixed, 1, "blank sheet", repaired, qset=qset)


class SelfBaseline:
    """Baseline estimated from a single sheet, with no batch to learn from.

    Within one question row at most one of the four bubbles is marked, so the
    *median* of the row is by definition an unmarked bubble - which makes it a
    usable estimate of the pre-printed ink for that row. Likewise each
    roll-number column has one mark among ten, so its median is unmarked.

    Less precise than :class:`Reference` (it cannot see that the printed "d"
    carries more ink than the printed "a"), but it needs nothing but the sheet
    in front of it. Used when reading a master answer sheet on its own.
    """

    source = "self-calibrated (single sheet)"
    n_sheets = 1

    @staticmethod
    def _sub(fills: np.ndarray, base: np.ndarray) -> np.ndarray:
        head = np.maximum(1.0 - base, 0.15)
        return np.clip((fills - base) / head, 0.0, 1.0)

    def __init__(self, cfg: Config | None = None) -> None:
        # Pre-printing can never be as dark as a filled bubble; anything above
        # this is a mark that leaked into the median (an over-marked row of
        # four can do it) and must not be subtracted.
        self.cap = (cfg or Config()).filled_threshold

    def correct_roll(self, fills: np.ndarray) -> np.ndarray:
        # fills: (rows=10, cols=8); one mark per column -> median down a column
        base = np.median(fills, axis=0, keepdims=True)
        return self._sub(fills, np.minimum(base, self.cap))

    def correct_block(self, i: int, fills: np.ndarray) -> np.ndarray:
        # fills: (rows=25, cols=4); one mark per row -> median across a row
        base = np.median(fills, axis=1, keepdims=True)
        return self._sub(fills, np.minimum(base, self.cap))


def summarise(ref) -> str:
    if isinstance(ref, SelfBaseline):
        return f"baseline: {ref.source}"
    allv = np.concatenate([ref.roll.ravel()] + [b.ravel() for b in ref.blocks])
    note = ""
    if getattr(ref, "repaired", 0):
        note = (f"; {ref.repaired} bubble(s) re-estimated - the sample marked "
                f"them near-unanimously")
    return (f"baseline ink: mean {allv.mean():.3f}  median {np.median(allv):.3f}  "
            f"max {allv.max():.3f}  ({ref.source}{note})")
