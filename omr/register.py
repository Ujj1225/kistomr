"""Sheet registration: fiducial detection, homography warp, orientation.

Pipeline per sheet:

  1. Find the four solid black fiducial discs the sheet prints just inside the
     timing-mark ladders.
  2. Solve a homography onto the canonical frame -> removes ADF skew (1-5 deg),
     translation, scale and any residual perspective in one step.
  3. Verify the result by *lattice matching*: project all 480 expected bubble
     centres and check that printed pink ink actually sits there. This is the
     single most important safety net - it catches a mis-registered sheet
     before it can silently produce 100 wrong answers.
  4. If verification fails, retry at 180 deg (ADF sheets get fed upside down),
     then fall back to ORB feature matching, then to page-contour detection.

Anything that still fails verification is refused, never guessed.
"""
from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np

from .config import Config
from .preprocess import dark_mask, print_channel, ring_mask
from .template import Template


@dataclass
class Registration:
    warped: np.ndarray          # canonical-frame colour image
    score: float                # lattice match confidence 0..1
    method: str                 # fiducial | fiducial180 | orb | contour | none
    rotation: int               # degrees applied before warping
    ok: bool
    thresh: int = 100           # corner-square darkness cut that found the fiducials

    @property
    def failed(self) -> bool:
        return not self.ok


# ---------------------------------------------------------------- fiducials
def find_fiducial_candidates(img: np.ndarray, cfg: Config, thresh: int = 100
                             ) -> list[tuple[float, float, float]]:
    """Locate solid, genuinely *circular* dark discs. Returns (x, y, area).

    Circularity (4*pi*A / P^2) is the discriminator that matters here: the
    sheet also prints rectangular timing marks down both edges, and those sit
    further out than the fiducials, so a naive corner-extreme search picks them
    instead. A disc scores ~1.0, a square ~0.79, a timing bar lower still.
    """
    m = dark_mask(img, thresh)
    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    cnts, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    area_img = img.shape[0] * img.shape[1]
    lo = cfg.fiducial_min_area_ratio * area_img
    hi = cfg.fiducial_max_area_ratio * area_img
    out: list[tuple[float, float, float]] = []
    for c in cnts:
        a = cv2.contourArea(c)
        if not (lo < a < hi):
            continue
        peri = cv2.arcLength(c, True)
        if peri <= 0:
            continue
        circ = 4.0 * np.pi * a / (peri * peri)
        if circ < cfg.fiducial_min_circularity:
            continue
        x, y, w, h = cv2.boundingRect(c)
        if w == 0 or h == 0 or not (0.72 < w / h < 1.40):
            continue
        if a / float(w * h) < cfg.fiducial_min_extent:   # solid, not a glyph
            continue
        M = cv2.moments(c)
        if M["m00"] <= 0:
            continue
        out.append((M["m10"] / M["m00"], M["m01"] / M["m00"], float(a)))
    return out


def _quad_score(quad: np.ndarray, want_ratio: float) -> float:
    """How well 4 points form the expected fiducial rectangle. Lower = better."""
    w_top = np.linalg.norm(quad[1] - quad[0])
    w_bot = np.linalg.norm(quad[2] - quad[3])
    h_l = np.linalg.norm(quad[3] - quad[0])
    h_r = np.linalg.norm(quad[2] - quad[1])
    d1 = np.linalg.norm(quad[2] - quad[0])
    d2 = np.linalg.norm(quad[3] - quad[1])
    if min(w_top, w_bot, h_l, h_r) < 1e-3:
        return 1e9
    # opposite sides equal, diagonals equal, aspect ratio as printed
    side_err = abs(w_top - w_bot) / max(w_top, w_bot) + abs(h_l - h_r) / max(h_l, h_r)
    diag_err = abs(d1 - d2) / max(d1, d2)
    ratio = ((h_l + h_r) / 2.0) / ((w_top + w_bot) / 2.0)
    ratio_err = abs(ratio - want_ratio) / want_ratio
    return side_err + diag_err + 2.0 * ratio_err


def _order_quad(pts: np.ndarray) -> np.ndarray:
    """Order 4 points TL, TR, BR, BL using angle about their centroid."""
    c = pts.mean(axis=0)
    ang = np.arctan2(pts[:, 1] - c[1], pts[:, 0] - c[0])
    idx = np.argsort(ang)                      # counter-clockwise from -pi
    p = pts[idx]
    # rotate so the first point is the top-left-most
    start = int(np.argmin(p[:, 0] + p[:, 1]))
    return np.roll(p, -start, axis=0)


