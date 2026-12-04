"""Ink separation and image normalisation.

The Purbanchal sheet is pre-printed in magenta/pink; students mark with a
black (or blue) ball pen. Measured on a real sheet:

    pre-printed pink   R=226..254  G=181..234   -> bright in RED
    white paper        R=254       G=254
    black pen ink      R<90        G<90         -> dark in RED

So the **red channel** is a near-perfect pen-ink isolator: every printed
bubble ring, shaded band and heading vanishes, and only the student's mark
survives. Plain greyscale would read the pink shaded bands as ~30% fill and
poison the density measurement.

If a sheet is scanned in greyscale (no colour information) we degrade
gracefully to CLAHE-normalised greyscale and raise a warning, because
fill-density accuracy drops materially in that mode.
"""
from __future__ import annotations

import cv2
import numpy as np

from .config import Config


def is_colour(img: np.ndarray) -> bool:
    """True when the image carries real colour (not a greyscale-in-BGR scan)."""
    if img.ndim != 3 or img.shape[2] != 3:
        return False
    # Sample sparsely; a greyscale scan has B==G==R everywhere.
    s = img[::8, ::8].astype(np.int16)
    spread = np.abs(s[..., 2] - s[..., 1]).mean() + np.abs(s[..., 1] - s[..., 0]).mean()
    return bool(spread > 3.0)


def pen_channel(img: np.ndarray, cfg: Config) -> np.ndarray:
    """Single-channel image where student pen ink is dark and print is light."""
    if img.ndim == 2:
        return img
    if cfg.use_red_channel and is_colour(img):
        if print_hue(img) == "blue":
            # On a blue-printed sheet the red channel turns the printing dark
            # - the pale shaded rows (R~190) binarise as solid ink. The
            # brightest channel keeps them pale (~217) while black pen stays
            # dark everywhere and blue pen stays dark in red and green. The
            # printed letters inside each bubble remain visible either way;
            # those are taken out by the per-bubble baseline (reference.py).
            return img.max(axis=2)
        # OpenCV is BGR -> index 2 is red.
        return img[:, :, 2]
    return cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)


def print_channel(img: np.ndarray) -> np.ndarray:
    """Map of the *pre-printed* pink ink (bright where the sheet is printed).

    Used to locate the printed bubble lattice during calibration, entirely
    independently of whatever the student wrote.
    """
    if img.ndim == 2:
        return cv2.bitwise_not(img)
    b, g, r = cv2.split(img)
    if print_hue(img) == "blue":
        # Blue print (KIST): blue high, red low. White paper (b==r) and black
        # ink (b==r==low) both drop out, as with magenta below.
        return cv2.subtract(b, r)
    # Magenta: red high, green low. Difference isolates it from both white
    # paper (r==g) and black ink (r==g==low).
    return cv2.subtract(r, g)


def print_hue(img: np.ndarray) -> str:
    """'magenta' or 'blue': which colour this sheet is pre-printed in.

    Decided from the page itself, so one build reads both the pink
    Purbanchal sheet and the blue KIST sheet. Measured over the whole page the
    printing outweighs any pen marks by a wide margin: on a pink sheet red
    exceeds green across all the printing while blue barely exceeds red, and a
    blue sheet is the reverse.
    """
    if img.ndim != 3:
        return "magenta"
    s = img[::6, ::6].astype(np.int16)
    b, g, r = s[..., 0], s[..., 1], s[..., 2]
    magenta = np.clip(r - g, 0, None).sum()
    blue = np.clip(b - r, 0, None).sum()
    return "blue" if blue > 1.5 * magenta else "magenta"


def ring_mask(img: np.ndarray) -> np.ndarray:
    """Isolate the *thin* printed structures (bubble rings) from flat areas.

    The sheet shades alternate bands of five rows in solid pink. Those bands
    contain far more pink pixels than the rings do, so any alignment objective
    based on raw pink area is maximised by sliding the grid into a shaded band
    rather than onto the bubbles.

    A morphological top-hat removes everything wider than the kernel - the
    shaded bands, the headings, the panel fills - and keeps only thin strokes,
    which on this sheet means the bubble outlines. That gives grid refinement
    a sharp, correct optimum.
    """
    pm = print_channel(img)
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (13, 13))
    thin = cv2.morphologyEx(pm, cv2.MORPH_TOPHAT, k)
    # The cut of 18 suits a crisp scan (ring strokes reach ~40-50 above the
    # paper). A soft or slightly blurred scan prints the same rings at 20-25,
    # and a fixed 18 then loses most of them, so a correctly aligned sheet
    # fails verification. Scale the cut to this scan's strongest strokes;
    # never above 18 (crisp scans unchanged), never below 8 (noise).
    strong = float(np.percentile(thin, 99.5))
    cut = int(min(18.0, max(8.0, 0.45 * strong)))
    _, m = cv2.threshold(thin, cut, 255, cv2.THRESH_BINARY)
    return m


def normalise(chan: np.ndarray, cfg: Config) -> np.ndarray:
    """Local contrast normalisation, robust to uneven ADF illumination."""
    clahe = cv2.createCLAHE(
        clipLimit=cfg.clahe_clip, tileGridSize=(cfg.clahe_grid, cfg.clahe_grid)
    )
    return clahe.apply(chan)


def binarise(chan: np.ndarray, cfg: Config) -> np.ndarray:
    """Binary ink mask (255 = ink) combining global Otsu with a local pass.

    Otsu fixes the global pen-darkness level per sheet; the adaptive pass
    rescues locally faint marks. We take the *intersection-biased* union:
    adaptive alone over-detects paper texture, Otsu alone misses light pens.
    """
    blur = cv2.GaussianBlur(chan, (3, 3), 0)
    t, otsu = cv2.threshold(blur, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    ceiling = getattr(cfg, "otsu_ceiling", None)
    if ceiling is not None and t > ceiling:
        # A lightly marked sheet has too little pen ink for Otsu to find: it
        # splits paper from the pale printed shading instead, and every bubble
        # in a shaded row turns into solid "ink". Never let the cut sit above
        # a level that pen ink always clears and the shading never reaches.
        _, otsu = cv2.threshold(blur, ceiling, 255, cv2.THRESH_BINARY_INV)
    adap = cv2.adaptiveThreshold(
        blur, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, 41, 12
    )
    mask = cv2.bitwise_and(otsu, adap)
    # Recover solid cores that the adaptive pass eroded at the centre of a
    # heavily filled bubble.
    mask = cv2.bitwise_or(mask, cv2.erode(otsu, np.ones((3, 3), np.uint8), iterations=1))
    return cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((2, 2), np.uint8))


def dark_mask(img: np.ndarray, thresh: int = 100) -> np.ndarray:
    """Mask of pixels dark in *all* channels - used for fiducial discs."""
    gray = img if img.ndim == 2 else cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    gray = cv2.GaussianBlur(gray, (3, 3), 0)
    _, m = cv2.threshold(gray, thresh, 255, cv2.THRESH_BINARY_INV)
    return m


def prepare(img: np.ndarray, cfg: Config) -> tuple[np.ndarray, np.ndarray, bool]:
    """Return (ink_mask, normalised_channel, was_colour)."""
    colour = is_colour(img)
    chan = pen_channel(img, cfg)
    norm = normalise(chan, cfg)
    return binarise(norm, cfg), norm, colour
