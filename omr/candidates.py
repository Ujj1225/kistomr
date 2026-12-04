"""Candidate list: symbol number -> name *and* program.

The exam office publishes its candidate lists as one file per college and
program - "KCC_BIT.xls", "HICAST_AG.xls" - and each one is a *triplicate*
attendance sheet rather than a spreadsheet. Despite the .xls extension they
are HTML tables written by the university's web system, so a normal Excel
reader cannot open them at all. Lists issued later come out of the same system
as genuine .xlsx workbooks, so both shapes are read here and yield the same
records.

This module reads that pile of files and folds it into a single lookup keyed
by symbol number, carrying the name, the program, the college and the exam
centre. That is what turns a scanned sheet's bubbled symbol number into a row
that says who the candidate is and which program they sat for.

Program resolution is deliberately evidence-based, never inventive:

  1. The file's own "Program:" heading wins wherever it is filled in.
  2. Where it is blank, the symbol-number ranges observed in the *labelled*
     files are used - the university allocates each program a contiguous block,
     so a blank file whose numbers land inside a known block is that program.
  3. A number outside every observed block is left blank and reported, because
     nothing in the data says what it is. Naming it would be a guess, and a
     wrong program on a published result is worse than an obvious gap.

``PROGRAM_OVERRIDES`` is the one place to fill in a block the files never name.
"""
from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from pathlib import Path

# Symbol-number prefix -> program name, for blocks the source files leave
# unlabelled. The exam office knows these; the files do not carry them.
#
# Both blocks below are the B.Tech AI program, whose *_AI.xls lists leave the
# "Program:" heading blank in every one. Confirmed by the exam office on 2026-08-21,
# along with the exact published wording.
#
# AI sits in its own block, 2660xxxx. 0263 is one further candidate,
# 01234567 - a correct symbol number, confirmed by the exam office, that simply falls
# outside the main block. It is listed explicitly rather than covered by a
# widened range, so it can never pull an unrelated number in with it.
#
# B.Tech AI and B.Tech Biotechnology (2650xxxx) are different programs. They
# share a naming style and nothing else; never infer one from the other.
PROGRAM_OVERRIDES: dict[str, str] = {
    "2660": "BACHELOR OF TECHNOLOGY IN ARTIFICIAL INTELLIGENCE",
    "0263": "BACHELOR OF TECHNOLOGY IN ARTIFICIAL INTELLIGENCE",
}

# How the parser recognises each column of the triplicate table. Matched
# against the <th> text with everything but letters removed.
_COLUMNS = {
    "symbol": {"entranceexamrollno", "examrollno", "rollno", "symbolno",
               "symbolnumber", "entranceexamroll"},
    "entrance_no": {"entranceno", "entrancenumber", "regno"},
    "name": {"nameofstudent", "studentname", "nameofcandidate", "name"},
    "college": {"nameofcollege", "collegename", "college"},
    "center": {"examcenter", "examcentre", "center", "centre"},
}

_TAG = re.compile(r"<[^>]*>")
_TR = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S | re.I)
_TD = re.compile(r"<td[^>]*>(.*?)</td>", re.S | re.I)
_TH = re.compile(r"<th[^>]*>(.*?)</th>", re.S | re.I)
_PROGRAM = re.compile(r"Program:\s*(.*?)</span>", re.S | re.I)
_COLLEGE = re.compile(r"TRIPLICATE OF\s*(.*?)</h4>", re.S | re.I)
_ENTRANCE_NO = re.compile(r"^[A-Z]{2,4}-\d{2}-\d+$", re.I)


def _text(fragment: str) -> str:
    """Plain text of an HTML fragment, with runs of whitespace collapsed."""
    return re.sub(r"\s+", " ", html.unescape(_TAG.sub("", fragment))).strip()


def _norm(header: object) -> str:
    return "".join(ch for ch in str(header or "").lower() if ch.isalnum())


