"""Candidate roster: symbol number -> name.

The name on the answer sheet is *handwritten*, not bubbled, so it cannot be
read by mark recognition and this program refuses to guess at it (a wrong name
attached to a published score is worse than no name at all).

The authoritative source of names is the registration roster the exam office
already holds. This module loads that list - CSV, Excel, JSON, PDF, or a whole
folder of the university's per-college candidate lists - and joins it onto the
results by symbol number.

Where the list also states a program or a college, those are carried alongside
the name, so a scanned sheet's symbol number fills in all three. The sheet
itself carries none of them - only the bubbled number - so each is a lookup or
nothing at all.

Symbol numbers are matched forgivingly, because a roster that has been through
Excel almost always has the leading zeros eaten off ("01234567" -> 1234567).
Every number is therefore indexed under its raw, zero-stripped and zero-padded
forms. Matching is exact-after-normalisation; nothing is fuzzy-matched.
"""
from __future__ import annotations

import csv
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

# Header names accepted for each column, lower-cased with non-letters removed.
SYMBOL_ALIASES = {
    "symbolnumber", "symbolno", "symbol", "symbolnum", "sym", "symno",
    "rollnumber", "rollno", "roll", "regno", "registrationnumber",
    "registrationno", "examroll", "examrollno", "candidateno", "candidateid",
    "seatno", "seatnumber", "admitcardno",
}
NAME_ALIASES = {
    "name", "candidatename", "studentname", "fullname", "candidate",
    "student", "examineename", "applicantname", "nameofcandidate",
    "nameofstudent",
}
PROGRAM_ALIASES = {
    "program", "programme", "course", "faculty", "stream", "subject",
    "programname", "programmename", "coursename", "appliedprogram",
    "programapplied", "programmeapplied",
}
COLLEGE_ALIASES = {
    "college", "collegename", "nameofcollege", "institution",
    "institutionname", "institute", "campus", "campusname", "school",
}


# The candidate list for this exam, bundled with the program so a run needs
# only a master sheet and a folder of scans. Rebuild it with
# ``tools/build_candidates.py`` if the exam office issues a corrected list.
BUNDLED = Path(__file__).resolve().parent / "data" / "candidates.json"


def bundled_roster(digits: int = 8) -> "Roster | None":
    """The built-in candidate list, or None if it was not bundled."""
    if not BUNDLED.exists():
        return None
    try:
        r = Roster.load(BUNDLED, digits)
    except ValueError:
        return None
    r.source = f"built-in candidate list ({r.entries} candidates)"
    r.bundled = True
    return r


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


def _norm_header(h: object) -> str:
    return "".join(ch for ch in str(h or "").lower() if ch.isalnum())


def _keys(symbol: object, digits: int = 8) -> list[str]:
    """Every spelling of a symbol number we are willing to match on."""
    s = str(symbol or "").strip()
    if not s:
        return []
    # "1234567.0" - Excel turned the number into a float somewhere.
    if s.endswith(".0") and s[:-2].isdigit():
        s = s[:-2]
    s = s.replace(" ", "")
    out = [s]
    if s.isdigit():
        stripped = s.lstrip("0") or "0"
        out.append(stripped)
        if len(stripped) <= digits:
            out.append(stripped.zfill(digits))
    # de-duplicate, keep order
    seen: set[str] = set()
    return [k for k in out if not (k in seen or seen.add(k))]