def expected_ratio(tpl: Template, cfg: Config) -> float:
    f = np.array(tpl.fiducials, np.float64)
    w = (f[:, 0].max() - f[:, 0].min()) * cfg.warp_width
    h = (f[:, 1].max() - f[:, 1].min()) * cfg.warp_height
    return h / w if w else 1.0


def quad_hypotheses(
    cands: list[tuple[float, float, float]], img_shape: tuple[int, int],
    tpl: Template | None = None, cfg: Config | None = None, k: int = 10,
) -> list[np.ndarray]:
    """Choose the 4 discs that actually form the page's fiducial rectangle.

    Candidates are first grouped by similar area (the four fiducials are
    printed the same size), then every 4-subset of the convex hull is scored
    against the expected rectangle model and the best is taken. This survives
    5 degrees of ADF skew and extra dark blobs elsewhere on the page, which a
    min/max corner heuristic does not.
    """
    from itertools import combinations

    if len(cands) < 4:
        return []
    want = expected_ratio(tpl, cfg) if (tpl is not None and cfg is not None) else 1.128

    # --- keep the largest group of similarly-sized discs -------------------
    areas = np.array([c[2] for c in cands])
    best_group, best_n = None, 0
    for a in areas:
        grp = [c for c, ar in zip(cands, areas) if 0.6 * a <= ar <= 1.7 * a]
        if len(grp) > best_n:
            best_group, best_n = grp, len(grp)
    group = best_group if best_n >= 4 else cands

    pts = np.array([[c[0], c[1]] for c in group], np.float32)
    if len(pts) > 4:
        hull = cv2.convexHull(pts).reshape(-1, 2)
        pool = hull if len(hull) >= 4 else pts
    else:
        pool = pts
    if len(pool) > 14:                          # keep the search bounded
        c = pool.mean(axis=0)
        d = np.linalg.norm(pool - c, axis=1)
        pool = pool[np.argsort(d)[::-1][:14]]

    min_span = 0.25 * min(img_shape[:2])
    scored: list[tuple[float, np.ndarray]] = []
    for combo in combinations(range(len(pool)), 4):
        quad = _order_quad(pool[list(combo)])
        w_top = np.linalg.norm(quad[1] - quad[0])
        h_l = np.linalg.norm(quad[3] - quad[0])
        if min(w_top, h_l) < min_span:
            continue
        err = _quad_score(quad, want)
        if err < 0.60:
            scored.append((err, quad.astype(np.float32)))
    scored.sort(key=lambda t: t[0])
    return [q for _, q in scored[:k]]


def select_corner_quad(cands, img_shape, tpl=None, cfg=None):
    """Backwards-compatible single-best quad."""
    h = quad_hypotheses(cands, img_shape, tpl, cfg, k=1)
    return h[0] if h else None


def _match_fiducials(rough: np.ndarray, tpl: Template, cfg: Config, thresh: int = 100
                     ) -> np.ndarray | None:
    """Find the four discs sitting at the expected fiducial spots.

    Run on a roughly-aligned sheet, this is what separates a real fiducial
    from a bubble the student filled in solid: bubbles never appear within
    the search radius of a fiducial position (nearest bubble is ~147 px away
    in the canonical frame, the radius used here is 66 px).
    """
    cands = find_fiducial_candidates(rough, cfg, thresh)
    if len(cands) < 4:
        return None
    pts = np.array([[c[0], c[1]] for c in cands], np.float32)
    areas = np.array([c[2] for c in cands], np.float32)
    tol = 0.040 * cfg.warp_width
    found = []
    for fx, fy in tpl.fiducials:
        ex, ey = fx * cfg.warp_width, fy * cfg.warp_height
        d = np.hypot(pts[:, 0] - ex, pts[:, 1] - ey)
        near = np.where(d < tol)[0]
        if len(near) == 0:
            return None
        # closest wins; ties broken toward the larger disc
        best = near[np.argmin(d[near] - 0.002 * areas[near])]
        found.append(pts[best])
    return np.array(found, np.float32)


