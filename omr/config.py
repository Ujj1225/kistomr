"""Central configuration for the OMR pipeline.

Every tunable lives here so that scoring behaviour is auditable and
reproducible across machines (Windows / Kali Linux).
"""
from __future__ import annotations

import json
from dataclasses import dataclass, asdict, field
from pathlib import Path


@dataclass
class Config:
    # ---- Normalised coordinate frame -------------------------------------
    # Every sheet is warped into this frame before any ROI is read, so all
    # template geometry is resolution independent.
    warp_width: int = 1650
    warp_height: int = 2339
    render_dpi: int = 300  # DPI used when rasterising PDF pages

    # ---- Ink separation ---------------------------------------------------
    # The Purbanchal sheet is pre-printed in magenta/pink. In the RED channel
    # pink reads as near-white while black/blue pen stays dark, so the red
    # channel isolates the student's mark and discards all pre-printing.
    use_red_channel: bool = True
    # Pixel is "pen ink" when red-channel value falls below this after
    # local contrast normalisation (0-255). Otsu refines this per sheet.
    ink_threshold: int = 128
    # Upper bound on the global ink cut (after normalisation), or None for
    # pure Otsu. Needed on sheets with shaded rows (KIST): see binarise().
    otsu_ceiling: int | None = None
    clahe_clip: float = 2.5
    clahe_grid: int = 8

    # ---- Bubble fill decision --------------------------------------------
    filled_threshold: float = 0.45   # > 45% ink  -> definitely filled
    blank_threshold: float = 0.15    # < 15% ink  -> definitely blank
    # If exactly one option is more than half filled and no other option even
    # reaches filled_threshold, that is an unambiguous answer: accept it
    # outright without applying the margin test below.
    decisive_threshold: float = 0.50
    # A choice is only accepted when it beats the runner-up by this margin.
    # This is what protects against faint stray marks and partial erasures.
    min_margin: float = 0.12
    # Fraction of the detected bubble radius actually sampled. Sampling the
    # inner disc avoids picking up the printed ring on the boundary.
    sample_radius_ratio: float = 0.62

    # ---- Registration -----------------------------------------------------
    fiducial_min_area_ratio: float = 0.00004
    fiducial_max_area_ratio: float = 0.0025
    fiducial_min_circularity: float = 0.55
    # Minimum contour area / bounding-box area for a fiducial disc. A perfect
    # circle scores pi/4 = 0.785, and a real scanned disc lands below that once
    # anti-aliasing and paper texture have eaten its edge - measured 0.69-0.73
    # on the Epson scans. A threshold of 0.70 therefore rejected the top-left
    # disc on 6 of 7 real sheets (by 0.01), which silently downgraded them to
    # "fiducial-unverified" - registration accepted on the periodic bubble
    # lattice alone, which cannot detect a whole-column shift. Circularity and
    # aspect are the real discriminators against glyphs; this only needs to be
    # loose enough to admit a disc and tight enough to reject a bar or a cross.
    fiducial_min_extent: float = 0.62
    orb_features: int = 5000
    orb_min_matches: int = 25
    # Reject a sheet outright if registration confidence is below this.
    min_registration_score: float = 0.35

    # ---- Sheet layout -----------------------------------------------------
    num_questions: int = 100
    num_options: int = 4
    roll_digits: int = 8
    roll_rows: int = 10
    # Row order of the printed digits in the roll/symbol block, top to bottom.
    # The Purbanchal sheet prints 0,1,...,9 - verified against the scans and
    # against the published candidate list (a sheet reading 12345678 is the
    # candidate the roster names, and the number written in the boxes above
    # the bubbles agrees). Getting this list wrong does not fail loudly: every
    # sheet still reads eight clean digits, they are simply the wrong ones.
    roll_row_digits: list[int] = field(
        default_factory=lambda: [0, 1, 2, 3, 4, 5, 6, 7, 8, 9]
    )
    # The other print run of the same sheet, which numbers the roll rows
    # 1..9 then 0. Both were in circulation for the 2026 entrance and both
    # turn up in one batch - see the HICAST/NPI agriculture scans, where the
    # two prints were roughly half and half.
    #
    # Nothing on the sheet itself says which print it is, and either way the
    # reader gets eight clean, confident digits - they are simply all one
    # lower on the older print. So this order is never assumed: it is tried
    # only when the primary reading matches nobody on the candidate list and
    # this one matches somebody, which is the sheet telling us which print it
    # came from via the only outside evidence there is. Set it to [] to turn
    # that off entirely.
    roll_row_digits_alt: list[int] = field(
        default_factory=lambda: [1, 2, 3, 4, 5, 6, 7, 8, 9, 0]
    )
    option_labels: list[str] = field(default_factory=lambda: ["A", "B", "C", "D"])

    # ---- Scoring ----------------------------------------------------------
    marks_correct: float = 1.0
    marks_incorrect: float = 0.0
    marks_blank: float = 0.0
    marks_multi: float = 0.0

    # ---- Batch behaviour --------------------------------------------------
    pdf_chunk_size: int = 5      # pages rasterised per batch (memory bound)
    save_annotated: bool = True
    # Crop the handwritten name row to output/name_strips/<symbol>.jpg
    save_name_strips: bool = True
    # Transcribe the handwritten name box-by-box. The read goes in its own
    # column and is only promoted to the Name column when no roster can supply
    # one; with a roster it confirms the name and cross-checks the symbol
    # number. Silently does nothing if no classifier weights are installed.
    read_name: bool = True
    annotate_only_flagged: bool = False
    poppler_path: str | None = None   # Windows: path to poppler /bin

    # ---- Review policy ----------------------------------------------------
    # For high-stakes exams: never silently guess. Any sheet whose roll number
    # is incomplete, or that carries flagged questions, is routed to a human.
    review_on_any_flag: bool = True
    max_flags_before_review: int = 0
    # Over-marked questions are settled by rule R4 (score zero) without any
    # uncertainty on the reader's part, so in principle there is nothing for a
    # reviewer to decide. In practice there is: the common case is a candidate
    # who marked one option, scratched it out and marked another, and R4 takes
    # a mark off someone who made their final intent perfectly clear on paper.
    # For a published entrance result that is the one error worth spending
    # review time on, so these are shown to a human. The score is NOT changed
    # automatically - the sheet is put in front of someone who decides.
    review_on_multi: bool = True
    # When set, a question counts as over-marked (R4, scores 0) only if at
    # least two bubbles are filled to this level. A clear mark beside a
    # fainter one (an erasure, a stray touch) is AMBIGUOUS instead and goes
    # to a human - never silently zeroed.
    multi_min_fill: float | None = None
    # When set, an unclear answer mark (AMBIGUOUS) is not sent to review: it
    # is scored as the darkest bubble in the question, and the Remarks column
    # names the question so it can be checked. An unreadable symbol number
    # still sends the sheet to review - a wrong number gives the mark to the
    # wrong person.
    guess_unclear: bool = False

    def save(self, path: Path) -> None:
        Path(path).write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> "Config":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in known})
