"""Batch orchestration.

Processes a folder of scans or a multi-page PDF one sheet at a time:

    load -> register -> verify -> read -> score -> write row -> annotate

Every result is flushed to CSV immediately and the Excel workbook is rebuilt
at checkpoints, so the run is crash-safe and resumable. Nothing is held in
memory beyond the current page.
"""
from __future__ import annotations

import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import cv2
import numpy as np

from .annotate import annotate_sheet, save_annotated, save_name_strip
from .handwriting import crop_strip, read_name
from .config import Config
from .keys import AnswerKey
from .loader import Page, iter_pages, iter_sample, probe_source
from .preprocess import binarise, is_colour, normalise, pen_channel, ring_mask
from .reference import Reference, SelfBaseline, from_pages as reference_from_pages
from .register import outline_mask, register_sheet
from .report import MISMATCH, ResultRow, ResultWriter, strip_key
from .roster import Roster
from .score import ScoredSheet, read_sheet, score_sheet
from .template import Template

# Status values written to the reports.
ST_OK = "OK"
ST_REVIEW = "NEEDS_REVIEW"
ST_ROLL = "ROLL_UNREAD"
ST_REG = "REGISTRATION_FAILED"
ST_BLANK_PAGE = "BLANK_PAGE_SKIPPED"
ST_ERROR = "ERROR"
ST_COPY = "DUPLICATE_COPY"


@dataclass
class Progress:
    index: int
    total: int
    file_name: str
    status: str
    symbol: str
    marks: float
    elapsed: float
    eta: float
    name: str = ""


@dataclass
class BatchOutcome:
    processed: int = 0
    ok: int = 0
    review: int = 0
    failed: int = 0
    skipped: int = 0        # blank pages skipped
    resumed: int = 0        # already scored in a previous run
    # Byte-identical re-scans of a sheet already in this batch: (copy, original).
    # Scored once, reported once - see the digest check in process_batch.
    copies: list[tuple[str, str]] = field(default_factory=list)
    named: int = 0          # rows whose name was matched from the roster
    unnamed: int = 0        # rows still without a name
    absent: int = 0         # roster candidates whose sheet never turned up
    name_read: int = 0      # sheets whose handwritten name was transcribed
    name_confirmed: int = 0     # ...and agreed with the roster
    name_mismatch: int = 0      # ...and did not - a possible mis-read symbol
    duplicates: dict[str, list[str]] = field(default_factory=dict)
    excel_path: Path | None = None
    seconds: float = 0.0
    cancelled: bool = False
    reference: object | None = None
    # Batch-level warnings for the operator (shown in the log / CLI output).
    warnings: list[str] = field(default_factory=list)

    @property
    def duplicate_sheets(self) -> int:
        """Extra sheets involved in duplicate symbol numbers.

        ``duplicates`` counts repeated *numbers*; this counts the sheets over
        and above the first for each - i.e. how many rows a human has to
        resolve. Three sheets sharing one number is 1 duplicate number and 2
        extra sheets.
        """
        return sum(len(f) - 1 for f in self.duplicates.values())


def _page_is_blank(img: np.ndarray) -> bool:
    """Detect an empty duplex back-side so it is skipped, not reported wrong."""
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
    small = cv2.resize(g, (0, 0), fx=0.25, fy=0.25, interpolation=cv2.INTER_AREA)
    _, m = cv2.threshold(small, 200, 255, cv2.THRESH_BINARY_INV)
    return float(m.mean() / 255.0) < 0.005


def prepare_sheet(img: np.ndarray, tpl: Template, cfg: Config,
                  reference: np.ndarray | None = None):
    """Register a page and build the ink masks used for reading."""
    reg = register_sheet(img, tpl, cfg, reference)
    chan = pen_channel(reg.warped, cfg)
    ink = binarise(normalise(chan, cfg), cfg)
    return reg, ink, outline_mask(reg.warped, tpl, cfg)