@dataclass
class Candidate:
    symbol: str
    name: str
    program: str = ""
    college: str = ""
    center: str = ""
    entrance_no: str = ""
    source_file: str = ""
    # Where the program came from: the file's own heading, the symbol-number
    # block, a manual override, or nothing at all. Carried through to the
    # spreadsheet so an inferred program is never mistaken for a stated one.
    program_source: str = ""        # heading | block | override | ""


@dataclass
class CandidateBook:
    """Every candidate from a folder of triplicate lists, keyed by symbol."""

    by_symbol: dict[str, Candidate] = field(default_factory=dict)
    files_read: list[str] = field(default_factory=list)
    empty_files: list[str] = field(default_factory=list)
    duplicates: list[str] = field(default_factory=list)
    skipped: int = 0

    def __bool__(self) -> bool:
        return bool(self.by_symbol)

    def __len__(self) -> int:
        return len(self.candidates())

    def candidates(self) -> list["Candidate"]:
        """One entry per candidate, sorted by symbol number.

        ``by_symbol`` files each candidate under several spellings of their
        number, so iterating it counts some people twice.
        """
        seen: dict[int, Candidate] = {}
        for c in self.by_symbol.values():
            seen.setdefault(id(c), c)
        return sorted(seen.values(), key=lambda c: c.symbol)

    # ---- lookup ----------------------------------------------------------
    def lookup(self, symbol: object) -> Candidate | None:
        """The candidate for a symbol number, matched forgivingly.

        Excel eats leading zeros off a number-shaped column, so "01234567"
        comes back as 2630174. Every spelling is tried before giving up.
        """
        for key in _keys(symbol):
            hit = self.by_symbol.get(key)
            if hit:
                return hit
        return None

    def programs(self) -> dict[str, int]:
        """Program -> how many candidates sat it, blanks counted under ""."""
        out: dict[str, int] = {}
        for c in self.candidates():
            out[c.program] = out.get(c.program, 0) + 1
        return out

    def unnamed_programs(self) -> list[Candidate]:
        """Candidates whose program nothing in the data could establish."""
        return [c for c in self.candidates() if not c.program]

    # ---- output ----------------------------------------------------------
    HEADER = ["Symbol_Number", "Name", "Program", "College", "Exam_Center",
              "Entrance_No", "Program_Source", "Source_File"]

    def rows(self) -> list[list[str]]:
        """All candidates as spreadsheet rows, sorted by symbol number."""
        return [[c.symbol, c.name, c.program, c.college, c.center,
                 c.entrance_no, c.program_source, c.source_file]
                for c in self.candidates()]

    # ---- loading ---------------------------------------------------------
    @classmethod
    def load_dir(cls, folder: Path, recursive: bool = False) -> "CandidateBook":
        """Read every candidate list in ``folder``.

        ``recursive`` is off by default because these folders are routinely
        shipped containing a copy of themselves, and walking into it would
        double-count every candidate.
        """
        folder = Path(folder)
        if not folder.is_dir():
            raise ValueError(f"candidate-list folder not found: {folder}")
        pattern = "**/*.xls*" if recursive else "*.xls*"
        files = sorted(p for p in folder.glob(pattern)
                       if p.is_file() and not p.name.startswith("~$"))
        if not files:
            raise ValueError(f"no .xls/.xlsx candidate lists in {folder}")

        book = cls()
        parsed: list[Candidate] = []
        for path in files:
            found = _parse_file(path)
            if found:
                book.files_read.append(path.name)
                parsed.extend(found)
            else:
                book.empty_files.append(path.name)

        _fill_programs(parsed)

        for c in parsed:
            keys = _keys(c.symbol)
            if not keys or not c.name:
                book.skipped += 1
                continue
            primary = keys[0]
            seen = book.by_symbol.get(primary)
            if seen is not None:
                # The same person listed twice is harmless; two different
                # people on one number is a data fault worth surfacing.
                if seen.name != c.name:
                    book.duplicates.append(primary)
                continue
            for k in keys:
                book.by_symbol.setdefault(k, c)
        if not book.by_symbol:
            raise ValueError(f"no candidate rows found in {folder}")
        return book


