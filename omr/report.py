"""Result persistence: streaming CSV plus a formatted Excel workbook.

At 850 sheets a crash or power cut must never cost the whole run, so every
result is appended to ``final_results.csv`` and flushed to disk the moment it
is produced. The Excel workbook is rebuilt from that CSV at checkpoints and at
the end, which also makes the run fully resumable.
"""
from __future__ import annotations

import csv
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, TYPE_CHECKING

if TYPE_CHECKING:                       # avoids a hard import at runtime
    from .roster import Roster

RESULT_HEADER = [
    "Symbol_Number", "Name", "Program", "College", "Name_On_Sheet", "Name_Check",
    "Name_Confidence",
    "Marks", "Status",
    "Flagged_Count", "File_Name",
    "Correct", "Incorrect", "Blank", "Multi_Marked", "Ambiguous",
    "Registration", "Confidence", "Notes", "Question_Set", "Answers", "Digest",
]

def strip_key(file_name: str) -> str:
    """File name (no extension) for a scan's saved name/number crop."""
    import re
    return re.sub(r"[^\w\-]+", "_", file_name).strip("_") or "sheet"


# Values for ResultRow.name_check / the Name_Check column.
CONFIRMED = "confirmed"        # handwriting agrees with the roster name
MISMATCH = "MISMATCH"          # it does not - the symbol number may be wrong
READ_ONLY = "read only"        # transcribed from the sheet, nothing to check it

REVIEW_HEADER = [
    "File_Name", "Symbol_Number", "Name", "Reason", "Flagged_Questions",
    "Marks", "Confidence",
]


@dataclass
class ResultRow:
    symbol: str
    marks: float
    status: str
    flagged_count: int
    file_name: str
    correct: int = 0
    incorrect: int = 0
    blank: int = 0
    multi: int = 0
    ambiguous: int = 0
    registration: str = ""
    confidence: float = 0.0
    notes: str = ""
    # Declared last so existing positional constructor calls keep working;
    # they are written out next to the symbol number they belong to.
    name: str = ""
    # The handwriting read, with unsure characters bracketed. Always kept
    # separate from ``name``: one is a machine guess, the other is what gets
    # published, and collapsing them is how a wrong name reaches a result slip.
    name_on_sheet: str = ""
    name_check: str = ""        # confirmed | MISMATCH | read only | ""
    # Filled from the candidate list by symbol number, like the name. Blank
    # when the list does not say - never inferred from anything on the sheet.
    program: str = ""
    # The candidate's college, from the same lookup. The sheet has no field for
    # it at all, so it is the list's word or nothing.
    college: str = ""
    name_conf: float = 0.0      # mean per-character certainty of the read
    # Question SET bubbled on the sheet ("A".."D"), "" when the sheet has no
    # SET row or it was not cleanly read.
    qset: str = ""
    # Why a result is not final, in plain words, for the published Remarks
    # column. Set by the end-of-run checks; not stored in the CSV.
    remark: str = ""
    # The answers as read, one character per question (A-D, '-' blank,
    # '*' more than one, '?' unclear). Two sheets with the same number and
    # the same answers are one sheet scanned twice.
    answers: str = ""
    # Content fingerprint of the scanned file, so a resumed or combined run
    # recognises a file it has already marked even under another name.
    digest: str = ""

    def as_list(self) -> list:
        return [
            self.symbol, self.name, self.program, self.college,
            self.name_on_sheet, self.name_check,
            round(self.name_conf, 3) if self.name_on_sheet else "",
            self.marks, self.status, self.flagged_count,
            self.file_name,
            self.correct, self.incorrect, self.blank, self.multi, self.ambiguous,
            self.registration, round(self.confidence, 4), self.notes,
            self.qset, self.answers, self.digest,
        ]