def calibrate_reference(source: Path, tpl: Template, cfg: Config,
                        max_sheets: int = 30,
                        progress_cb: Callable[[int], None] | None = None
                        ) -> Reference | None:
    """Learn per-bubble baselines from a sample of the batch.

    Costs one quick pass over ~30 sheets and is what lets an empty bubble read
    0.00 instead of 0.28. Without it the reader flags far more than it should.
    """
    def sample():
        # Spread over the whole batch: a leading slice shares its roll digits
        # and most of its answers, which is exactly what a median baseline
        # cannot survive.
        for i, page in enumerate(iter_sample(Path(source), cfg, max_sheets)):
            if progress_cb is not None:
                progress_cb(i)
            yield page
    # The sampler already decided how many sheets to read and picked them to
    # span the batch, so the ceiling here must not truncate that selection
    # back down to its leading half.
    return reference_from_pages(sample(), tpl, cfg, max_sheets=max_sheets * 2)


def read_master_key(source: Path, tpl: Template, cfg: Config,
                    out_dir: Path | None = None,
                    ref: Reference | None = None) -> tuple[AnswerKey | None, dict]:
    """Mode A: read the examiner's filled sheet and derive the answer key."""
    info: dict = {"warnings": [], "confidence": 0.0, "file": ""}
    for page in iter_pages(Path(source), cfg):
        info["file"] = page.name
        if not is_colour(page.image):
            info["warnings"].append(
                "Sheet is not in colour. Scan in COLOUR at 300 DPI for best accuracy."
            )
        reg, ink, print_mask = prepare_sheet(page.image, tpl, cfg)
        # A lone master sheet has no batch to learn baselines from, so fall
        # back to the single-sheet estimator rather than reading raw fills.
        if ref is None:
            ref = SelfBaseline()
        info["baseline"] = getattr(ref, "source", "")
        info["confidence"] = reg.score
        info["registration"] = reg.method
        if reg.failed:
            info["warnings"].append(
                f"Could not align the master sheet (confidence {reg.score:.2f})."
            )
            return None, info
        reading = read_sheet(ink, print_mask, tpl, cfg, ref)
        key = AnswerKey.from_reading(reading, cfg, source=page.name)
        info["guessed"] = [(q.index + 1, "ABCD"[q.best_guess])
                           for q in reading.questions
                           if cfg.guess_unclear and q.best_guess is not None]
        if info["guessed"]:
            info["warnings"].append(
                "Master sheet - unclear mark(s), taken as the darkest bubble: "
                + ", ".join(f"Q{n} = {a}" for n, a in info["guessed"]))
        info["reading"] = reading
        info["warped"] = reg.warped
        if out_dir is not None:
            scored = ScoredSheet(reading.roll.value, 0, 0, 0, 0, 0, 0,
                                 reading.flagged_questions, "KEY")
            ann = annotate_sheet(reg.warped, reading, scored, key.answers, tpl, cfg,
                                 header_note="MASTER ANSWER KEY")
            info["annotated"] = save_annotated(ann, Path(out_dir) / "annotated_scans",
                                               "MASTER_ANSWER_KEY")
        return key, info
    info["warnings"].append("No readable page found in the selected source.")
    return None, info


