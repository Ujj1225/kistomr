"""Sheet geometry template.

All coordinates are stored **normalised** to [0, 1] against the warped frame,
so a template is independent of scan DPI and of the warp resolution chosen in
:class:`omr.config.Config`.

The default template describes the Purbanchal University OMR ANSWER SHEET:

  * Roll number block: 8 columns x 10 rows, printed 1,2,...,9,0 top-to-bottom.
  * Answers: 100 questions in 4 vertical blocks of 25 (1-25, 26-50, 51-75,
    76-100). Each block of 25 is printed as 5 visual bands of 5 rows with a
    gap between bands.

These numbers are a *prior*. At runtime :mod:`omr.grid` locates the actual
printed bubble lattice on each sheet and snaps the template to it, so small
template error is self-correcting.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, asdict, field
from pathlib import Path


@dataclass
class BandedGrid:
    """A lattice of bubbles, optionally split into vertical bands.

    ``x0``/``y0`` are the centre of the first (top-left) bubble.
    Row *i* sits at ``y0 + (i // rows_per_band) * band_pitch
                        + (i % rows_per_band) * row_pitch``.
    Setting ``rows_per_band`` equal to the row count yields a plain grid.
    """

    x0: float
    y0: float
    col_pitch: float
    row_pitch: float
    n_cols: int
    n_rows: int
    rows_per_band: int = 0        # 0 -> no banding
    band_pitch: float = 0.0       # top-of-band to top-of-next-band
    bubble_w: float = 0.014       # normalised bubble width
    bubble_h: float = 0.0098      # normalised bubble height

    def __post_init__(self) -> None:
        if not self.rows_per_band:
            self.rows_per_band = self.n_rows
        if not self.band_pitch:
            self.band_pitch = self.row_pitch * self.rows_per_band

    def centre(self, row: int, col: int) -> tuple[float, float]:
        band, within = divmod(row, self.rows_per_band)
        x = self.x0 + col * self.col_pitch
        y = self.y0 + band * self.band_pitch + within * self.row_pitch
        return x, y

    def centres(self) -> list[list[tuple[float, float]]]:
        return [
            [self.centre(r, c) for c in range(self.n_cols)]
            for r in range(self.n_rows)
        ]

    def bounds(self, pad: float = 0.012) -> tuple[float, float, float, float]:
        """Axis-aligned normalised bounding box (x1, y1, x2, y2) of the grid."""
        pts = [p for row in self.centres() for p in row]
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        return (
            min(xs) - self.bubble_w / 2 - pad,
            min(ys) - self.bubble_h / 2 - pad,
            max(xs) + self.bubble_w / 2 + pad,
            max(ys) + self.bubble_h / 2 + pad,
        )

    def shifted(self, dx: float, dy: float) -> "BandedGrid":
        g = BandedGrid(**asdict(self))
        g.x0 += dx
        g.y0 += dy
        return g


@dataclass
class Template:
    name: str = "purbanchal_university_100q"
    # Expected fiducial centres (normalised) in TL, TR, BR, BL order. The
    # sheet prints four solid black discs just inside the timing-mark ladders.
    fiducials: list[tuple[float, float]] = field(
        default_factory=lambda: [
            (0.0506, 0.2395),
            (0.9504, 0.2395),
            (0.9504, 0.9575),
            (0.0506, 0.9575),
        ]
    )
    roll: BandedGrid = field(
        default_factory=lambda: BandedGrid(
            x0=0.1115, y0=0.2854,
            col_pitch=0.041039, row_pitch=0.014916,
            n_cols=8, n_rows=10,
            bubble_w=0.01455, bubble_h=0.01026,
        )
    )
    # One grid per block of 25 questions.
    question_blocks: list[BandedGrid] = field(
        default_factory=lambda: [
            BandedGrid(
                x0=x0, y0=0.50820,
                col_pitch=0.041026, row_pitch=0.015030,
                n_cols=4, n_rows=25,
                rows_per_band=5, band_pitch=0.090450,
                bubble_w=0.01455, bubble_h=0.01026,
            )
            for x0 in (0.11220, 0.33740, 0.56120, 0.78650)
        ]
    )
    questions_per_block: int = 25
    # Handwritten name row (x1, y1, x2, y2, normalised). There are no bubbles
    # here - the candidate writes letters into boxes - so it cannot be read by
    # mark recognition. It is cropped out as an image for human verification.
    name_strip: tuple[float, float, float, float] = (0.125, 0.193, 0.920, 0.231)
    # One row of "Question SET" bubbles (A-D), when the sheet prints one. The
    # set says which answer key the candidate's paper was printed for.
    set_grid: BandedGrid | None = None
    # The boxes the candidate writes the card/symbol number into, above the
    # bubbles. Cropped next to the name so a reviewer sees the number as
    # written beside the number as bubbled.
    card_strip: tuple[float, float, float, float] | None = None
    # Answer rows repeat their printed shading every N rows (KIST: 2, plain
    # and shaded alternately). 0/1 = no such pattern. Used when a bubble's
    # baseline has to be estimated from its neighbours (reference._repair).
    row_shading_period: int = 0

    # ---- serialisation ----------------------------------------------------
    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "fiducials": [list(p) for p in self.fiducials],
            "roll": asdict(self.roll),
            "question_blocks": [asdict(b) for b in self.question_blocks],
            "questions_per_block": self.questions_per_block,
            "name_strip": list(self.name_strip),
            "set_grid": asdict(self.set_grid) if self.set_grid else None,
            "card_strip": list(self.card_strip) if self.card_strip else None,
            "row_shading_period": self.row_shading_period,
        }

    def save(self, path: Path) -> None:
        Path(path).write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")

    @classmethod
    def from_dict(cls, d: dict) -> "Template":
        return cls(
            name=d.get("name", "custom"),
            fiducials=[tuple(p) for p in d["fiducials"]],
            roll=BandedGrid(**d["roll"]),
            question_blocks=[BandedGrid(**b) for b in d["question_blocks"]],
            questions_per_block=d.get("questions_per_block", 25),
            name_strip=tuple(d.get("name_strip", (0.125, 0.193, 0.920, 0.231))),
            set_grid=BandedGrid(**d["set_grid"]) if d.get("set_grid") else None,
            card_strip=tuple(d["card_strip"]) if d.get("card_strip") else None,
            row_shading_period=int(d.get("row_shading_period", 0)),
        )

    @classmethod
    def load(cls, path: Path) -> "Template":
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))

    # ---- convenience ------------------------------------------------------
    def question_location(self, q_index: int) -> tuple[BandedGrid, int]:
        """Map a 0-based question index to (block grid, row within block)."""
        blk, row = divmod(q_index, self.questions_per_block)
        return self.question_blocks[blk], row

    @property
    def n_questions(self) -> int:
        return len(self.question_blocks) * self.questions_per_block


def purbanchal_template() -> Template:
    """The Purbanchal University sheet the scanner was first built for."""
    return Template()


# KIST College & SS answer sheet, measured on a blank scan (KIST College.jpg,
# 1700x2331) warped into the 1650x2339 canonical frame. Pitches are fitted to
# every bubble of each grid; the largest residual was under 1.5 px.
#
#   * four solid squares at the page corners are the fiducials (the small
#     squares between them are a timing ladder and are too small to qualify);
#   * Card Number: 5 columns x 10 rows printed 0..9 top to bottom;
#   * Question SET: printed (x 737-891, y 925 px) but not used - one key;
#   * 100 questions in 4 columns of 25, no banding (alternate rows are
#     shaded, but the pitch is uniform).
_KIST_BUBBLE_W = 29 / 1650
_KIST_BUBBLE_H = 24 / 2339
_KIST_COL = 51.25 / 1650
_KIST_ROW = 43.155 / 2339


def kist_template() -> Template:
    return Template(
        name="kist_college_100q",
        fiducials=[(0.1044, 0.0430), (0.9432, 0.0430),
                   (0.9432, 0.9288), (0.1044, 0.9288)],
        roll=BandedGrid(
            x0=275.1 / 1650, y0=575.7 / 2339,
            col_pitch=51.33 / 1650, row_pitch=43.17 / 2339,
            n_cols=5, n_rows=10,
            bubble_w=_KIST_BUBBLE_W, bubble_h=_KIST_BUBBLE_H,
        ),
        question_blocks=[
            BandedGrid(
                x0=x0 / 1650, y0=1050.8 / 2339,
                col_pitch=_KIST_COL, row_pitch=_KIST_ROW,
                n_cols=4, n_rows=25,
                bubble_w=_KIST_BUBBLE_W, bubble_h=_KIST_BUBBLE_H,
            )
            for x0 in (326.2, 634.4, 942.0, 1249.7)
        ],
        questions_per_block=25,
        # Measured on a filled scan: name boxes x 245-1595, y 415-460 px;
        # written card-number boxes x 245-510, y 510-555 px.
        name_strip=(0.143, 0.174, 0.970, 0.200),
        card_strip=(0.143, 0.215, 0.312, 0.240),
        row_shading_period=2,
        # The sheet prints a "Question SET" row, but KIST does not use sets:
        # every sheet is marked against the one answer key, so it is not read.
        set_grid=None,
    )


def default_template() -> Template:
    """The sheet this build reads: KIST College & SS."""
    return kist_template()