class ResultWriter:
    """Append-only CSV writers plus Excel export."""

    def __init__(self, out_dir: Path, resume: bool = False,
                 roster: "Roster | None" = None, roll_digits: int = 8,
                 report_columns: "tuple[str, ...] | None" = None):
        self.dir = Path(out_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.results_csv = self.dir / "final_results.csv"
        self.review_csv = self.dir / "needs_manual_review.csv"
        self.xlsx = self.dir / "final_results.xlsx"
        self.strip_dir = self.dir / "name_strips"
        self.rows: list[ResultRow] = []
        self._done: set[str] = set()
        # (copy file, file it duplicates) for byte-identical re-scans that the
        # pipeline dropped. They get a tab of their own so nobody has to wonder
        # where a file in the input folder went.
        self.copies: list[tuple[str, str]] = []
        # (copy, original) for the same sheet scanned twice: same number and
        # the same answers. Filled at the end of a run; the copy rows are
        # taken out of ``rows`` so every report shows the sheet once.
        self.rescans: list[tuple[str, str]] = []
        self.rescan_rows: list[ResultRow] = []
        self._digests: dict[str, str] = {}      # digest -> file name
        # Identical files skipped by earlier runs into this same report.
        self.prior_copies: list[tuple[str, str]] = []
        # Optional symbol -> name lookup. Without it the Name column is left
        # blank for a human to fill in against the cropped handwriting.
        self.roster = roster
        self.roll_digits = roll_digits
        # Which of "id", "name", "marks" the Results sheet shows, in order.
        # None keeps the original Purbanchal layout (Symbol_Number, Name,
        # Program, College, Marks, Name_Check).
        self.report_columns = tuple(report_columns) if report_columns else None

        self.copies_csv = self.dir / "copies_counted_once.csv"
        if resume and self.results_csv.exists():
            self._load_existing()
            for r in self.rows:
                if r.digest:
                    self._digests.setdefault(r.digest, r.file_name)
            if self.copies_csv.exists():
                with self.copies_csv.open("r", newline="", encoding="utf-8-sig") as f:
                    rd = csv.reader(f)
                    next(rd, None)
                    self.prior_copies = [(a, b) for a, b, *_ in rd if a]
        else:
            self._fresh(self.results_csv, RESULT_HEADER)
            self._fresh(self.review_csv, REVIEW_HEADER)

    # ---- setup ----------------------------------------------------------
    @staticmethod
    def _fresh(path: Path, header: list[str]) -> None:
        with path.open("w", newline="", encoding="utf-8-sig") as f:
            csv.writer(f).writerow(header)

    @staticmethod
    def _migrate(path: Path, header: list[str]) -> bool:
        """Rewrite a CSV written by an older version into the current columns.

        Without this, resuming a run started before the Name column existed
        would append new-format rows under the old header and silently shift
        every field one place.
        """
        if not path.exists():
            return False
        with path.open("r", newline="", encoding="utf-8-sig") as f:
            rd = csv.DictReader(f)
            if rd.fieldnames == header:
                return False
            records = list(rd)
        with path.open("w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(header)
            for rec in records:
                w.writerow([rec.get(h, "") or "" for h in header])
        return True

    def _load_existing(self) -> None:
        migrated = self._migrate(self.results_csv, RESULT_HEADER)
        self._migrate(self.review_csv, REVIEW_HEADER)
        self._backfill_review_names()
        with self.results_csv.open("r", newline="", encoding="utf-8-sig") as f:
            for rec in csv.DictReader(f):
                name = rec.get("File_Name", "")
                if not name:
                    continue
                self._done.add(name)
                try:
                    marks = float(rec.get("Marks") or 0)
                except ValueError:
                    marks = 0.0
                self.rows.append(ResultRow(
                    symbol=rec.get("Symbol_Number", ""), marks=marks,
                    status=rec.get("Status", ""),
                    flagged_count=int(rec.get("Flagged_Count") or 0),
                    file_name=name,
                    correct=int(rec.get("Correct") or 0),
                    incorrect=int(rec.get("Incorrect") or 0),
                    blank=int(rec.get("Blank") or 0),
                    multi=int(rec.get("Multi_Marked") or 0),
                    ambiguous=int(rec.get("Ambiguous") or 0),
                    name=rec.get("Name", ""),
                    program=rec.get("Program", ""),
                    college=rec.get("College", ""),
                    name_on_sheet=rec.get("Name_On_Sheet", ""),
                    name_check=rec.get("Name_Check", ""),
                    name_conf=float(rec.get("Name_Confidence") or 0),
                    registration=rec.get("Registration", ""),
                    confidence=float(rec.get("Confidence") or 0),
                    notes=rec.get("Notes", ""),
                    qset=rec.get("Question_Set", ""),
                    answers=rec.get("Answers", ""),
                    digest=rec.get("Digest", ""),
                ))
        # The "check these questions" remark is not a CSV column; on a resumed
        # run it is recovered from Notes so the Excel still shows it.
        tag = "Unclear mark, please check:"
        for r in self.rows:
            if not r.remark and tag in r.notes:
                r.remark = r.notes[r.notes.index(tag):].split("; ")[0]
        # A roster supplied on the resuming run must also name the sheets that
        # were scored before it existed - and fill in the program and college
        # for rows written before those columns did, so a resumed run does not
        # publish half a spreadsheet with the lookup columns blank.
        filled = False
        for r in self.rows:
            if not r.name:
                r.name = self.name_for(r.symbol)
                filled = filled or bool(r.name)
            if not r.program:
                r.program = self.program_for(r.symbol)
                filled = filled or bool(r.program)
            if not r.college:
                r.college = self.college_for(r.symbol)
                filled = filled or bool(r.college)
        if migrated or filled:
            with self.results_csv.open("w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f)
                w.writerow(RESULT_HEADER)
                for r in self.rows:
                    w.writerow(r.as_list())

        if not self.review_csv.exists():
            self._fresh(self.review_csv, REVIEW_HEADER)

    def _backfill_review_names(self) -> None:
        """Put roster names on review rows written before a roster existed."""
        if self.roster is None or not self.review_csv.exists():
            return
        with self.review_csv.open("r", newline="", encoding="utf-8-sig") as f:
            rows = list(csv.reader(f))
        if len(rows) < 2:
            return
        changed = False
        for rec in rows[1:]:
            if len(rec) >= 3 and not rec[2]:
                rec[2] = self.name_for(rec[1])
                changed = changed or bool(rec[2])
        if changed:
            with self.review_csv.open("w", newline="", encoding="utf-8-sig") as f:
                csv.writer(f).writerows(rows)

    def already_done(self, file_name: str) -> bool:
        return file_name in self._done

    def seen(self, file_name: str, digest: str) -> tuple[str, str]:
        """Has this scan been marked already (resume / another folder)?

        ("same", original) - this exact file content is already in the report;
        ("clash", "")      - a *different* file already uses this name;
        ("", "")           - new.
        """
        if digest and digest in self._digests:
            return "same", self._digests[digest]
        if file_name in self._done:
            old = next((r.digest for r in self.rows if r.file_name == file_name), "")
            # A report written before fingerprints were kept: trust the name.
            return ("clash", "") if (old and digest) else ("same", file_name)
        return "", ""

    # ---- name resolution -------------------------------------------------
    def name_for(self, symbol: str) -> str:
        """Roster name for a symbol number, or "" if we do not know it."""
        if not symbol or self.roster is None:
            return ""
        return self.roster.lookup(symbol, self.roll_digits)

    def program_for(self, symbol: str) -> str:
        """Program for a symbol number from the candidate list, or ""."""
        if not symbol or self.roster is None:
            return ""
        return self.roster.lookup_program(symbol, self.roll_digits)

    def college_for(self, symbol: str) -> str:
        """College for a symbol number from the candidate list, or ""."""
        if not symbol or self.roster is None:
            return ""
        return self.roster.lookup_college(symbol, self.roll_digits)

    def resolve_name(self, row: ResultRow) -> None:
        """Fill in Name / Name_Check from the roster and the handwriting read.

        The roster's spelling always wins where it has the symbol number; the
        read is used to confirm it, and to say so loudly when it does not.
        """
        from .namematch import resolve

        # The program is a straight lookup on the symbol number - there is
        # nothing on the sheet to cross-check it against, so it is filled in
        # whatever else happens to the name.
        row.program = row.program or self.program_for(row.symbol)
        row.college = row.college or self.college_for(row.symbol)
        if row.name and not row.name_on_sheet:
            return                              # already named, nothing to check
        roster_name = self.name_for(row.symbol)
        if not row.name_on_sheet:
            row.name = row.name or roster_name
            return
        res = resolve(row.symbol, row.name_on_sheet, row.name_on_sheet,
                      row.name_conf, roster_name or None,
                      self.roster.primary_names() if self.roster else None)
        row.name = res.name
        if res.agrees is True:
            row.name_check = CONFIRMED
        elif res.agrees is False:
            row.name_check = MISMATCH
        elif res.source == "sheet":
            row.name_check = READ_ONLY
        if res.note:
            row.notes = "; ".join(x for x in (row.notes, res.note) if x)

    def name_strip_path(self, symbol: str, file_name: str = "") -> Path | None:
        """The cropped handwritten name (and number) for a sheet, if saved.

        Crops are filed under the scan's file name; runs made before that
        filed them under the symbol number, which is still looked up.
        """
        for stem in (strip_key(file_name) if file_name else "", symbol):
            if stem:
                p = self.strip_dir / f"{stem}.jpg"
                if p.exists():
                    return p
        return None

    def _embed_strip(self, ws, anchor: str, row: int, path: Path,
                     target_h: int = 44) -> int:
        """Paste a saved crop into a cell. Returns its width in px (0 = not)."""
        try:
            import io

            from openpyxl.drawing.image import Image as XLImage
            from PIL import Image as PILImage
            with PILImage.open(path) as im:
                im = im.convert("RGB")
                w = max(1, int(im.width * target_h / im.height))
                im = im.resize((w, target_h), PILImage.LANCZOS)
                buf = io.BytesIO()
                # JPEG, not PNG: these crops are photographic, and at 850
                # sheets PNG would push the workbook past 20 MB.
                im.save(buf, format="JPEG", quality=80, optimize=True)
            buf.seek(0)
            pic = XLImage(buf)
            pic.width, pic.height = w, target_h
            pic.anchor = anchor
            ws.add_image(pic)
            # Excel row height is in points: 1 px at 96 dpi = 0.75 pt.
            ws.row_dimensions[row].height = target_h * 0.75 + 3
            return w
        except Exception:
            # A single unreadable crop must not cost the whole workbook.
            ws[anchor] = f"(see name_strips/{path.name})"
            return 0

    # ---- streaming writes ------------------------------------------------
    def add(self, row: ResultRow) -> None:
        if row.digest:
            self._digests.setdefault(row.digest, row.file_name)
        self.resolve_name(row)
        self.rows.append(row)
        self._done.add(row.file_name)
        with self.results_csv.open("a", newline="", encoding="utf-8-sig") as f:
            csv.writer(f).writerow(row.as_list())
            f.flush()

    def add_review(self, file_name: str, symbol: str, reason: str,
                   flagged: Iterable[int], marks: float, confidence: float,
                   name: str = "") -> None:
        qs = ", ".join(str(q + 1) for q in flagged)
        with self.review_csv.open("a", newline="", encoding="utf-8-sig") as f:
            csv.writer(f).writerow(
                [file_name, symbol, name or self.name_for(symbol), reason, qs,
                 marks, round(confidence, 4)]
            )
            f.flush()

    # ---- analysis --------------------------------------------------------
    def duplicate_symbols(self) -> dict[str, list[str]]:
        """Symbol numbers appearing on more than one sheet."""
        counts = Counter(r.symbol for r in self.rows if r.symbol)
        dupes = {s for s, c in counts.items() if c > 1}
        out: dict[str, list[str]] = {s: [] for s in dupes}
        for r in self.rows:
            if r.symbol in dupes:
                out[r.symbol].append(r.file_name)
        return out

    def summary(self) -> dict:
        total = len(self.rows)
        ok = sum(1 for r in self.rows if r.status == "OK")
        review = sum(1 for r in self.rows if r.status != "OK")
        marks = [r.marks for r in self.rows if r.status == "OK"]
        # "named" = found on the student list. A numbers-only list has no
        # names to give, but a match is still a match.
        if self.roster is not None:
            named = sum(1 for r in self.rows
                        if r.symbol and self.roster.contains(r.symbol, self.roll_digits))
        else:
            named = sum(1 for r in self.rows if r.name)
        absent = self.roster.absent() if self.roster else []
        return {
            "total": total,
            "ok": ok,
            "needs_review": review,
            "named": named,
            "unnamed": total - named,
            "absent": len(absent),
            "absent_symbols": absent,
            "duplicates": len(self.duplicate_symbols()),
            "duplicate_sheets": sum(len(f) - 1
                                    for f in self.duplicate_symbols().values()),
            "identical_copies": len(self.copies) + len(self.rescans),
            "name_read": sum(1 for r in self.rows if r.name_on_sheet),
            "name_confirmed": sum(1 for r in self.rows
                                  if r.name_check == CONFIRMED),
            "name_mismatch": sum(1 for r in self.rows
                                 if r.name_check == MISMATCH),
            "mean_marks": round(sum(marks) / len(marks), 2) if marks else 0.0,
            "max_marks": max(marks) if marks else 0,
            "min_marks": min(marks) if marks else 0,
        }

    # ---- Excel -----------------------------------------------------------
    def write_copies(self) -> None:
        """Keep the list of identical files skipped, for later runs."""
        try:
            with self.copies_csv.open("w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f)
                w.writerow(["Copy", "Same file as"])
                w.writerows(self.copies)
        except OSError:
            pass

    def write_excel(self) -> Path | None:
        try:
            from openpyxl import Workbook
            from openpyxl.styles import Alignment, Font, PatternFill
            from openpyxl.utils import get_column_letter
        except ImportError:
            return None

        wb = Workbook()
        head_font = Font(bold=True, color="FFFFFF", size=11)
        head_fill = PatternFill("solid", fgColor="1B5E3A")
        warn_fill = PatternFill("solid", fgColor="FFF2CC")
        bad_fill = PatternFill("solid", fgColor="FCE4E4")
        centre = Alignment(horizontal="center")

        def style_header(ws, ncols: int) -> None:
            for c in range(1, ncols + 1):
                cell = ws.cell(row=1, column=c)
                cell.font = head_font
                cell.fill = head_fill
                cell.alignment = centre
            ws.freeze_panes = "A2"

        # --- Sheet 1: what was asked for - symbol number, name, marks ------
        ws = wb.active
        ws.title = "Results"
        if self.report_columns:
            self._results_sheet(ws, style_header, centre, warn_fill, bad_fill)
        else:
            self._results_sheet_classic(ws, style_header, centre, warn_fill,
                                        bad_fill)

        self._audit_sheets(wb, style_header, centre, warn_fill, bad_fill)
        try:
            wb.save(self.xlsx)
        except PermissionError:
            alt = self.dir / "final_results_locked.xlsx"
            wb.save(alt)
            return alt
        return self.xlsx

    # Plain-language status for the published sheet's Remarks column.
    REMARKS = {
        "OK": "",
        "NEEDS_REVIEW": "Provisional - check the sheet (see Needs Review)",
        "ROLL_UNREAD": "Roll/symbol number could not be read",
        "REGISTRATION_FAILED": "Sheet could not be read",
        "ERROR": "Sheet could not be read",
        "BLANK_PAGE_SKIPPED": "Blank page",
        "DUPLICATE_COPY": "Same sheet scanned twice - counted once",
    }

    def _results_sheet(self, ws, style_header, centre, warn_fill, bad_fill):
        """The publishable sheet, with the columns the operator chose.

        Whatever is left out, a row is never ambiguous: a sheet whose number is
        not on the list says so in the Name cell when there is no number
        column, and any result that is not final says why in Remarks.
        """
        from openpyxl.utils import get_column_letter

        cols = list(self.report_columns)
        id_label = (self.roster.id_label if self.roster and self.roster.id_label
                    else "Roll No.")
        has_prog = bool(self.roster and self.roster.has_programs())
        has_coll = bool(self.roster and self.roster.has_colleges())
        rows = [r for r in self.rows if r.status != "BLANK_PAGE_SKIPPED"]
        if "id" in cols:
            rows.sort(key=lambda x: (x.symbol == "", x.symbol.zfill(12)))
        else:
            rows.sort(key=lambda x: (not x.name, x.name.lower(), x.symbol))

        spec = []                               # (header, width, kind)
        for c in cols:
            if c == "id":
                spec.append((id_label, 18, "id"))
            elif c == "name":
                spec.append(("Name", 34, "name"))
                if has_prog:
                    spec.append(("Program", 26, "program"))
                if has_coll:
                    spec.append(("College", 30, "college"))
            elif c == "marks":
                spec.append(("Marks", 10, "marks"))
        if any(r.qset for r in rows):
            spec.append(("Set", 6, "qset"))
        spec.append(("Remarks", 46, "remarks"))
        ws.append([h for h, _, _ in spec])

        for r in rows:
            vals = []
            for _, _, kind in spec:
                if kind == "id":
                    vals.append(r.symbol or "UNREAD")
                elif kind == "name":
                    nm = r.name
                    if not nm and "id" not in cols:
                        nm = (f"NOT ON LIST (number read: {r.symbol})"
                              if r.symbol else "NUMBER UNREADABLE")
                    vals.append(nm)
                elif kind == "program":
                    vals.append(r.program)
                elif kind == "college":
                    vals.append(r.college)
                elif kind == "marks":
                    vals.append(r.marks)
                elif kind == "qset":
                    vals.append(r.qset)
                else:
                    vals.append(r.remark or self.REMARKS.get(r.status, r.status))
            ws.append(vals)
        style_header(ws, len(spec))
        for i, (_, w, _) in enumerate(spec, start=1):
            ws.column_dimensions[get_column_letter(i)].width = w

        kinds = [k for _, _, k in spec]
        for row, r in zip(ws.iter_rows(min_row=2, max_col=len(spec)), rows):
            cell = dict(zip(kinds, row))
            if "marks" in cell:
                cell["marks"].alignment = centre
            if "id" in cell:
                cell["id"].alignment = centre
            if not r.symbol or r.status in ("REGISTRATION_FAILED", "ERROR"):
                for c in row:
                    c.fill = bad_fill
                continue
            if "name" in cell:
                if not r.name:
                    cell["name"].fill = bad_fill if "id" not in cols else warn_fill
                if r.name_check == MISMATCH:
                    cell["name"].fill = bad_fill
            if r.status != "OK":
                cell["remarks"].fill = warn_fill
                if "marks" in cell:
                    cell["marks"].fill = warn_fill
            elif r.remark:
                cell["remarks"].fill = warn_fill

    def _results_sheet_classic(self, ws, style_header, centre, warn_fill,
                               bad_fill):
        ws.append(["Symbol_Number", "Name", "Program", "College", "Marks",
                   "Name_Check"])
        for r in sorted(self.rows, key=lambda x: (x.symbol == "", x.symbol)):
            ws.append([r.symbol or "UNREAD", r.name, r.program, r.college,
                       r.marks, r.name_check])
        style_header(ws, 6)
        ws.column_dimensions["A"].width = 20
        ws.column_dimensions["B"].width = 32
        ws.column_dimensions["C"].width = 44
        ws.column_dimensions["D"].width = 42
        ws.column_dimensions["E"].width = 12
        ws.column_dimensions["F"].width = 14
        for row in ws.iter_rows(min_row=2, min_col=1, max_col=6):
            row[4].alignment = centre
            row[5].alignment = centre
            if row[0].value == "UNREAD":
                for c in row:
                    c.fill = bad_fill
                continue
            if not row[1].value:
                # Name not on the roster: tint it so the gap is obvious rather
                # than looking like a candidate with a blank name.
                row[1].fill = warn_fill
            if not row[2].value:
                # Likewise a program the candidate list never stated - a blank
                # to be filled in, not a candidate without a program.
                row[2].fill = warn_fill
            if not row[3].value:
                # And a college: the sheet carries no college field, so a blank
                # here means the symbol number is not on any list we were given.
                row[3].fill = warn_fill
            # A name that disagrees with the symbol number is the one failure
            # that puts a score on the wrong person, so it is coloured on the
            # publishable tab and not left to the audit sheets.
            if row[5].value == MISMATCH:
                row[1].fill = bad_fill
                row[5].fill = bad_fill
            elif row[5].value == READ_ONLY:
                row[5].fill = warn_fill

    def _audit_sheets(self, wb, style_header, centre, warn_fill, bad_fill):
        """Every tab after Results: the audit trail behind the marks."""
        from openpyxl.utils import get_column_letter

        # --- Sheet 2: full audit detail ------------------------------------
        ws2 = wb.create_sheet("Details")
        ws2.append(RESULT_HEADER)
        for r in self.rows:
            ws2.append(r.as_list())
        style_header(ws2, len(RESULT_HEADER))
        for i, w in enumerate([18, 32, 44, 42, 16, 14, 34, 9, 10, 8, 13, 11, 13,
                               11, 40], start=1):
            ws2.column_dimensions[get_column_letter(i)].width = w
        status_col = RESULT_HEADER.index("Status")
        for row in ws2.iter_rows(min_row=2):
            # Tinted on the status, looked up by name: the audit sheet gains a
            # column now and then, and a hard-coded position quietly starts
            # colouring the wrong one.
            if row[status_col].value and row[status_col].value != "OK":
                for c in row:
                    c.fill = warn_fill

        # --- Sheet 3: review queue -----------------------------------------
        ws3 = wb.create_sheet("Needs Review")
        ws3.append(REVIEW_HEADER)
        if self.review_csv.exists():
            with self.review_csv.open("r", newline="", encoding="utf-8-sig") as f:
                rd = csv.reader(f)
                next(rd, None)
                # A sheet scanned twice is looked at once: its copy's entries
                # go, the original's stay.
                skip = {c for c, _ in self.rescans}
                for rec in rd:
                    if rec and rec[0] in skip:
                        continue
                    ws3.append(rec)
        style_header(ws3, len(REVIEW_HEADER))
        for i, w in enumerate([34, 18, 32, 34, 46, 9, 11], start=1):
            ws3.column_dimensions[get_column_letter(i)].width = w
        # The number and name as the candidate wrote them, beside each row, so
        # a wrong or unread number can be settled without opening the scan.
        widest = 0
        pic_col = get_column_letter(len(REVIEW_HEADER) + 1)
        for i in range(2, ws3.max_row + 1):
            fn = ws3.cell(row=i, column=1).value or ""
            sym = ws3.cell(row=i, column=2).value or ""
            path = self.name_strip_path(str(sym), str(fn))
            if path is not None:
                widest = max(widest, self._embed_strip(ws3, f"{pic_col}{i}", i, path))
        if widest:
            hc = ws3.cell(row=1, column=len(REVIEW_HEADER) + 1,
                          value="As written on the sheet (number | name)")
            from copy import copy
            hc.font = copy(ws3.cell(row=1, column=1).font)
            hc.fill = copy(ws3.cell(row=1, column=1).fill)
            hc.alignment = copy(ws3.cell(row=1, column=1).alignment)
            ws3.column_dimensions[pic_col].width = max(30, round(widest / 7) + 2)

        # --- Sheet 4: run summary ------------------------------------------
        ws4 = wb.create_sheet("Summary")
        s = self.summary()
        ws4.append(["Metric", "Value"])
        rows_meta = [
            ("Sheets matched to the student list", s["named"]),
            ("Sheets NOT on the student list", s["unnamed"]),
            ("On the list but no sheet scanned", s["absent"]),
        ] if self.roster else [("Names", "no roster supplied - see Name Verification")]
        if self.roster is not None and self.roster.has_programs():
            filled = sum(1 for r in self.rows if r.program)
            rows_meta += [
                ("Programs filled from candidate list", filled),
                # A blank is either a symbol number the list does not carry or
                # one whose list never stated a program - both are "look this
                # up by hand", so they are not split apart here.
                ("Program blank (not listed, or list did not state one)",
                 len(self.rows) - filled),
            ]
        if self.roster is not None and self.roster.has_colleges():
            with_college = sum(1 for r in self.rows if r.college)
            rows_meta += [
                ("Colleges filled from candidate list", with_college),
                ("College blank (symbol number on no list given)",
                 len(self.rows) - with_college),
            ]
        for k, v in [
            ("Sheets processed", s["total"]),
            ("Scored cleanly", s["ok"]),
            ("Needs manual review", s["needs_review"]),
            *rows_meta,
            ("Duplicate symbol numbers", s["duplicates"]),
            ("...extra sheets involved", s["duplicate_sheets"]),
            ("Copies counted once", s["identical_copies"]),
            ("Names read from the sheet", s["name_read"]),
            ("...confirmed against the list", s["name_confirmed"]),
            ("...DISAGREEING with the list", s["name_mismatch"]),
            ("Mean marks", s["mean_marks"]),
            ("Highest marks", s["max_marks"]),
            ("Lowest marks", s["min_marks"]),
        ]:
            ws4.append([k, v])
        style_header(ws4, 2)
        ws4.column_dimensions["A"].width = 30
        ws4.column_dimensions["B"].width = 16

        dupes = self.duplicate_symbols()
        if dupes:
            ws5 = wb.create_sheet("Duplicates")
            ws5.append(["Symbol_Number", "Occurrences", "Files"])
            for sym, files in sorted(dupes.items()):
                ws5.append([sym, len(files), "; ".join(files)])
            style_header(ws5, 3)
            ws5.column_dimensions["A"].width = 20
            ws5.column_dimensions["B"].width = 14
            ws5.column_dimensions["C"].width = 80

        if self.copies or self.rescans:
            ws7 = wb.create_sheet("Copies (counted once)")
            ws7.append(["Copy", "Same sheet as", "Note"])
            for dup, first in self.copies:
                ws7.append([dup, first, "identical file - counted once"])
            for dup, first in self.rescans:
                ws7.append([dup, first, "same roll number and same answers - "
                                        "the sheet was scanned twice, counted once"])
            style_header(ws7, 3)
            ws7.column_dimensions["A"].width = 34
            ws7.column_dimensions["B"].width = 34
            ws7.column_dimensions["C"].width = 40

        if s.get("absent_symbols"):
            ws6 = wb.create_sheet("No Sheet Scanned")
            ws6.append([self.roster.id_label or "Symbol_Number", "Name",
                        "Program", "College"])
            for sym in s["absent_symbols"]:
                ws6.append([sym, self.roster.names.get(sym, ""),
                            self.roster.programs.get(sym, ""),
                            self.roster.colleges.get(sym, "")])
            style_header(ws6, 4)
            ws6.column_dimensions["A"].width = 20
            ws6.column_dimensions["B"].width = 32
            ws6.column_dimensions["C"].width = 44
            ws6.column_dimensions["D"].width = 42

        self._add_name_verification(wb, style_header, centre,
                                    warn_fill, bad_fill)

    # ---- handwritten-name verification sheet -----------------------------
    def _add_name_verification(self, wb, style_header, centre,
                               warn_fill, bad_fill,
                               max_rows: int = 1200, strip_height: int = 44) -> None:
        """Paste each cropped handwritten name next to its symbol number.

        The name row is handwriting, so it is never decoded (see
        :func:`omr.annotate.save_name_strip`). Embedding the crop lets a person
        read the name straight out of the workbook - to check a roster match,
        or to type the name in by hand when no roster was supplied - without
        digging through the scans folder.
        """
        strips = [(r, self.name_strip_path(r.symbol, r.file_name)) for r in self.rows]
        strips = [(r, p) for r, p in strips if p is not None]
        if not strips:
            return
        try:
            import io

            from openpyxl.drawing.image import Image as XLImage
            from PIL import Image as PILImage
        except ImportError:
            return

        ws = wb.create_sheet("Name Verification")
        ws.append(["Symbol_Number", "Name", "Read from the sheet", "Check",
                   "As written on the sheet"])
        style_header(ws, 5)
        ws.column_dimensions["A"].width = 20
        ws.column_dimensions["B"].width = 32
        ws.column_dimensions["C"].width = 32
        ws.column_dimensions["D"].width = 12
        # Roughly half the source crop's height: enough to read handwriting,
        # small enough that 850 of them stay a few MB.
        target_h = strip_height
        widest = 0

        strips.sort(key=lambda t: (t[0].symbol == "", t[0].symbol, t[0].file_name))
        for i, (r, path) in enumerate(strips[:max_rows], start=2):
            ws.cell(row=i, column=1, value=r.symbol or f"UNREAD ({r.file_name})")
            ws.cell(row=i, column=2, value=r.name)
            ws.cell(row=i, column=3, value=r.name_on_sheet)
            chk = ws.cell(row=i, column=4, value=r.name_check)
            chk.alignment = centre
            # The whole point of this tab is putting the machine's reading and
            # the actual handwriting side by side, so a disagreement is
            # coloured here rather than only counted on the summary.
            if r.name_check == MISMATCH:
                for col in (2, 3, 4):
                    ws.cell(row=i, column=col).fill = bad_fill
            elif r.name_check == READ_ONLY:
                chk.fill = warn_fill
            widest = max(widest, self._embed_strip(ws, f"E{i}", i, path, target_h))

        # Excel column width is roughly one character per 7 px; size column E
        # to the crops so none of them is clipped.
        ws.column_dimensions["E"].width = max(30, round(widest / 7) + 2)

        if len(strips) > max_rows:
            ws.cell(row=max_rows + 2, column=1,
                    value=f"... {len(strips) - max_rows} more in name_strips/")