def process_batch(
    source: Path,
    key: AnswerKey,
    tpl: Template,
    cfg: Config,
    out_dir: Path,
    progress_cb: Callable[[Progress], None] | None = None,
    cancel_cb: Callable[[], bool] | None = None,
    resume: bool = False,
    checkpoint_every: int = 25,
    ref: Reference | None = None,
    auto_calibrate: bool = True,
    roster: Roster | None = None,
    report_columns: tuple[str, ...] | None = None,
) -> BatchOutcome:
    """Mode B: score an entire batch against an existing key.

    ``roster`` is an optional symbol-number -> name lookup. The name on the
    sheet is handwritten and is never decoded, so it can only come from the
    registration list; without one the Name column is left blank and the
    cropped handwriting is embedded in the workbook instead.
    """
    out_dir = Path(out_dir)
    ref_file = out_dir / "bubble_baseline.npz"
    if ref is None and auto_calibrate:
        ref = calibrate_reference(source, tpl, cfg)
        if ref is not None:
            try:
                ref.save(ref_file)        # reused when more sheets join later
            except OSError:
                pass
        elif resume and ref_file.exists():
            # Too few sheets here to learn from (the tail of an interrupted
            # run, a small second folder) - use what the earlier run learned
            # on the same printed sheets.
            try:
                ref = Reference.load(ref_file)
            except Exception:
                ref = None
        if ref is None:
            # Too few sheets to learn the printed ink in each bubble from the
            # batch (a test run, a late sheet). Reading raw fills would count
            # the printed letters - and on a shaded sheet the shading - as
            # pen; estimate the baseline from each sheet itself instead.
            ref = SelfBaseline(cfg)
    writer = ResultWriter(out_dir, resume=resume, roster=roster,
                          roll_digits=cfg.roll_digits,
                          report_columns=report_columns)
    ann_dir = out_dir / "annotated_scans"
    _, total, _ = probe_source(Path(source), cfg)
    outcome = BatchOutcome()
    started = time.time()
    n = 0
    # Content hash -> the file we scored it under. The same scan handed in
    # twice (a folder holding copies, a page fed through the ADF twice) is one
    # candidate, not two, so it is scored once and every later copy is dropped
    # here. This is deliberately *identical content only*: two different scans
    # that read the same symbol number stay as separate rows and get flagged,
    # because that is usually a mis-read digit and a human has to look.
    seen: dict[str, str] = {}

    for page in iter_pages(Path(source), cfg):
        if cancel_cb is not None and cancel_cb():
            outcome.cancelled = True
            break

        if resume:
            # Recognised by content, not just name: a resumed run skips what
            # it already marked, and a second folder joining the report may
            # hold a different scan001.jpg, or the same scan under a new name.
            kind, original = writer.seen(page.name, page.digest)
            if kind == "same":
                renamed = _clash_base(page.name, Path(source))
                if original == page.name or Path(original).stem.startswith(renamed):
                    # Marked before - under this name, or under the name it
                    # was given then because another file had taken this one.
                    outcome.resumed += 1
                else:
                    outcome.copies.append((page.name, original))
                continue
            if kind == "clash":
                page.name = _unclashed(writer, page.name, Path(source))

        if page.digest:
            first = seen.get(page.digest)
            if first is not None:
                outcome.copies.append((page.name, first))
                continue
            seen[page.digest] = page.name

        n += 1
        row, scored, reason = _process_one(page, key, tpl, cfg, ann_dir, ref,
                                           roster)
        # Name every question the reviewer has to look at - the ones the
        # reader could not decide, and the ones R4 zeroed - so they can go
        # straight to them instead of hunting the annotated image.
        to_review = sorted(set(scored.flagged_questions)
                           | set(scored.over_marked_questions)) if scored else []
        writer.add(row)
        outcome.processed += 1

        if row.status == ST_OK:
            outcome.ok += 1
        elif row.status in (ST_REG, ST_ERROR):
            outcome.failed += 1
            writer.add_review(page.name, row.symbol, reason,
                              to_review, row.marks, row.confidence,
                              name=row.name)
        elif row.status == ST_BLANK_PAGE:
            outcome.skipped += 1
        else:
            outcome.review += 1
            writer.add_review(page.name, row.symbol, reason,
                              to_review, row.marks, row.confidence,
                              name=row.name)

        if progress_cb is not None:
            el = time.time() - started
            eta = (el / n) * max(0, total - n) if n and total else 0.0
            progress_cb(Progress(n, total, page.name, row.status,
                                 row.symbol, row.marks, el, eta, name=row.name))

        if checkpoint_every and n % checkpoint_every == 0:
            writer.write_excel()

    # ---- finalise --------------------------------------------------------
    _fold_rescans(writer)
    dupes = writer.duplicate_symbols()
    outcome.duplicates = dupes
    by_file = {r.file_name: r for r in writer.rows}
    for sym, files in dupes.items():
        for fn in files:
            writer.add_review(fn, sym,
                              f"Duplicate symbol number ({len(files)} sheets share it)",
                              [], 0.0, 0.0)
            # At least one of these sheets carries someone else's number, so
            # none of them is publishable as read.
            r = by_file.get(fn)
            if r is not None and r.status in (ST_OK, ST_REVIEW):
                r.remark = (f"Same number on {len(files)} sheets - check which "
                            f"sheet is this student's (see Needs Review)")
                if r.status == ST_OK:
                    r.status = ST_REVIEW
                    outcome.ok -= 1
                    outcome.review += 1

    # One key for every set is only right if the sets share their answers.
    # When the sheets show more than one set, say so loudly: if the papers
    # were shuffled, every set but one has just been marked wrongly.
    sets_seen = sorted({r.qset for r in writer.rows if r.qset})
    if not key.sets and len(sets_seen) > 1:
        outcome.warnings.append(
            f"Sheets are marked with question sets {', '.join(sets_seen)} but "
            f"ONE answer key was used for all of them. If the sets have "
            f"different answers, load a key with a column per set "
            f"(Set A, Set B, ...) and run again.")

    # Identical files skipped now, plus those skipped by earlier runs into
    # this report (a file is listed once however often it was handed in).
    seen_copy = set()
    writer.copies = [c for c in writer.prior_copies + outcome.copies
                     if not (c[0] in seen_copy or seen_copy.add(c[0]))]
    writer.write_copies()
    summary = writer.summary()
    outcome.named = summary["named"]
    outcome.unnamed = summary["unnamed"]
    outcome.absent = summary["absent"]
    outcome.name_read = summary["name_read"]
    outcome.name_confirmed = summary["name_confirmed"]
    outcome.name_mismatch = summary["name_mismatch"]
    for row in writer.rows:
        if row.name_check != MISMATCH:
            continue
        writer.add_review(row.file_name, row.symbol,
                          "Name on the sheet disagrees with the candidate list "
                          "- check the symbol number",
                          [], row.marks, row.confidence, name=row.name)
        # Only sheets that were otherwise clean add to the review count; one
        # already flagged for ambiguous marks is one sheet to look at, not two.
        if row.status == ST_OK:
            row.status = ST_REVIEW
            outcome.ok -= 1
            outcome.review += 1

    # A symbol number that resolves cleanly but matches nobody on the
    # candidate list has been mis-read. ~1000 numbers are valid out of the
    # hundred million an 8-digit field can spell, so "read cleanly but on
    # nobody" is overwhelmingly a bad read - a column caught mid-erasure, a
    # sheet that registered one column out - not a candidate the exam office
    # forgot. Publishing it puts a mark against no one and, worse, leaves the
    # real candidate looking absent. It goes to a human instead.
    #
    # This is the strongest check available on the symbol number, because it
    # is the only one that tests the number against the outside world rather
    # than against the reader's own confidence.
    if roster is not None:
        for row in writer.rows:
            if not row.symbol or row.status in (ST_BLANK_PAGE, ST_ERROR,
                                                ST_REG, ST_ROLL):
                continue
            twice = roster.is_duplicate(row.symbol, cfg.roll_digits)
            if twice:
                # The list itself is ambiguous: one number, two students. The
                # first name is shown, but nobody publishes it unchecked.
                writer.add_review(
                    row.file_name, row.symbol,
                    "This number appears more than once in the student list ("
                    + " / ".join(n or "no name" for n in twice)
                    + ") - confirm who this sheet belongs to",
                    [], row.marks, row.confidence, name=row.name)
                row.remark = row.remark or ("Number appears twice in the student "
                                            "list - confirm who this sheet belongs to")
                if row.status == ST_OK:
                    row.status = ST_REVIEW
                    outcome.ok -= 1
                    outcome.review += 1
                continue
            if roster.contains(row.symbol, cfg.roll_digits):
                continue
            row.remark = (f"Number {row.symbol} is not on the student list - "
                          f"check the number written on the sheet (see Needs Review)")
            writer.add_review(
                row.file_name, row.symbol,
                "Roll/symbol number is not on the student list - it was "
                "mis-read or mis-bubbled, or this student is missing from the list",
                [], row.marks, row.confidence, name=row.name)
            if row.status == ST_OK:
                row.status = ST_REVIEW
                outcome.ok -= 1
                outcome.review += 1
    # Final counts over the whole report - after the end-of-run checks moved
    # sheets into review, and including sheets marked in an earlier run that
    # this one added to.
    outcome.ok = sum(1 for r in writer.rows if r.status == ST_OK)
    outcome.failed = sum(1 for r in writer.rows if r.status in (ST_REG, ST_ERROR))
    outcome.skipped = sum(1 for r in writer.rows if r.status == ST_BLANK_PAGE)
    outcome.review = (len(writer.rows) - outcome.ok - outcome.failed
                      - outcome.skipped)
    outcome.copies = list(writer.copies) + writer.rescans
    outcome.excel_path = writer.write_excel()
    outcome.seconds = time.time() - started
    outcome.reference = ref
    return outcome