def _keys(symbol: object, digits: int = 8) -> list[str]:
    """Every spelling of a symbol number worth matching on.

    Kept deliberately in step with ``roster._keys`` so a number that matches
    here matches there too.
    """
    s = str(symbol or "").strip()
    if s.endswith(".0") and s[:-2].isdigit():
        s = s[:-2]
    s = s.replace(" ", "")
    if not s:
        return []
    out = [s]
    if s.isdigit():
        stripped = s.lstrip("0") or "0"
        out.append(stripped)
        if len(stripped) <= digits:
            out.append(stripped.zfill(digits))
    seen: set[str] = set()
    return [k for k in out if not (k in seen or seen.add(k))]


def _parse_file(path: Path) -> list[Candidate]:
    """Pull the candidates out of one triplicate list.

    Returns an empty list for a file that holds no candidate rows - including
    the Excel "workbook frameset" stubs, whose real data lives in a sibling
    ``*_files/`` folder that is usually not shipped with them. Those are
    reported to the operator rather than raising, because one unreadable file
    should not stop the other thirty being read.

    The format is decided by what is in the file, not by its extension: the
    lists arrive named .xls whether they hold HTML or not, and a real workbook
    read as text is just noise.
    """
    if _is_zip(path):
        return _parse_xlsx(path)
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    m = _PROGRAM.search(raw)
    program = _text(m.group(1)) if m else ""
    m = _COLLEGE.search(raw)
    college = _text(m.group(1)) if m else ""

    idx = _column_index(raw)
    out: list[Candidate] = []
    for tr in _TR.findall(raw):
        cells = [_text(td) for td in _TD.findall(tr)]
        if not cells:
            continue

        def cell(key: str, default: int) -> str:
            i = idx.get(key, default)
            return cells[i] if 0 <= i < len(cells) else ""

        symbol = cell("symbol", 1)
        entrance_no = cell("entrance_no", 2)
        # The gate that separates real rows from the tab-strip JavaScript that
        # Excel's frameset stubs are full of: a run of digits the right length
        # for a symbol number, alongside a properly formed entrance number.
        if not re.fullmatch(r"\d{6,10}", symbol):
            continue
        if entrance_no and not _ENTRANCE_NO.match(entrance_no):
            continue
        name = cell("name", 3)
        if not name:
            continue
        out.append(Candidate(
            symbol=symbol,
            name=name,
            program=program,
            college=cell("college", 4) or college,
            center=cell("center", 5),
            entrance_no=entrance_no,
            source_file=path.name,
            program_source="heading" if program else "",
        ))
    return out


def _is_zip(path: Path) -> bool:
    """True for a real Office file - .xlsx is a zip, the HTML lists are not."""
    try:
        with path.open("rb") as f:
            return f.read(2) == b"PK"
    except OSError:
        return False


def _cell(value: object) -> str:
    """Plain text of one spreadsheet cell, with whitespace collapsed.

    Excel hands a number-shaped column back as a float, so 12345678 arrives as
    12345678.0 and would never match the symbol-number gate.
    """
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return re.sub(r"\s+", " ", str(value)).strip()


def _parse_xlsx(path: Path) -> list[Candidate]:
    """Pull the candidates out of a triplicate list saved as a real workbook.

    Same list, same columns, same headings as the HTML form - they are simply
    cells here rather than markup, so the headings are read off the rows above
    the table instead of out of <span> and <h4> tags.
    """
    try:
        from openpyxl import load_workbook
    except ImportError:
        return []
    try:
        wb = load_workbook(path, data_only=True, read_only=True)
    except Exception:
        # A corrupt or password-locked workbook is reported as "no rows found"
        # like any other unreadable list, rather than stopping the batch.
        return []
    try:
        out: list[Candidate] = []
        for ws in wb.worksheets:
            out.extend(_parse_sheet(ws, path.name))
        return out
    finally:
        wb.close()