def _refined_warp(img: np.ndarray, quad: np.ndarray, tpl: Template, cfg: Config,
                  thresh: int = 100) -> tuple[np.ndarray, bool]:
    """Rough-warp by ``quad``, then snap onto the true fiducials.

    Returns (warped, refined) where ``refined`` says whether the second,
    fiducial-locked homography was applied.
    """
    dst = canonical_quad(tpl, cfg)
    H1 = cv2.getPerspectiveTransform(quad.astype(np.float32), dst)
    rough = cv2.warpPerspective(
        img, H1, (cfg.warp_width, cfg.warp_height), flags=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_CONSTANT, borderValue=(255, 255, 255))

    fid = _match_fiducials(rough, tpl, cfg, thresh)
    if fid is None:
        return rough, False
    H2 = cv2.getPerspectiveTransform(fid, dst)
    # Compose so the source is resampled exactly once.
    H = H2 @ H1
    warped = cv2.warpPerspective(
        img, H, (cfg.warp_width, cfg.warp_height), flags=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_CONSTANT, borderValue=(255, 255, 255))
    return warped, True


def canonical_quad(tpl: Template, cfg: Config) -> np.ndarray:
    return np.array(
        [[x * cfg.warp_width, y * cfg.warp_height] for x, y in tpl.fiducials],
        np.float32,
    )


def warp_with_quad(img: np.ndarray, quad: np.ndarray, tpl: Template, cfg: Config) -> np.ndarray:
    M = cv2.getPerspectiveTransform(quad.astype(np.float32), canonical_quad(tpl, cfg))
    return cv2.warpPerspective(
        img, M, (cfg.warp_width, cfg.warp_height),
        flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_CONSTANT,
        borderValue=(255, 255, 255),
    )


# ------------------------------------------------------- lattice verification
def lattice_match_score(warped: np.ndarray, tpl: Template, cfg: Config) -> float:
    """Fraction of expected bubble centres that sit on printed pink ink.

    A correctly registered sheet scores ~0.9+; a mis-registered or upside-down
    sheet collapses well below 0.5.
    """
    pm = print_channel(warped)
    if pm.max() < 12:            # greyscale scan: no pink signal to verify on
        return _lattice_match_grey(warped, tpl, cfg)
    return _probe(ring_mask(warped), warped, tpl, cfg)


def _ring_mask_grey(warped: np.ndarray) -> np.ndarray:
    """``ring_mask`` measured on darkness instead of print colour."""
    g = warped if warped.ndim == 2 else cv2.cvtColor(warped, cv2.COLOR_BGR2GRAY)
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (13, 13))
    thin = cv2.morphologyEx(cv2.bitwise_not(g), cv2.MORPH_TOPHAT, k)
    strong = float(np.percentile(thin, 99.5))
    cut = int(min(18.0, max(8.0, 0.45 * strong)))
    _, m = cv2.threshold(thin, cut, 255, cv2.THRESH_BINARY)
    return m


def outline_mask(warped: np.ndarray, tpl: Template, cfg: Config) -> np.ndarray:
    """The printed bubble outlines, used to lock each block of the grid on.

    Crisp colour scans use the colour mask exactly as before. On a phone-app
    or low-resolution scan the outlines come out grey and the colour mask is
    nearly empty; the grid lock then wandered by up to a third of a bubble
    and real marks read as blank. There the darkness mask is used instead,
    whichever of the two actually finds the bubble lattice.
    """
    m = ring_mask(warped)
    s = _probe(m, warped, tpl, cfg)
    if s >= 0.85:
        return m
    g = _ring_mask_grey(warped)
    return g if _probe(g, warped, tpl, cfg) > s else m


def _lattice_match_grey(warped: np.ndarray, tpl: Template, cfg: Config) -> float:
    g = warped if warped.ndim == 2 else cv2.cvtColor(warped, cv2.COLOR_BGR2GRAY)
    mask = cv2.adaptiveThreshold(
        cv2.GaussianBlur(g, (3, 3), 0), 255,
        cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, 31, 10,
    )
    return _probe(mask, warped, tpl, cfg)