@dataclass
class Roster:
    """A symbol-number -> name lookup loaded from an external file."""

    names: dict[str, str] = field(default_factory=dict)   # alias key -> name
    # Optional, and only populated when the list states one. Kept in a separate
    # map rather than forced into ``names`` so a roster without programs
    # behaves exactly as it always did.
    programs: dict[str, str] = field(default_factory=dict)  # alias key -> program
    # Likewise the college. The university's own lists are per college, so this
    # is stated by the file itself rather than worked out from anything.
    colleges: dict[str, str] = field(default_factory=dict)  # alias key -> college
    source: str = ""
    entries: int = 0                    # rows that yielded a usable pair
    duplicates: list[str] = field(default_factory=list)
    skipped: int = 0                    # rows missing a symbol or a name
    # Each roster row is filed under several alias spellings of its symbol
    # number but has exactly one primary key, so "who never turned up" counts
    # candidates rather than aliases - and stays right when two candidates
    # share a name.
    primary_of: dict[str, str] = field(default_factory=dict)   # alias -> primary
    bundled: bool = False               # came from the built-in list, not a file
    # What the file itself called its columns, so the report can use the
    # same words ("Roll No.", "Symbol Number") the institution does.
    id_label: str = ""
    name_label: str = ""
    headers: list[str] = field(default_factory=list)   # heading row, as found
    sheets_used: list[str] = field(default_factory=list)
    # Anything about the file the operator should hear before trusting it.
    warnings: list[str] = field(default_factory=list)
    # primary number -> every name it was listed under (first one is kept).
    dup_names: dict[str, list[str]] = field(default_factory=dict)
    _matched: set[str] = field(default_factory=set)

    # ---- lookup ----------------------------------------------------------
    def primary_names(self) -> dict[str, str]:
        """One entry per candidate: primary symbol number -> name.

        ``names`` is keyed by every alias spelling of a number, so it is the
        wrong thing to search when matching a name back to a candidate - it
        would offer the same person three times.
        """
        out: dict[str, str] = {}
        for alias, primary in self.primary_of.items():
            nm = self.names.get(alias)
            if nm:
                out.setdefault(primary, nm)
        return out

    def _primary(self, symbol: str, digits: int = 8) -> str | None:
        for k in _keys(symbol, digits):
            if k in self.primary_of:
                return self.primary_of[k]
        return None

    def contains(self, symbol: str, digits: int = 8) -> bool:
        """Is this number on the list at all? (No side effects.)"""
        return self._primary(symbol, digits) is not None

    def is_duplicate(self, symbol: str, digits: int = 8) -> list[str]:
        """Names listed under this number if it appears more than once, else []."""
        p = self._primary(symbol, digits)
        return self.dup_names.get(p, []) if p else []

    @property
    def has_names(self) -> bool:
        return bool(self.names)

    def lookup(self, symbol: str, digits: int = 8) -> str:
        """Name for a number ("" if none), and record that its sheet turned up.

        A list without names still records the match, so "no sheet scanned"
        stays right for a numbers-only list.
        """
        p = self._primary(symbol, digits)
        if p is None:
            return ""
        self._matched.add(p)
        return self.names.get(p, "")

    def lookup_program(self, symbol: str, digits: int = 8) -> str:
        """Program for a symbol number, or "" when the list did not state one.

        Deliberately silent rather than approximate: an unknown program is a
        blank cell someone can fill, while a guessed one is a wrong result
        slip nobody catches.
        """
        for k in _keys(symbol, digits):
            hit = self.programs.get(k)
            if hit:
                return hit
        return ""

    def lookup_college(self, symbol: str, digits: int = 8) -> str:
        """College for a symbol number, or "" when the list did not name one.

        Silent for the same reason as the program: the sheet says nothing
        about a college, so an unknown one is a blank to be filled in by hand
        and never a nearby guess.
        """
        for k in _keys(symbol, digits):
            hit = self.colleges.get(k)
            if hit:
                return hit
        return ""

    def has_programs(self) -> bool:
        return bool(self.programs)

    def has_colleges(self) -> bool:
        return bool(self.colleges)

    def absent(self) -> list[str]:
        """Roster candidates whose sheet never turned up in the batch.

        For an entrance exam that is the absentee list - or a warning that
        scans are missing - so it is worth surfacing either way.
        """
        return sorted(set(self.primary_of.values()) - self._matched)

    def __bool__(self) -> bool:
        return bool(self.primary_of)

    # ---- loading ---------------------------------------------------------
    @classmethod
    def load(cls, path: Path, digits: int = 8, id_col: str | None = None,
             name_col: str | None = None) -> "Roster":
        """Load a student list from Excel (.xlsx/.xls), CSV, JSON or PDF.

        The roll/symbol-number column and the name column are found by their
        headings, whatever the spelling ("Roll No.", "Symbol Number",
        "Roll/Symbol No", "Student Name", First/Last name columns...), and the
        heading row may sit below a few title rows. ``id_col`` / ``name_col``
        force a column by its heading text when the guess is wrong; pass
        ``name_col=""`` to load numbers only.

        Raises ValueError with a message aimed at the operator, not a stack
        trace, when the file cannot be understood.
        """
        p = Path(path)
        if not p.exists():
            raise ValueError(f"student list not found: {p}")
        if p.is_dir():
            return cls.from_candidates(p, digits)
        suffix = p.suffix.lower()
        if suffix in (".xlsx", ".xlsm", ".xltx", ".xls"):
            tables = _read_workbook(p)
        elif suffix == ".json":
            tables = [("", _read_json(p))]
        elif suffix == ".pdf":
            tables = [("", _read_pdf(p, digits))]
        else:
            tables = [("", _read_csv(p))]

        tables = [(n, rows) for n, rows in tables if rows]
        if not tables:
            raise ValueError(f"the student list is empty: {p.name}")

        roster = cls(source=p.name)
        used = 0
        seen_headers: list[str] = []
        for sheet, rows in tables:
            lay = _detect_layout(rows, digits, id_col, name_col)
            where = f"sheet '{sheet}'" if sheet and len(tables) > 1 else p.name
            if lay is None:
                seen_headers += [c for r in rows[:5] for c in r if c][:12]
                if len(tables) > 1:
                    roster.warnings.append(
                        f"{where}: skipped - no roll/symbol number column found")
                continue
            used += 1
            if not roster.id_label:
                roster.id_label = lay.id_label
                roster.name_label = lay.name_label
                roster.headers = lay.headers
            roster.warnings += [f"{where}: {w}" if len(tables) > 1 else w
                                for w in lay.notes]
            roster._ingest(rows, lay, digits, sheet)
            roster.sheets_used.append(sheet or p.name)

        if not used:
            shown = ", ".join(dict.fromkeys(str(h) for h in seen_headers)) or "none"
            what = f"a column headed '{id_col}'" if id_col else \
                "a roll number / symbol number column"
            raise ValueError(
                f"could not find {what} in {p.name}.\n\n"
                f"Text found near the top: {shown}\n\n"
                f"Give the column a heading such as 'Roll No.' or 'Symbol No.' "
                f"and load the file again.")
        if not roster.entries:
            raise ValueError(
                f"found the '{roster.id_label}' column in {p.name} but no row "
                f"under it holds a usable number.")
        return roster

    def _ingest(self, rows: list[list[str]], lay: "_Layout", digits: int,
                sheet: str) -> None:
        """File every data row of one table under its roll/symbol number."""
        id_norm = _norm_header(lay.id_label)
        bad_examples: list[str] = []
        bad = 0
        for rno, rec in enumerate(rows[lay.body_start:], start=lay.body_start + 1):
            def cell(i: int | None) -> str:
                return str(rec[i]).strip() if i is not None and i < len(rec) else ""

            raw_id = _clean_number(cell(lay.id_idx))
            if not raw_id:
                if any(str(c).strip() for c in rec):
                    self.skipped += 1
                continue
            if _norm_header(raw_id) == id_norm:
                continue                     # the heading repeated on a new page
            if not raw_id.isdigit():
                # A sheet can only bubble digits, so an ID with letters or
                # dashes in it can never be matched. It is reported, not mangled
                # into digits on a guess.
                bad += 1
                if len(bad_examples) < 4:
                    bad_examples.append(f"'{cell(lay.id_idx)}' (row {rno})")
                continue
            if lay.name_idx is not None:
                name = cell(lay.name_idx)
            else:
                name = " ".join(cell(i) for i in lay.name_parts if cell(i))
            name = " ".join(name.split())
            keys = _keys(raw_id, digits)
            primary = keys[0]
            program = cell(lay.program_idx)
            college = cell(lay.college_idx)

            hit = next((k for k in keys if k in self.primary_of), None)
            if hit is not None:
                # The same number twice ("0123" and "123" count as the same,
                # since the sheet cannot tell them apart). The first row is
                # kept and every result carrying this number is sent to review.
                existing = self.primary_of[hit]
                self.duplicates.append(existing)
                self.dup_names.setdefault(
                    existing, [self.names.get(existing, "")]).append(name)
                continue
            for k in keys:
                if name:
                    self.names.setdefault(k, name)
                self.primary_of.setdefault(k, primary)
                if program:
                    self.programs.setdefault(k, program)
                if college:
                    self.colleges.setdefault(k, college)
            self.entries += 1
        if bad:
            self.warnings.append(
                f"{bad} row(s) skipped because the {lay.id_label} is not a plain "
                f"number, e.g. {', '.join(bad_examples)}")

    @classmethod
    def from_candidates(cls, folder: Path, digits: int = 8) -> "Roster":
        """Build a roster straight from a folder of per-college exam lists.

        Saves the operator a conversion step: point ``--roster`` at the folder
        the exam office sent and the names and programs come out of it.
        """
        from .candidates import CandidateBook

        book = CandidateBook.load_dir(folder)
        roster = cls(source=f"{Path(folder).name} ({len(book.files_read)} lists)")
        for c in book.candidates():
            keys = _keys(c.symbol, digits)
            if not keys or not c.name:
                roster.skipped += 1
                continue
            if keys[0] in roster.names and roster.names[keys[0]] != c.name:
                roster.duplicates.append(keys[0])
            for k in keys:
                roster.names.setdefault(k, c.name)
                roster.primary_of.setdefault(k, keys[0])
                if c.program:
                    roster.programs.setdefault(k, c.program)
                if c.college:
                    roster.colleges.setdefault(k, c.college)
            roster.entries += 1
        if not roster.entries:
            raise ValueError(f"no usable symbol/name pairs found in {folder}")
        return roster