def _clash_base(name: str, source: Path) -> str:
    """Stem given to a scan whose file name another file already has."""
    stem = Path(name).stem
    return f"{source.name}_{stem}" if source.is_dir() else f"{source.stem}_{stem}"


def _unclashed(writer: ResultWriter, name: str, source: Path) -> str:
    """A report-unique name for a new scan whose file name is already taken."""
    suffix = Path(name).suffix
    base = _clash_base(name, source)
    cand, i = f"{base}{suffix}", 2
    while writer.already_done(cand):
        cand, i = f"{base}_{i}{suffix}", i + 1
    return cand


def _answer_string(reading, cfg_guess: bool = False) -> str:
    """One character per question: A-D, '-' blank, '*' multi, '?' unclear
    (a-d in lower case: unclear, scored as that bubble)."""
    labels = "ABCD"
    out = []
    for q in reading.questions:
        if q.status == "OK" and q.choice is not None:
            out.append(labels[q.choice])
        elif q.best_guess is not None and cfg_guess:
            out.append(labels[q.best_guess].lower())   # lower case = unclear, best reading
        else:
            out.append({"BLANK": "-", "MULTI": "*"}.get(q.status, "?"))
    return "".join(out)


def _fold_rescans(writer: ResultWriter) -> None:
    """Show a sheet that was scanned twice only once.

    Same roll number and *exactly* the same answers read = the same paper
    through the scanner twice (a re-feed, a folder copied into another).
    The first is kept, the rest are listed as copies. Same number with
    different answers is NOT folded - that is two papers carrying one
    number, and both stay in the report to be checked by hand.
    """
    writer.rows.extend(writer.rescan_rows)       # recomputed from scratch
    writer.rescan_rows, writer.rescans = [], []
    first: dict[tuple[str, str], ResultRow] = {}
    keep: list[ResultRow] = []
    for r in writer.rows:
        if r.symbol and r.answers and r.status not in (ST_ERROR, ST_REG,
                                                       ST_BLANK_PAGE):
            k = (r.symbol, r.answers)
            if k in first:
                r.status = ST_COPY
                writer.rescans.append((r.file_name, first[k].file_name))
                writer.rescan_rows.append(r)
                continue
            first[k] = r
        keep.append(r)
    writer.rows[:] = keep