def _probe(mask: np.ndarray, warped: np.ndarray, tpl: Template, cfg: Config) -> float:
    H, W = mask.shape[:2]
    grids = [tpl.roll] + list(tpl.question_blocks)
    hit = tot = 0
    for g in grids:
        rw = max(3, int(g.bubble_w * 0.5 * W * 1.05))
        rh = max(3, int(g.bubble_h * 0.5 * H * 1.05))
        for row in range(g.n_rows):
            for col in range(g.n_cols):
                cx, cy = g.centre(row, col)
                px, py = int(cx * W), int(cy * H)
                x1, y1 = max(0, px - rw), max(0, py - rh)
                x2, y2 = min(W, px + rw), min(H, py + rh)
                if x2 <= x1 or y2 <= y1:
                    tot += 1
                    continue
                patch = mask[y1:y2, x1:x2]
                # A printed ring covers a meaningful slice of the window.
                if patch.mean() > 22:
                    hit += 1
                tot += 1
    return hit / max(tot, 1)


# ------------------------------------------------------------------ fallbacks
def orb_register(
    img: np.ndarray, ref: np.ndarray, tpl: Template, cfg: Config
) -> np.ndarray | None:
    """Feature-based registration against a reference sheet image."""
    g1 = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
    g2 = cv2.cvtColor(ref, cv2.COLOR_BGR2GRAY) if ref.ndim == 3 else ref
    orb = cv2.ORB_create(cfg.orb_features)
    k1, d1 = orb.detectAndCompute(g1, None)
    k2, d2 = orb.detectAndCompute(g2, None)
    if d1 is None or d2 is None or len(k1) < 10 or len(k2) < 10:
        return None
    bf = cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=False)
    raw = bf.knnMatch(d1, d2, k=2)
    good = [m for m, n in (p for p in raw if len(p) == 2) if m.distance < 0.75 * n.distance]
    if len(good) < cfg.orb_min_matches:
        return None
    src = np.float32([k1[m.queryIdx].pt for m in good]).reshape(-1, 1, 2)
    dst = np.float32([k2[m.trainIdx].pt for m in good]).reshape(-1, 1, 2)
    M, inl = cv2.findHomography(src, dst, cv2.RANSAC, 4.0)
    if M is None or inl is None or int(inl.sum()) < cfg.orb_min_matches:
        return None
    return cv2.warpPerspective(
        img, M, (cfg.warp_width, cfg.warp_height),
        flags=cv2.INTER_CUBIC, borderValue=(255, 255, 255),
    )


def contour_register(img: np.ndarray, tpl: Template, cfg: Config) -> np.ndarray | None:
    """Last resort: find the page quadrilateral itself and warp it full-frame."""
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
    g = cv2.GaussianBlur(g, (5, 5), 0)
    edges = cv2.Canny(g, 40, 130)
    edges = cv2.dilate(edges, np.ones((3, 3), np.uint8))
    cnts, _ = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not cnts:
        return None
    c = max(cnts, key=cv2.contourArea)
    if cv2.contourArea(c) < 0.35 * img.shape[0] * img.shape[1]:
        return None
    peri = cv2.arcLength(c, True)
    ap = cv2.approxPolyDP(c, 0.02 * peri, True)
    if len(ap) != 4:
        return None
    p = ap.reshape(4, 2).astype(np.float32)
    s, d = p[:, 0] + p[:, 1], p[:, 0] - p[:, 1]
    quad = np.array([p[np.argmin(s)], p[np.argmax(d)], p[np.argmax(s)], p[np.argmin(d)]], np.float32)
    dst = np.array(
        [[0, 0], [cfg.warp_width - 1, 0],
         [cfg.warp_width - 1, cfg.warp_height - 1], [0, cfg.warp_height - 1]], np.float32
    )
    M = cv2.getPerspectiveTransform(quad, dst)
    return cv2.warpPerspective(img, M, (cfg.warp_width, cfg.warp_height),
                               flags=cv2.INTER_CUBIC, borderValue=(255, 255, 255))


# ---------------------------------------------------------------- public API
def _upright(img: np.ndarray) -> np.ndarray:
    """Rotate a landscape scan to portrait so fiducial search sees a page."""
    h, w = img.shape[:2]
    return cv2.rotate(img, cv2.ROTATE_90_CLOCKWISE) if w > h else img


