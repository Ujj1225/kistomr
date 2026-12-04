"""Sheet profiles: the settings and geometry for each printed answer sheet.

A profile pairs a :class:`Config` with a :class:`Template`. Most of what
differs between two printed sheets is geometry (the template), but a few
reading settings belong to the sheet too: how many digits the number block
has, whether a second print run exists, and how big the corner marks are.
"""
from __future__ import annotations

from .config import Config
from .template import Template, kist_template, purbanchal_template


def kist_config() -> Config:
    cfg = Config()
    cfg.roll_digits = 5
    cfg.roll_rows = 10
    cfg.roll_row_digits = [0, 1, 2, 3, 4, 5, 6, 7, 8, 9]
    # Only one print of the KIST sheet is known. The alternate-row-order
    # rescue exists for the two Purbanchal print runs and must not be applied
    # to a sheet that never had a second print.
    cfg.roll_row_digits_alt = []
    # The corner marks are solid squares (extent ~0.93). A filled bubble is
    # an ellipse (extent 0.72-0.76 measured the same way) of about the same area, so the extent floor is
    # what keeps a heavily marked bubble from being taken for a corner. The
    # timing-ladder squares between the corners are ~1/12 the area of a
    # corner and the area floor drops them.
    cfg.fiducial_min_extent = 0.80
    cfg.fiducial_min_area_ratio = 0.00012
    # The alternate rows of the answer grid are shaded pale blue. Measured on
    # the blank scan after normalisation: shading 174, paper 255, printed
    # letters inside the bubbles down to ~116. Pen ink is darker still, so
    # the cut is held at 150 - below the shading, above any real mark.
    cfg.otsu_ceiling = 150
    # More than one bubble in a question is wrong (scores 0, rule R4) - the
    # KIST sheet itself tells candidates so ("mark more than one answer ...
    # will be considered invalid"). It is counted in the Multi column but
    # does not send the sheet to review. A dark mark next to a faint one is
    # not this case: that is AMBIGUOUS and still goes to a human.
    cfg.review_on_multi = False
    # Measured: real pen marks read at full fill (1.00), both bubbles of a
    # real double mark too; faint strays and erasures 0.30-0.63. Only two
    # clearly filled bubbles count as a double mark.
    cfg.multi_min_fill = 0.85
    # The handwriting model was trained on the Purbanchal name boxes; the
    # KIST name row is laid out differently. Keep the crop, skip the read.
    cfg.read_name = False
    # The user (2026-12-04): give one result for every sheet; note unclear
    # questions in the report instead of sending the sheet to review. Only an
    # unclear symbol number goes to review.
    cfg.guess_unclear = True
    return cfg


PROFILES = {
    "kist": ("KIST College & SS answer sheet", kist_config, kist_template),
    "purbanchal": ("Purbanchal University OMR sheet", Config, purbanchal_template),
}
DEFAULT = "kist"


def load_profile(name: str = DEFAULT) -> tuple[Config, Template]:
    try:
        _, make_cfg, make_tpl = PROFILES[name]
    except KeyError:
        raise ValueError(f"unknown sheet '{name}'. Known: {', '.join(PROFILES)}")
    return make_cfg(), make_tpl()
