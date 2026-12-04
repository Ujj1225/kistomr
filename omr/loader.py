"""Input handling for ADF output: multi-page PDF or a folder of scans.

Memory is the constraint at 850 pages: a full A4 page at 300 DPI decodes to
~26 MB as BGR. Rasterising the whole PDF at once would need >20 GB, so pages
are converted in small chunks and yielded one at a time. Peak RSS stays around
``pdf_chunk_size`` pages regardless of batch size.

Cross-platform notes
--------------------
* All paths go through :class:`pathlib.Path`.
* PDFs are rendered with **PyMuPDF** when available. PyMuPDF is a self-
  contained wheel, so a frozen .exe can open PDFs with nothing installed on
  the machine.
* If PyMuPDF is missing we fall back to pdf2image, which needs the external
  poppler binaries (system ``pdftoppm`` on Linux, ``poppler_path`` on Windows).
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

import cv2
import numpy as np

from .config import Config

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".webp"}


def _pymupdf():
    """Return the PyMuPDF module under either of its import names, or None."""
    try:
        import pymupdf
        return pymupdf
    except ImportError:
        try:
            import fitz
            return fitz
        except ImportError:
            return None


@dataclass
class Page:
    index: int          # 0-based position in the batch
    name: str           # stable identifier used in reports
    image: np.ndarray   # BGR
    digest: str = ""    # content hash - two pages with the same digest are
                        # byte-for-byte the same scan (see _digest_*)


def _digest_bytes(data: bytes) -> str:
    """Content hash of a scan. blake2b is ~3x faster than sha256 here."""
    return hashlib.blake2b(data, digest_size=16).hexdigest()


def _digest_file(path: Path) -> str:
    """Hash the file on disk - cheaper than hashing the decoded image.

    A 1.4 MB JPEG hashes in ~1 ms; the 26 MB array it decodes to takes ~50 ms,
    which over 850 sheets is the difference between nothing and most of a
    minute. Re-encoding the same scan to a different file size changes the
    digest, but that is not what "the same file twice" means in practice.
    """
    h = hashlib.blake2b(digest_size=16)
    try:
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
    except OSError:
        return ""
    return h.hexdigest()


def natural_key(s: str) -> list:
    """Sort 'scan2' before 'scan10' the way a human expects."""
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


def list_images(folder: Path) -> list[Path]:
    files = [p for p in Path(folder).iterdir()
             if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES]
    return sorted(files, key=lambda p: natural_key(p.name))


def _imread_unicode(path: Path) -> np.ndarray | None:
    """cv2.imread fails on non-ASCII paths on Windows; go through numpy."""
    try:
        data = np.fromfile(str(path), dtype=np.uint8)
        if data.size == 0:
            return None
        return cv2.imdecode(data, cv2.IMREAD_COLOR)
    except Exception:
        return None


def count_pages(source: Path, cfg: Config) -> int:
    """Number of pages/images without decoding them."""
    src = Path(source)
    if src.is_dir():
        return len(list_images(src))
    if src.suffix.lower() == ".pdf":
        mu = _pymupdf()
        if mu is not None:
            with mu.open(str(src)) as doc:
                return doc.page_count
        from pdf2image import pdfinfo_from_path
        info = pdfinfo_from_path(str(src), poppler_path=cfg.poppler_path)
        return int(info["Pages"])
    return 1 if src.suffix.lower() in IMAGE_SUFFIXES else 0


def iter_pages(source: Path, cfg: Config) -> Iterator[Page]:
    """Yield pages one at a time, decoding lazily and in bounded chunks."""
    src = Path(source)

    if src.is_dir():
        for i, p in enumerate(list_images(src)):
            img = _imread_unicode(p)
            if img is None:
                continue
            yield Page(i, p.name, img, _digest_file(p))
        return

    if src.suffix.lower() == ".pdf":
        yield from _iter_pdf(src, cfg)
        return

    if src.suffix.lower() in IMAGE_SUFFIXES:
        img = _imread_unicode(src)
        if img is not None:
            yield Page(0, src.name, img, _digest_file(src))
        return

    raise ValueError(f"Unsupported input: {src}")


def iter_sample(source: Path, cfg: Config, n: int) -> Iterator[Page]:
    """Yield about ``n`` pages spread evenly across the whole batch.

    Calibration must not be handed the first ``n`` sheets. Batches arrive in
    scan order, which is symbol-number order, so a leading slice is the most
    homogeneous slice there is: every sheet in it shares its leading roll
    digits, and often its answers. That is precisely the sample that poisons a
    median baseline (see :func:`omr.reference._repair`). Spreading the sample
    over the batch costs nothing and keeps each bubble position genuinely
    varied.

    Only the chosen pages are decoded, so sampling 30 sheets out of 600 reads
    30 files, not 600.
    """
    src = Path(source)
    total = count_pages(src, cfg)
    if total <= 0 or n <= 0:
        return
    if total <= n:
        yield from iter_pages(src, cfg)
        return
    step = total / float(n)
    picks = sorted({min(total - 1, int(i * step)) for i in range(n)})

    if src.is_dir():
        files = list_images(src)
        for i in picks:
            img = _imread_unicode(files[i])
            if img is not None:
                yield Page(i, files[i].name, img, _digest_file(files[i]))
        return

    if src.suffix.lower() == ".pdf":
        yield from _sample_pdf(src, cfg, picks)
        return

    yield from iter_pages(src, cfg)


def _sample_pdf(pdf: Path, cfg: Config, picks: list[int]) -> Iterator[Page]:
    """Render only the requested page indices of a PDF."""
    mu = _pymupdf()
    if mu is not None:
        zoom = cfg.render_dpi / 72.0
        mat = mu.Matrix(zoom, zoom)
        with mu.open(str(pdf)) as doc:
            for i in picks:
                pix = doc[i].get_pixmap(matrix=mat, alpha=False)
                buf = np.frombuffer(pix.samples, dtype=np.uint8)
                arr = buf.reshape(pix.height, pix.width, pix.n)
                if pix.n == 1:
                    img = cv2.cvtColor(arr, cv2.COLOR_GRAY2BGR)
                elif pix.n == 4:
                    img = cv2.cvtColor(arr, cv2.COLOR_RGBA2BGR)
                else:
                    img = cv2.cvtColor(arr, cv2.COLOR_RGB2BGR)
                yield Page(i, f"{pdf.stem}_p{i + 1:04d}", img,
                           _digest_bytes(img.tobytes()))
                del arr, img, pix
        return

    from pdf2image import convert_from_path
    for i in picks:
        pages = convert_from_path(
            str(pdf), dpi=cfg.render_dpi, first_page=i + 1, last_page=i + 1,
            poppler_path=cfg.poppler_path, fmt="ppm", thread_count=1,
        )
        for pil in pages:
            arr = np.asarray(pil)
            img = cv2.cvtColor(arr, cv2.COLOR_RGB2BGR) if arr.ndim == 3 else \
                cv2.cvtColor(arr, cv2.COLOR_GRAY2BGR)
            yield Page(i, f"{pdf.stem}_p{i + 1:04d}", img,
                       _digest_bytes(img.tobytes()))
            del arr, img
        del pages


def _iter_pdf(pdf: Path, cfg: Config) -> Iterator[Page]:
    mu = _pymupdf()
    if mu is not None:
        yield from _iter_pdf_mupdf(pdf, cfg, mu)
        return
    yield from _iter_pdf_poppler(pdf, cfg)


def _iter_pdf_mupdf(pdf: Path, cfg: Config, mu) -> Iterator[Page]:
    """Render pages one at a time with PyMuPDF - no external binaries."""
    zoom = cfg.render_dpi / 72.0
    mat = mu.Matrix(zoom, zoom)
    with mu.open(str(pdf)) as doc:
        for i in range(doc.page_count):
            pix = doc[i].get_pixmap(matrix=mat, alpha=False)
            buf = np.frombuffer(pix.samples, dtype=np.uint8)
            arr = buf.reshape(pix.height, pix.width, pix.n)
            if pix.n == 1:
                img = cv2.cvtColor(arr, cv2.COLOR_GRAY2BGR)
            elif pix.n == 4:
                img = cv2.cvtColor(arr, cv2.COLOR_RGBA2BGR)
            else:
                img = cv2.cvtColor(arr, cv2.COLOR_RGB2BGR)
            yield Page(i, f"{pdf.stem}_p{i + 1:04d}", img,
                       _digest_bytes(img.tobytes()))
            del arr, img, pix


def _iter_pdf_poppler(pdf: Path, cfg: Config) -> Iterator[Page]:
    from pdf2image import convert_from_path, pdfinfo_from_path

    info = pdfinfo_from_path(str(pdf), poppler_path=cfg.poppler_path)
    total = int(info["Pages"])
    chunk = max(1, cfg.pdf_chunk_size)
    idx = 0
    for first in range(1, total + 1, chunk):
        last = min(first + chunk - 1, total)
        pil_pages = convert_from_path(
            str(pdf), dpi=cfg.render_dpi, first_page=first, last_page=last,
            poppler_path=cfg.poppler_path, fmt="ppm", thread_count=2,
        )
        for offset, pil in enumerate(pil_pages):
            arr = np.asarray(pil)
            img = cv2.cvtColor(arr, cv2.COLOR_RGB2BGR) if arr.ndim == 3 else \
                cv2.cvtColor(arr, cv2.COLOR_GRAY2BGR)
            yield Page(idx, f"{pdf.stem}_p{first + offset:04d}", img,
                       _digest_bytes(img.tobytes()))
            idx += 1
            del arr, img
        del pil_pages          # release the chunk before the next one


def probe_source(source: Path, cfg: Config) -> tuple[str, int, str]:
    """Return (kind, page_count, human description) for the UI."""
    src = Path(source)
    if src.is_dir():
        n = len(list_images(src))
        return "folder", n, f"Folder - {n} image file(s)"
    if src.suffix.lower() == ".pdf":
        try:
            n = count_pages(src, cfg)
        except Exception as e:
            return "pdf", 0, f"PDF - could not read ({e})"
        return "pdf", n, f"PDF - {n} page(s)"
    if src.suffix.lower() in IMAGE_SUFFIXES:
        return "image", 1, "Single image"
    return "unknown", 0, "Unsupported file type"