def register_sheet(
    img: np.ndarray, tpl: Template, cfg: Config, reference: np.ndarray | None = None
) -> Registration:
    """Register one scan into the canonical frame, verified two ways.

    Strategy: propose several corner-quad hypotheses, and for each one warp
    roughly, then require that real fiducial discs are found at the four
    expected positions before accepting it. Only then is the lattice score
    consulted.

    Both checks are needed. The lattice score alone cannot catch a grid that
    is off by exactly one column, because the bubble lattice is periodic and a
    shifted grid lands on rings just as convincingly. The fiducial check is not
    periodic, so it pins down the absolute position.
    """
    img = _upright(img)
    best: Registration | None = None
    # Best fiducial-locked result per orientation, for the 180-degree decision.
    locked: dict[int, Registration] = {}

    # The KIST corner squares are printed blue, not black: on a phone-app scan
    # they measure ~92 grey against the default cut of 100, so a slightly
    # lighter or smaller scan loses them. Retry with lighter cuts, only when
    # no corner rectangle was locked at the darker one. Every candidate still
    # has to pass size, shape, solidity, the rectangle test and the lattice.
    passes = [(t, r, ri) for t in (100, 135, 165)
              for r, ri in ((0, img), (180, cv2.rotate(img, cv2.ROTATE_180)))]
    for thresh, rot, rimg in passes:
        if locked and thresh != 100 and thresh > min(r.thresh for r in locked.values()):
            break
        cands = find_fiducial_candidates(rimg, cfg, thresh)
        hyps = quad_hypotheses(cands, rimg.shape[:2], tpl, cfg, k=10)
        for quad in hyps:
            warped, refined = _refined_warp(rimg, quad, tpl, cfg, thresh)
            s = lattice_match_score(warped, tpl, cfg)
            if refined and s >= 0.85:
                return Registration(warped, s, "fiducial" if rot == 0 else "fiducial180",
                                    rot, True)  # crisp scan: confident, fiducial-locked
            if refined:
                # Phone "scanner" apps and low-resolution scans flatten the
                # thin bubble outlines to grey: the blue-minus-red colour
                # signal drops to ~7 against ~30 on a crisp scan, and a
                # correctly aligned sheet scored 0.15. Measured on brightness
                # instead, the same sheet scores 1.00 upright and 0.72 upside
                # down. The fiducials already pin the position, so this check
                # only has to confirm the lattice and the orientation.
                s = max(s, _lattice_match_grey(warped, tpl, cfg))
            else:
                s *= 0.80          # unverified: usable only as a last resort
            method = "fiducial" if rot == 0 else "fiducial180"
            if not refined:
                method += "-unverified"
            cand = Registration(warped, s, method, rot, s >= cfg.min_registration_score)
            if best is None or s > best.score:
                best = cand
            cand.thresh = thresh
            if refined and (rot not in locked or s > locked[rot].score):
                locked[rot] = cand

    if locked:
        # Both orientations were measured. Accept the winner only when it
        # clearly beats the other way round: a faded scan must never be read
        # upside down because neither orientation scored well.
        win = max(locked.values(), key=lambda r: r.score)
        other = locked.get(180 - win.rotation)
        margin = win.score - (other.score if other is not None else 0.0)
        if win.score >= 0.85 and margin >= 0.15:
            return win
        if other is not None and margin < 0.15:
            win.method += "-orientation-unclear"
            win.ok = False
            return win

    if best is not None and best.score >= 0.85:
        return best

    # --- fallback: ORB against a supplied reference sheet ------------------
    if reference is not None:
        for rot, rimg in ((0, img), (180, cv2.rotate(img, cv2.ROTATE_180))):
            w = orb_register(rimg, reference, tpl, cfg)
            if w is None:
                continue
            s = lattice_match_score(w, tpl, cfg) * 0.9
            if best is None or s > best.score:
                best = Registration(w, s, "orb", rot, s >= cfg.min_registration_score)

    # --- fallback: page contour ------------------------------------------
    if best is None or best.score < cfg.min_registration_score:
        for rot, rimg in ((0, img), (180, cv2.rotate(img, cv2.ROTATE_180))):
            w = contour_register(rimg, tpl, cfg)
            if w is None:
                continue
            s = lattice_match_score(w, tpl, cfg) * 0.85
            if best is None or s > best.score:
                best = Registration(w, s, "contour", rot, s >= cfg.min_registration_score)

    if best is None:
        blank = cv2.resize(img, (cfg.warp_width, cfg.warp_height))
        return Registration(blank, 0.0, "none", 0, False)

    best.ok = best.score >= cfg.min_registration_score
    return best