def _resolve_roll_print(reading, cfg: Config, roster: "Roster | None") -> str:
    """Decide which print run of the sheet this is, from the candidate list.

    Two prints of the Purbanchal sheet were in circulation for this exam. One
    numbers the roll-block rows 0..9 top to bottom, the older one 1..9 then 0,
    and the university's own agriculture batch mixes them roughly half and
    half. The bubbles are in identical positions, so a sheet from the older
    print registers perfectly, reads eight confident digits, and every one of
    them is one too low. Nothing on the sheet says which print it is - only
    the printed row labels do, and those are not read.

    So the candidate list arbitrates. The reading that names a real candidate
    beats the one that names nobody: ~1000 numbers are valid out of the
    hundred million eight digits can spell, so a shifted reading landing on a
    real candidate is not a coincidence. Where *both* readings are on the list
    the sheet is left exactly as read and flagged, because there the evidence
    genuinely does not say, and guessing between two real candidates is how a
    score reaches the wrong person.

    Returns a note for the results row, empty when nothing was changed.
    """
    primary = reading.roll.value
    if roster is None or not cfg.roll_row_digits_alt:
        return ""
    alt = reading.roll.value_with(cfg.roll_row_digits_alt)
    if alt is None or alt == primary:
        return ""
    # contains(), not lookup(): probing a reading must not mark that
    # candidate as having handed in a sheet.
    on_alt = roster.contains(alt, cfg.roll_digits)
    if not on_alt:
        return ""
    if primary and roster.contains(primary, cfg.roll_digits):
        return (f"symbol number is on the candidate list read either way "
                f"({primary} or {alt}) - check the sheet by hand")
    reading.roll.reinterpret(cfg.roll_row_digits_alt)
    return (f"read {alt}, not {primary}: this sheet is the print whose roll "
            f"rows run 1-9 then 0 (confirmed against the candidate list)")