def _parse_sheet(ws, source_file: str) -> list[Candidate]:
    """One worksheet's candidates.

    A sheet can carry several blocks - a heading, its table, then the next
    college or program - so the headings are tracked as the rows go by and
    each row is filed under whichever block it falls in.
    """
    program, college = "", ""
    idx: dict[str, int] = {}
    out: list[Candidate] = []

    for row in ws.iter_rows(values_only=True):
        cells = [_cell(v) for v in row]
        if not any(cells):
            continue

        joined = " ".join(c for c in cells if c)
        m = re.search(r"Program:\s*(.+)", joined, re.I)
        if m:
            program = m.group(1).strip()
            continue
        m = re.search(r"TRIPLICATE OF\s+(.+)", joined, re.I)
        if m:
            college = m.group(1).strip()
            continue

        header = _header_index(cells)
        if header:
            idx = header
            continue

        def cell(key: str, default: int) -> str:
            i = idx.get(key, default)
            return cells[i] if 0 <= i < len(cells) else ""

        symbol = cell("symbol", 1)
        entrance_no = cell("entrance_no", 2)
        # The same gate as the HTML reader: a run of digits the right length
        # for a symbol number, next to a properly formed entrance number.
        if not re.fullmatch(r"\d{6,10}", symbol):
            continue
        if entrance_no and not _ENTRANCE_NO.match(entrance_no):
            continue
        name = cell("name", 3)
        if not name:
            continue
        out.append(Candidate(
            symbol=symbol,
            name=name,
            program=program,
            college=cell("college", 4) or college,
            center=cell("center", 5),
            entrance_no=entrance_no,
            source_file=source_file,
            program_source="heading" if program else "",
        ))
    return out


def _header_index(cells: list[str]) -> dict[str, int]:
    """Column positions if this row is the table header, else {}.

    Two recognised titles are required: a lone "Name" somewhere in the
    preamble is not a header row, and mistaking one for a header would throw
    every column off.
    """
    idx: dict[str, int] = {}
    norm = [_norm(c) for c in cells]
    for key, aliases in _COLUMNS.items():
        for i, h in enumerate(norm):
            if h in aliases:
                idx[key] = i
                break
    return idx if len(idx) >= 2 else {}


def _column_index(raw: str) -> dict[str, int]:
    """Map each wanted column to its position, read from the table header.

    The lists are generated by one system and so far always carry the same six
    columns in the same order, but reading the header rather than trusting the
    order costs nothing and survives the day a column is inserted.
    """
    heads = [_norm(h) for h in (_text(x) for x in _TH.findall(raw))]
    idx: dict[str, int] = {}
    for key, aliases in _COLUMNS.items():
        for i, h in enumerate(heads):
            if h in aliases:
                idx[key] = i
                break
    return idx


def _fill_programs(candidates: list[Candidate]) -> None:
    """Give a program to rows whose file did not state one.

    Each program is allocated a contiguous block of symbol numbers, so the
    blocks are measured from the rows that *do* carry a program and then
    applied to the rows that do not. A number falling in no measured block is
    left blank - see the module docstring.
    """
    blocks: dict[str, tuple[int, int]] = {}
    for c in candidates:
        if not c.program or not c.symbol.isdigit():
            continue
        n = int(c.symbol)
        lo, hi = blocks.get(c.program, (n, n))
        blocks[c.program] = (min(lo, n), max(hi, n))

    for c in candidates:
        if c.program or not c.symbol.isdigit():
            continue
        override = PROGRAM_OVERRIDES.get(c.symbol[:4])
        if override:
            c.program, c.program_source = override, "override"
            continue
        n = int(c.symbol)
        hits = [p for p, (lo, hi) in blocks.items() if lo <= n <= hi]
        # Only an unambiguous block is trusted. Overlapping blocks would mean
        # the contiguous-allocation assumption is wrong, and then the honest
        # answer is to say nothing.
        if len(hits) == 1:
            c.program, c.program_source = hits[0], "block"