# ---- readers -------------------------------------------------------------
def _read_csv(path: Path) -> list[list[str]]:
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    return [r for r in csv.reader(text.splitlines(), dialect) if any(c.strip() for c in r)]


def _excel_cell(v: object) -> str:
    """One spreadsheet value as text, without Excel's float artefacts."""
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))                 # 1234567.0 -> "1234567"
    return str(v).strip()


def _read_workbook(path: Path) -> list[tuple[str, list[list[str]]]]:
    """Every sheet of a workbook as (sheet name, rows of text).

    Handles .xlsx, genuine old-style .xls, and the ".xls" files many web
    systems export, which are really HTML tables. Which one it is is decided
    from the file's first bytes, not its extension.
    """
    head = path.read_bytes()[:8]
    if head.startswith(b"PK"):                          # .xlsx / .xlsm
        try:
            from openpyxl import load_workbook
        except ImportError as e:                        # pragma: no cover
            raise ValueError("reading Excel needs openpyxl "
                             "(pip install openpyxl)") from e
        try:
            wb = load_workbook(path, read_only=True, data_only=True)
        except Exception as e:
            raise ValueError(f"{path.name} could not be opened as an Excel "
                             f"workbook ({e}). Is it open or damaged?") from e
        out = []
        for ws in wb.worksheets:
            if getattr(ws, "sheet_state", "visible") != "visible":
                continue                       # hidden sheets are not the list
            rows = []
            for r in ws.iter_rows(values_only=True):
                cells = [_excel_cell(c) for c in r]
                if any(cells):
                    rows.append(cells)
            out.append((ws.title, rows))
        wb.close()
        return out
    if head.startswith(b"\xd0\xcf\x11\xe0"):            # old binary .xls
        try:
            import xlrd
        except ImportError as e:
            raise ValueError(
                f"{path.name} is an old-style .xls file. Open it in Excel and "
                f"'Save As' .xlsx, then load that.") from e
        book = xlrd.open_workbook(str(path))
        out = []
        for sh in book.sheets():
            if getattr(sh, "visibility", 0):
                continue
            rows = []
            for i in range(sh.nrows):
                cells = [_excel_cell(c) for c in sh.row_values(i)]
                if any(cells):
                    rows.append(cells)
            out.append((sh.name, rows))
        return out
    # An HTML table saved with an .xls name.
    text = path.read_text(encoding="utf-8", errors="replace")
    if "<t" in text.lower():
        return [("", _html_rows(text))]
    return [("", _read_csv(path))]