def _process_one(page: Page, key: AnswerKey, tpl: Template, cfg: Config,
                 ann_dir: Path, ref: Reference | None = None,
                 roster: "Roster | None" = None):
    """Score a single page. Never raises - failures become flagged rows."""
    try:
        if _page_is_blank(page.image):
            return (ResultRow("", 0.0, ST_BLANK_PAGE, 0, page.name,
                              notes="Blank page (likely a duplex back side) - skipped"),
                    None, "Blank page")

        # A sheet whose corner fiducials come out badly - fed skewed, or with
        # a folded corner - warps to a grid that drifts across the page and
        # reads dozens of confidently wrong blanks. Where the calibration pass
        # kept a cleanly registered sheet, it is offered as a feature-matching
        # fallback, which recovers those sheets instead of flagging them.
        reg, ink, print_mask = prepare_sheet(
            page.image, tpl, cfg, getattr(ref, "align", None))
        notes: list[str] = []
        if not is_colour(page.image):
            notes.append("greyscale scan (reduced accuracy)")

        if reg.failed:
            row = ResultRow("", 0.0, ST_REG, 0, page.name,
                            registration=reg.method, confidence=reg.score,
                            notes="; ".join(notes + ["could not align sheet to template"]))
            if cfg.save_annotated:
                save_annotated(reg.warped, ann_dir, page.name)
            return row, None, f"Registration failed (confidence {reg.score:.2f})"

        reading = read_sheet(ink, print_mask, tpl, cfg, ref)
        # Settle which print run the roll block came from before anything else
        # uses the number - the name strip is filed under it and the annotated
        # overlay prints it.
        print_note = _resolve_roll_print(reading, cfg, roster)
        if print_note:
            notes.append(print_note)
        reasons: list[str] = []
        set_letter = (reading.qset.letter(list(cfg.option_labels))
                      if reading.qset is not None else None)
        answers = key.for_set(set_letter)
        set_problem = ""
        if answers is None:
            # Per-set keys and no usable set: which key applies is unknown.
            # Score nothing rather than mark the paper against the wrong set.
            if set_letter is None:
                how = {"BLANK": "not bubbled", "MULTI": "bubbled more than once"
                       }.get(reading.qset.status if reading.qset else "",
                             "not clearly bubbled")
                set_problem = (f"Question SET {how} - the answer key depends on "
                               f"it; check the sheet and mark it by hand")
            else:
                set_problem = (f"Question SET {set_letter} is bubbled but the "
                               f"answer key has no set {set_letter} "
                               f"(it has {', '.join(sorted(key.sets))})")
            reasons.append(set_problem)
            answers = [None] * len(key.answers)
        scored = score_sheet(reading, answers, cfg)
        if set_problem:
            scored.marks = 0.0

        if print_note.startswith("symbol number is on the candidate list"):
            reasons.append(print_note)
        if reading.roll.value is None:
            bad = [i + 1 for i, st in enumerate(reading.roll.statuses) if st != "OK"]
            reasons.append(f"symbol number unreadable in column(s) {bad}")
        check_note = ""
        if scored.ambiguous and cfg.guess_unclear:
            labels = "ABCD"
            by_q = {q.index: q for q in reading.questions}
            parts = [f"Q{i + 1} (read as {labels[by_q[i].best_guess]})"
                     for i in scored.flagged_questions
                     if by_q[i].best_guess is not None]
            check_note = "Unclear mark, please check: " + ", ".join(parts)
        elif scored.ambiguous:
            reasons.append(f"{scored.ambiguous} ambiguous mark(s) - a human must decide")
        if scored.multi:
            reasons.append(f"{scored.multi} over-marked question(s), scored 0 by rule R4")

        needs_human = ((bool(scored.ambiguous) and not cfg.guess_unclear)
                       or (cfg.review_on_multi and scored.multi)
                       or print_note.startswith("symbol number is on the "
                                                "candidate list"))
        if set_problem:
            needs_human = True
        if reading.roll.value is None:
            status = ST_ROLL
        elif set_problem:
            status = ST_REVIEW
        elif needs_human and cfg.review_on_any_flag:
            status = ST_REVIEW
        elif (len(scored.flagged_questions) > cfg.max_flags_before_review
              and not cfg.guess_unclear):
            status = ST_REVIEW
        else:
            status = ST_OK
        scored.status = status

        row = ResultRow(
            symbol=reading.roll.value or "",
            marks=scored.marks,
            status=status,
            flagged_count=len(scored.flagged_questions),
            file_name=page.name,
            correct=scored.correct, incorrect=scored.incorrect,
            blank=scored.blank, multi=scored.multi, ambiguous=scored.ambiguous,
            registration=reg.method, confidence=reg.score,
            notes="; ".join(notes + ([set_problem] if set_problem else [])),
            qset=set_letter or "",
            answers=_answer_string(reading, cfg.guess_unclear),
            digest=page.digest,
        )
        if status != ST_OK and reasons:
            row.remark = "; ".join(reasons)
        if check_note:
            row.remark = "; ".join(x for x in (row.remark, check_note) if x)
            row.notes = "; ".join(x for x in (row.notes, check_note) if x)

        if cfg.read_name or cfg.save_name_strips:
            if cfg.save_name_strips:
                # Filed under the scan, not the number read: two sheets that
                # read the same number - or a number that could not be read -
                # are exactly the ones a person needs to see, and keying by
                # number made them overwrite each other or go missing.
                save_name_strip(reg.warped, tpl, ann_dir.parent / "name_strips",
                                strip_key(page.name))
            if cfg.read_name:
                # Best-effort transcription only. It is never written into the
                # Name column on its own merits - the writer decides that once
                # it can weigh the read against the roster.
                strip = crop_strip(reg.warped, tpl.name_strip)
                if strip is not None:
                    nr = read_name(strip)
                    row.name_on_sheet = nr.marked_text
                    row.name_conf = nr.confidence

        if cfg.save_annotated and (not cfg.annotate_only_flagged or status != ST_OK):
            ann = annotate_sheet(reg.warped, reading, scored, answers, tpl, cfg)
            save_annotated(ann, ann_dir, page.name)

        return row, scored, "; ".join(reasons) or "flagged"

    except Exception as e:                       # never kill the batch
        return (ResultRow("", 0.0, ST_ERROR, 0, page.name,
                          notes=f"{type(e).__name__}: {e}"),
                None, f"Processing error: {e}\n{traceback.format_exc(limit=2)}")
