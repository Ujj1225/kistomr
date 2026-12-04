"""Single-character classifier for the handwritten name boxes.

The forward pass is written in numpy rather than pulled from a deep-learning
runtime. The program ships as a frozen Windows .exe that has to run on an exam
office's machine with nothing installed, and a 200 MB tensor runtime (plus the
PyInstaller hook archaeology that comes with it) is a steep price for 400k
parameters. numpy is already a dependency, im2col convolution is a dozen lines,
and the whole model is a 1.5 MB .npz next to this file.

The weights are produced by ``tools/train_charnet.py``; batch-norm is folded
into the preceding convolution at export time so inference here is nothing but
conv / ReLU / max-pool / dense.

Accuracy is good but nowhere near good enough to publish unchecked - see
:mod:`omr.namematch` for how the read is used, and never treat the output of
this module as the candidate's name.
"""
from __future__ import annotations

from pathlib import Path

import numpy as np

ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
WEIGHTS = Path(__file__).with_name("data") / "charnet.npz"

_cache: "CharNet | None" = None
_tried = False


def _im2col(x: np.ndarray, k: int) -> np.ndarray:
    """(N,C,H,W) -> (N, C*k*k, out_h*out_w) patch matrix for a stride-1 conv."""
    n, c, h, w = x.shape
    oh, ow = h - k + 1, w - k + 1
    s = x.strides
    patches = np.lib.stride_tricks.as_strided(
        x, shape=(n, c, k, k, oh, ow),
        strides=(s[0], s[1], s[2], s[3], s[2], s[3]), writeable=False)
    return patches.reshape(n, c * k * k, oh * ow)


class CharNet:
    """Frozen conv net: 3 conv blocks, 2 dense layers, 26 letter classes."""

    def __init__(self, weights: dict[str, np.ndarray]):
        self.w = {k: np.asarray(v, dtype=np.float32) for k, v in weights.items()}
        # Normalisation is whatever the training run measured, not a constant:
        # re-centring the glyphs shifts the mean away from EMNIST's published
        # figure, and inference has to match the training distribution exactly.
        self.mean = float(weights.get("mean", 0.1736))
        self.std = float(weights.get("std", 0.3317)) or 1.0
        self.classes = ALPHABET

    # ---- layers ----------------------------------------------------------
    @staticmethod
    def _conv(x: np.ndarray, w: np.ndarray, b: np.ndarray, pad: int = 1):
        if pad:
            x = np.pad(x, ((0, 0), (0, 0), (pad, pad), (pad, pad)))
        n, _, h, ww = x.shape
        k = w.shape[-1]
        cols = _im2col(x, k)                              # (N, C*k*k, L)
        flat = w.reshape(w.shape[0], -1)                  # (F, C*k*k)
        out = np.einsum("fc,ncl->nfl", flat, cols, optimize=True)
        out += b[None, :, None]
        return out.reshape(n, w.shape[0], h - k + 1, ww - k + 1)

    @staticmethod
    def _pool2(x: np.ndarray) -> np.ndarray:
        n, c, h, w = x.shape
        h2, w2 = h - h % 2, w - w % 2
        x = x[:, :, :h2, :w2].reshape(n, c, h2 // 2, 2, w2 // 2, 2)
        return x.max(axis=(3, 5))

    # ---- inference -------------------------------------------------------
    def predict(self, glyphs: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Classify a stack of glyphs.

        ``glyphs`` is (N, 28, 28) uint8 with ink at 255. Returns the predicted
        character indices and the softmax probability of each winner.
        """
        x = glyphs.astype(np.float32) / 255.0
        x = (x - self.mean) / self.std
        x = x[:, None, :, :]
        for i in (1, 2, 3):
            x = self._conv(x, self.w[f"c{i}w"], self.w[f"c{i}b"])
            np.maximum(x, 0, out=x)
            x = self._pool2(x)
        x = x.reshape(x.shape[0], -1)
        x = x @ self.w["f1w"].T + self.w["f1b"]
        np.maximum(x, 0, out=x)
        x = x @ self.w["f2w"].T + self.w["f2b"]
        x -= x.max(axis=1, keepdims=True)
        np.exp(x, out=x)
        x /= x.sum(axis=1, keepdims=True)
        idx = x.argmax(axis=1)
        return idx, x[np.arange(len(idx)), idx]


def load() -> CharNet | None:
    """Return the bundled classifier, or None when no weights are installed.

    Missing weights are not an error: everything else about the program works
    without them, and the name row simply stays un-transcribed the way it was
    before this feature existed.
    """
    global _cache, _tried
    if _cache is not None or _tried:
        return _cache
    _tried = True
    if not WEIGHTS.exists():
        return None
    try:
        with np.load(WEIGHTS, allow_pickle=False) as z:
            data = {k: z[k] for k in z.files}
        classes = data.pop("classes_utf8", None)
        net = CharNet(data)
        if classes is not None:
            net.classes = bytes(classes).decode("utf-8")
        _cache = net
    except Exception:
        return None
    return _cache


def available() -> bool:
    return load() is not None