def _html_rows(text: str) -> list[list[str]]:
    import html as _html
    rows = []
    for tr in re.findall(r"<tr\b.*?</tr>", text, flags=re.S | re.I):
        cells = re.findall(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", tr, flags=re.S | re.I)
        cells = [" ".join(_html.unescape(re.sub(r"<[^>]+>", " ", c)).split())
                 for c in cells]
        if any(cells):
            rows.append(cells)
    return rows


def _read_json(path: Path) -> list[list[str]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        # Either {symbol: name} or {symbol: {"name": ..., "program": ...}}.
        # The second form carries the extra columns, so its keys become
        # headers and the symbol number is put back as a column of its own.
        vals = list(data.values())
        if vals and isinstance(vals[0], dict):
            fields = list(vals[0].keys())
            header = ["Symbol_Number"] + fields
            return [header] + [
                [str(k)] + [str(rec.get(f, "") or "") for f in fields]
                for k, rec in data.items() if isinstance(rec, dict)
            ]
        return [["Symbol_Number", "Name"]] + [[str(k), str(v)] for k, v in data.items()]
    if isinstance(data, list) and data and isinstance(data[0], dict):
        header = list(data[0].keys())
        return [header] + [[str(rec.get(h, "")) for h in header] for rec in data]
    raise ValueError(
        f"{path.name}: expected a JSON object of symbol -> name, or a list of objects"
    )


def _read_pdf(path: Path, digits: int = 8) -> list[list[str]]:
    """Pull symbol/name pairs out of a published candidate-list PDF.

    Exam offices hand these out as PDFs far more often than as spreadsheets,
    so the roster loader reads them directly rather than making someone
    retype 850 rows.

    Words are recovered with their coordinates and re-assembled into rows by
    vertical position, because a PDF has no notion of a table - only glyphs at
    points. Two candidate lists printed side by side therefore land on the
    same row, so a row carrying several symbol numbers is split back into one
    record per number.

    Only PDFs with a real text layer can be read. A scanned/photographed list
    is just an image and raises a message saying so, rather than silently
    returning an empty roster.
    """
    mu = _pymupdf()
    if mu is None:
        raise ValueError(
            "reading a PDF roster needs PyMuPDF (pip install pymupdf); "
            "or export the candidate list as CSV or Excel"
        )

    rows: list[list[str]] = []
    with mu.open(str(path)) as doc:
        if doc.page_count == 0:
            raise ValueError(f"{path.name} has no pages")
        for page in doc:
            words = page.get_text("words")     # (x0,y0,x1,y1,word,blk,ln,wn)
            if not words:
                continue
            for line in _group_rows(words):
                cells = [w[4] for w in line]
                # Column headers are only ever used to recognise a header and
                # drop it. Their own layout is never trusted: a PDF splits
                # "Symbol No." into two words, so the header's cell count has
                # nothing to do with the data's.
                if _looks_like_header(cells):
                    continue
                rows.append(cells)

    if not rows:
        raise ValueError(
            f"no text could be extracted from {path.name}. If it is a scanned "
            f"or photographed candidate list it holds only an image, and the "
            f"names have to come from a CSV, Excel or text-based PDF instead."
        )

    # Some lists print the name before the symbol number. Which way round it is
    # cannot be told from a single row - in a name-first list the words after a
    # symbol number are the *next* candidate's name - so both readings are run
    # over the whole document and the one that yields more names wins.
    after = [r for c in rows for r in _split_records(c, digits, before=False)]
    before = [r for c in rows for r in _split_records(c, digits, before=True)]
    best = before if len(before) > len(after) else after
    if not best:
        raise ValueError(
            f"found text in {path.name} but no symbol-number/name pairs. "
            f"Expected rows like '00101  EXAMPLE STUDENT'."
        )
    return [["Symbol_Number", "Name"]] + best


def _group_rows(words: list, tol: float = 0.6) -> list[list]:
    """Cluster PDF words into visual rows, each sorted left to right.

    ``tol`` is a fraction of the word height: glyphs whose vertical centres sit
    closer than that belong to the same printed line, which tolerates the
    baseline jitter of mixed font sizes without merging adjacent rows.
    """
    if not words:
        return []
    items = sorted(words, key=lambda w: ((w[1] + w[3]) / 2, w[0]))
    out: list[list] = []
    cur: list = [items[0]]
    cy = (items[0][1] + items[0][3]) / 2
    hgt = max(1.0, items[0][3] - items[0][1])
    for w in items[1:]:
        c = (w[1] + w[3]) / 2
        if abs(c - cy) <= tol * hgt:
            cur.append(w)
        else:
            out.append(sorted(cur, key=lambda w: w[0]))
            cur, cy = [w], c
            hgt = max(1.0, w[3] - w[1])
    out.append(sorted(cur, key=lambda w: w[0]))
    return out


def _is_symbol_token(tok: str, digits: int) -> bool:
    """A bare run of digits the right length to be a symbol number.

    Bounded at both ends so a serial number ("1", "27") in the first column
    and a phone number or date are not mistaken for one.
    """
    t = tok.strip()
    return t.isdigit() and max(4, digits - 3) <= len(t) <= digits + 3


def _split_records(cells: list[str], digits: int,
                   before: bool = False) -> list[list[str]]:
    """Turn one visual row into [symbol, name] records.

    With ``before=False`` the name is the alphabetic text *following* a symbol
    number, up to the next one; with ``before=True`` it is the text preceding
    it. Either way the leading serial column and any trailing marks or remarks
    columns fall away without the layout having to be described anywhere.
    """
    idx = [i for i, c in enumerate(cells) if _is_symbol_token(c, digits)]
    if not idx:
        return []
    out: list[list[str]] = []
    for n, i in enumerate(idx):
        if before:
            start = idx[n - 1] + 1 if n else 0
            span = cells[start:i]
        else:
            end = idx[n + 1] if n + 1 < len(idx) else len(cells)
            span = cells[i + 1:end]
        parts = [c for c in span if any(ch.isalpha() for ch in c)]
        name = " ".join(parts).strip(" .,-	")
        if name:
            out.append([cells[i], name])
    return out


# ---- column detection ----------------------------------------------------
def _looks_like_header(row: list) -> bool:
    norm = {_norm_header(c) for c in row}
    return bool(norm & SYMBOL_ALIASES) or bool(norm & NAME_ALIASES)


def _pick_program(header: list) -> int | None:
    """Locate a program column, by header only.

    There is no shape to fall back on - a program column looks like any other
    text column - so an unlabelled one is simply not found, and the program
    stays blank rather than being filled from whatever column happened to sit
    in that position.
    """
    norm = [_norm_header(c) for c in header]
    return next((i for i, h in enumerate(norm) if h in PROGRAM_ALIASES), None)


def _pick_college(header: list) -> int | None:
    """Locate a college column, by header only - see :func:`_pick_program`."""
    norm = [_norm_header(c) for c in header]
    return next((i for i, h in enumerate(norm) if h in COLLEGE_ALIASES), None)


def _pick_columns(header: list, body: list[list]) -> tuple[int | None, int | None]:
    """Locate the symbol and name columns, by header if possible."""
    norm = [_norm_header(c) for c in header]
    si = next((i for i, h in enumerate(norm) if h in SYMBOL_ALIASES), None)
    ni = next((i for i, h in enumerate(norm) if h in NAME_ALIASES), None)
    if si is not None and ni is not None:
        return si, ni

    # Fall back on shape: the symbol column is the one that is all digits,
    # the name column the first mostly-alphabetic one that is not it.
    sample = (body or [header])[:50]
    width = max((len(r) for r in sample), default=0)

    def digit_ratio(i: int) -> float:
        vals = [str(r[i]).strip() for r in sample if i < len(r) and str(r[i]).strip()]
        if not vals:
            return 0.0
        return sum(1 for v in vals if v.replace(".0", "").isdigit()) / len(vals)

    def alpha_ratio(i: int) -> float:
        vals = [str(r[i]).strip() for r in sample if i < len(r) and str(r[i]).strip()]
        if not vals:
            return 0.0
        return sum(1 for v in vals if any(ch.isalpha() for ch in v)) / len(vals)

    if si is None:
        cands = [i for i in range(width) if digit_ratio(i) >= 0.8]
        si = cands[0] if cands else None
    if ni is None:
        cands = [i for i in range(width) if i != si and alpha_ratio(i) >= 0.8]
        ni = cands[0] if cands else None
    return si, ni


# ---- general column detection (any institution's spreadsheet) ------------
#
# Headings are compared as word tokens, not as fixed strings, so every
# spelling of the same idea is caught: "Roll", "Roll No.", "Roll Num",
# "Roll Number", "Symbol No", "Sym. No.", "Roll/Symbol No.", "SYMBOL NUMBER
# (8 digits)". Token matching is also what keeps "Enrollment" (which merely
# contains the letters r-o-l-l) and "S.No." (a serial number) out.

def _tokens(h: object) -> list[str]:
    return re.findall(r"[a-z]+|\d+", str(h or "").lower())


# rank 2: the number the candidate bubbles on an OMR sheet
_ID_SHORT = {"sym", "symno", "symnum", "rno", "rollno", "rollnum"}
# rank 1: other ID-like headings, used only when no roll/symbol column exists
_ID_SECONDARY = {
    "regno", "regdno", "registrationno", "registrationnumber", "regnumber",
    "admitcardno", "admitno", "seatno", "seatnumber", "candidateno",
    "candidateid", "examno", "examnumber", "studentid", "studentno", "idno",
    "entranceno", "entrancenumber", "applicationno", "formno",
}


def _id_rank(h: object) -> int:
    t = _tokens(h)
    j = "".join(t)
    if not j or "name" in j:
        return 0                          # "Roll No & Name" cannot be split
    if any(x.startswith(("roll", "symbol")) for x in t) or j in _ID_SHORT:
        return 2
    if j in _ID_SECONDARY:
        return 1
    return 0


# Headings that contain "name" but are somebody else's name, or a thing's.
_NOT_A_PERSON = (
    "father", "mother", "guardian", "parent", "college", "school", "campus",
    "program", "course", "file", "user", "institut", "centre", "center",
    "subject", "faculty", "department", "board", "sheet", "company",
    "spouse", "husband", "wife", "district", "municipal", "province",
)
_BEST_NAME = {
    "name", "studentname", "candidatename", "fullname", "nameofstudent",
    "nameofcandidate", "studentsname", "candidatesname", "nameofthestudent",
    "nameofthecandidate", "examineename", "applicantname", "studentfullname",
    "nameinenglish", "nameenglish", "englishname", "fullnameinenglish",
}


def _name_kind(h: object) -> tuple[str, int] | None:
    """('full'|'first'|'middle'|'last', rank) for a name-like heading."""
    j = "".join(_tokens(h))
    if not j or any(b in j for b in _NOT_A_PERSON) or _id_rank(h):
        return None
    if j in {"firstname", "fname", "givenname", "forename", "first"}:
        return "first", 2
    if j in {"middlename", "mname", "middle"}:
        return "middle", 2
    if j in {"lastname", "lname", "surname", "familyname", "last"}:
        return "last", 2
    if j in _BEST_NAME:
        return "full", 3
    if "name" in j or j in {"candidate", "student", "examinee", "applicant"}:
        # A Devanagari copy of the name is a poorer second choice to English.
        low = any(x in j for x in ("nepali", "devanagari", "unicode"))
        return "full", 1 if low else 2
    return None


def _clean_number(s: str) -> str:
    s = str(s or "").strip().lstrip("'").replace(" ", "")
    if s.endswith(".0") and s[:-2].isdigit():
        s = s[:-2]
    return s


@dataclass
class _Layout:
    body_start: int                 # first data row
    headers: list[str]
    id_idx: int
    id_label: str
    name_idx: int | None = None
    name_parts: list[int] = field(default_factory=list)   # first/middle/last
    name_label: str = ""
    program_idx: int | None = None
    college_idx: int | None = None
    notes: list[str] = field(default_factory=list)


def _numeric_share(rows: list[list[str]], i: int) -> float:
    vals = [_clean_number(r[i]) for r in rows[:200] if i < len(r) and str(r[i]).strip()]
    return sum(v.isdigit() for v in vals) / len(vals) if vals else 0.0


def _detect_layout(rows: list[list[str]], digits: int = 8,
                   id_col: str | None = None,
                   name_col: str | None = None) -> _Layout | None:
    """Find the heading row and the ID / name columns of one table."""
    scan = rows[:30]
    hr: int | None = None
    if id_col:
        want = _norm_header(id_col)
        for i, r in enumerate(scan):
            if any(_norm_header(c) == want for c in r):
                hr = i
                break
        if hr is None:
            return None
    else:
        best = None
        for i, r in enumerate(scan):
            top = max((_id_rank(c) for c in r), default=0)
            if not top:
                continue
            score = top * 2 + (1 if any(_name_kind(c) for c in r) else 0)
            if best is None or score > best[0]:
                best = (score, i)
        hr = best[1] if best else None

    if hr is None:
        return _headerless_layout(rows, digits)

    headers = [str(c).strip() for c in rows[hr]]
    body = rows[hr + 1:]
    notes: list[str] = []

    if id_col:
        want = _norm_header(id_col)
        id_idx = next(i for i, c in enumerate(headers) if _norm_header(c) == want)
    else:
        cands = [(i, _id_rank(c)) for i, c in enumerate(headers) if _id_rank(c)]
        # Highest rank first; among equals, the one actually holding numbers.
        cands.sort(key=lambda t: (-t[1], -(_numeric_share(body, t[0]) >= 0.5), t[0]))
        id_idx = cands[0][0]
        rivals = [headers[i] for i, rk in cands[1:] if rk == cands[0][1]]
        if rivals:
            notes.append(
                f"more than one column could be the number on the sheet: "
                f"'{headers[id_idx]}' and {', '.join(repr(r) for r in rivals)}. "
                f"Using '{headers[id_idx]}' - choose the other if the OMR "
                f"sheets carry that one.")
    lay = _Layout(body_start=hr + 1, headers=headers, id_idx=id_idx,
                  id_label=headers[id_idx], notes=notes)

    if name_col == "":
        pass                                  # numbers only, by request
    elif name_col:
        want = _norm_header(name_col)
        hit = next((i for i, c in enumerate(headers) if _norm_header(c) == want), None)
        if hit is None:
            raise ValueError(f"there is no column headed '{name_col}'")
        lay.name_idx, lay.name_label = hit, headers[hit]
    else:
        kinds = {i: _name_kind(c) for i, c in enumerate(headers) if i != id_idx}
        full = sorted((i for i, k in kinds.items() if k and k[0] == "full"),
                      key=lambda i: (-kinds[i][1], i))
        parts = [next((i for i, k in kinds.items() if k and k[0] == part), None)
                 for part in ("first", "middle", "last")]
        parts = [i for i in parts if i is not None]
        if full:
            lay.name_idx, lay.name_label = full[0], headers[full[0]]
        elif parts:
            lay.name_parts = parts
            lay.name_label = " + ".join(headers[i] for i in parts)
        else:
            notes.append("no name column found - results will carry the "
                         "number and marks only")
    lay.program_idx = _pick_program(headers)
    lay.college_idx = _pick_college(headers)
    return lay


def _headerless_layout(rows: list[list[str]], digits: int) -> _Layout | None:
    """A list with no heading row at all: work the columns out from the data.

    Only a column of numbers at least four digits long counts, so a serial
    column (1, 2, 3...) is never mistaken for the roll number.
    """
    width = max((len(r) for r in rows[:200]), default=0)

    def long_numbers(i: int) -> float:
        vals = [_clean_number(r[i]) for r in rows[:200] if i < len(r) and str(r[i]).strip()]
        if not vals:
            return 0.0
        return sum(v.isdigit() and len(v) >= 4 for v in vals) / len(vals)

    ids = [i for i in range(width) if long_numbers(i) >= 0.9]
    if not ids:
        return None
    headers = [f"Column {i + 1}" for i in range(width)]
    notes = [f"the list has no heading row, so column {ids[0] + 1} was taken "
             f"as the roll/symbol number. Add headings to be certain."]
    if len(ids) > 1:
        notes.append(f"columns {', '.join(str(i + 1) for i in ids)} all hold "
                     f"long numbers")
    lay = _Layout(body_start=0, headers=headers, id_idx=ids[0],
                  id_label="Symbol No.", notes=notes)
    for i in range(width):
        if i in ids:
            continue
        vals = [str(r[i]).strip() for r in rows[:200] if i < len(r) and str(r[i]).strip()]
        if vals and sum(any(ch.isalpha() for ch in v) for v in vals) / len(vals) >= 0.9:
            lay.name_idx, lay.name_label = i, f"Column {i + 1}"
            break
    return lay


def write_roster_template(path: Path) -> Path:
    """Write a student list in the format the reader expects.

    One heading row - "Roll No." and "Name" - then one student per row. The
    roll-number column is stored as text so Excel keeps leading zeros (the
    reader restores them anyway, but what the operator sees should match the
    sheet). Three example rows show the shape; the operator replaces them.
    """
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    wb = Workbook()
    ws = wb.active
    ws.title = "Students"
    ws.append(["Roll No.", "Name"])
    # Made-up examples - never a real candidate.
    for roll, name in (("00101", "Example Student One"),
                       ("00102", "Example Student Two"),
                       ("00103", "Example Student Three")):
        ws.append([roll, name])
    green = PatternFill("solid", fgColor="1E7B4A")
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = green
        c.alignment = Alignment(horizontal="center")
    for r in range(2, 1002):
        ws.cell(row=r, column=1).number_format = "@"
        ws.cell(row=r, column=1).alignment = Alignment(horizontal="center")
    ws.column_dimensions["A"].width = 14
    ws.column_dimensions["B"].width = 34
    ws.freeze_panes = "A2"
    p = Path(path)
    wb.save(p)
    return p
