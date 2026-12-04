"""Answer-key creation, validation and persistence.

Mode A - derive the key by reading a master sheet the examiner has filled.
Mode B - load a previously saved ``answer_key.json``.

The key is the single most dangerous artefact in the whole system: one wrong
entry silently mis-scores all 850 candidates. So key extraction is held to a
*stricter* standard than candidate scoring - any question that is not read
cleanly is surfaced loudly and must be resolved before a batch may run.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .config import Config
from .score import SheetReading, OK


@dataclass
class AnswerKey:
    answers: list[int | None]                 # 0..3 per question, None = unset
    source: str = ""
    created: str = ""
    labels: list[str] = field(default_factory=lambda: ["A", "B", "C", "D"])
    # One key per question set ("A".."D") when the sets carry different
    # answers. Empty means one key for every set. When filled, ``answers`` is
    # the first set's key and is kept only for length checks and display.
    sets: dict[str, list[int | None]] = field(default_factory=dict)
    # 1-based questions deliberately left out of the exam (blank on the
    # master sheet, confirmed by the operator). Nobody scores on them, nobody
    # loses on them, and they are not "missing".
    dropped: list[int] = field(default_factory=list)

    def for_set(self, letter: str | None) -> list[int | None] | None:
        """The answers a sheet of question set ``letter`` is marked against.

        None when the key is per-set and the set is unknown or has no key -
        the caller must not guess which paper the candidate sat.
        """
        if not self.sets:
            return self.answers
        if letter is None:
            return None
        return self.sets.get(letter)

    # ---- validity -------------------------------------------------------
    @property
    def missing(self) -> list[int]:
        """1-based question numbers with no answer set."""
        keys = self.sets.values() if self.sets else [self.answers]
        gone = set(self.dropped)
        return sorted({i + 1 for k in keys for i, a in enumerate(k)
                       if a is None and i + 1 not in gone})

    @property
    def complete(self) -> bool:
        return not self.missing

    def as_letters(self) -> list[str]:
        return [self.labels[a] if a is not None else "-" for a in self.answers]

    # ---- persistence ----------------------------------------------------
    def to_dict(self) -> dict:
        return {
            "created": self.created or datetime.now().isoformat(timespec="seconds"),
            "source": self.source,
            "labels": self.labels,
            "n_questions": len(self.answers),
            "answers": self.answers,
            "answers_readable": {
                str(i + 1): (self.labels[a] if a is not None else None)
                for i, a in enumerate(self.answers)
            },
            "sets": self.sets,
            "dropped": self.dropped,
        }

    def save(self, path: Path) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> "AnswerKey":
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        raw = d["answers"]
        answers: list[int | None] = []
        labels = d.get("labels", ["A", "B", "C", "D"])
        for a in raw:
            if a is None or a == "":
                answers.append(None)
            elif isinstance(a, int):
                answers.append(a)
            else:                                   # tolerate "A"/"a" form
                s = str(a).strip().upper()
                answers.append(labels.index(s) if s in labels else None)
        sets = {}
        for k, v in (d.get("sets") or {}).items():
            sets[k] = [None if a is None else
                       (a if isinstance(a, int) else labels.index(str(a).upper()))
                       for a in v]
        return cls(answers, d.get("source", ""), d.get("created", ""), labels, sets,
                   [int(q) for q in d.get("dropped") or []])

    # ---- construction ---------------------------------------------------
    @classmethod
    def from_reading(cls, reading: SheetReading, cfg: Config, source: str = "") -> "AnswerKey":
        """Build a key from a master sheet. Only cleanly-read bubbles count."""
        answers = [q.choice if q.status == OK
                   else (q.best_guess if getattr(cfg, "guess_unclear", False) else None)
                   for q in reading.questions]
        return cls(
            answers,
            source=source,
            created=datetime.now().isoformat(timespec="seconds"),
            labels=list(cfg.option_labels),
        )

    @classmethod
    def from_letters(cls, letters: str, cfg: Config, source: str = "manual") -> "AnswerKey":
        """Build a key from a string like 'ABCDA...' or 'A,B,C,D,...'."""
        toks = [t for t in letters.replace(",", " ").replace("\n", " ").split() if t]
        if len(toks) == 1 and len(toks[0]) > 1:
            toks = list(toks[0])
        labels = list(cfg.option_labels)
        answers: list[int | None] = []
        for t in toks:
            s = t.strip().upper()
            answers.append(labels.index(s) if s in labels else None)
        return cls(answers, source=source,
                   created=datetime.now().isoformat(timespec="seconds"), labels=labels)


def describe_key_problems(key: AnswerKey, expected_q: int) -> list[str]:
    """Human-readable blocking problems with a key."""
    problems: list[str] = []
    # Fewer answers than the sheet has questions is allowed - the exam uses
    # the first N - and the interface asks the operator to confirm it. More
    # answers than questions can only be a wrong key.
    if key.sets and len({len(v) for v in key.sets.values()}) > 1:
        problems.append("The question sets have keys of different lengths: "
                        + ", ".join(f"set {k}: {len(v)}" for k, v in key.sets.items()))
    if len(key.answers) > expected_q or not key.answers:
        problems.append(
            f"Key has {len(key.answers)} answers but the sheet has {expected_q} questions."
        )
    if key.missing:
        miss = key.missing
        shown = ", ".join(str(m) for m in miss[:20])
        more = f" (+{len(miss) - 20} more)" if len(miss) > 20 else ""
        problems.append(
            f"{len(miss)} question(s) could not be read from the master sheet: {shown}{more}"
        )
    return problems


# ---- answer key typed into a spreadsheet ---------------------------------
import re as _re

# "1. A", "1.A", "1) a", "Q1 - B", "12: D" ... one question and its answer in
# a single cell, the way an answer key is usually written out by hand.
_PAIR_CELL = _re.compile(r"^\s*q?\s*(\d{1,3})\s*[.):\-=]?\s*\(?([a-z])\)?\s*$", _re.I)


def _key_header_kind(h: object) -> str | None:
    j = "".join(_re.findall(r"[a-z]+", str(h or "").lower()))
    if j in {"q", "qn", "qno", "qnum", "question", "questionno", "questionnumber",
             "questionnum", "sn", "sno", "no", "number", "s", "item", "itemno"}:
        return "q"
    if j in {"answer", "answers", "ans", "key", "answerkey", "correct",
             "correctanswer", "correctoption", "option", "rightanswer", "correctans"}:
        return "a"
    return None


def set_name(text: object, labels: list[str]) -> str | None:
    """'Set A', 'SET-B', 'Answer (Set C)', 'set d key' -> the set letter."""
    t = str(text or "").strip().lower()
    m = _re.search(r"\bset\s*[-_:#]?\s*([a-z])\b", t) or \
        _re.fullmatch(r"set([a-z])", t.replace(" ", ""))
    if m and m.group(1).upper() in labels:
        return m.group(1).upper()
    return None


def _letter(v: object, labels: list[str]) -> str | None:
    s = str(v or "").strip().upper().strip("().:- ")
    return s if s in labels else None


def _qnum(v: object) -> int | None:
    s = str(v or "").strip().rstrip(".")
    if s.endswith(".0"):
        s = s[:-2]
    s = s.upper().lstrip("Q").strip().rstrip(".)")
    return int(s) if s.isdigit() else None


def _pairs_from_rows(rows: list[list[str]], labels: list[str], where: str
                     ) -> tuple[dict[str, list[tuple[int, str, str]]], list[str]]:
    """Find (question, answer, cell) triples in one sheet of a key.

    Returns ``({set: pairs}, problems)``; the set is "" for a single key.
    """
    problems: list[str] = []

    # 1. A heading row: a question column plus one answer column, or one
    #    column per question set ("Set A", "Set B", ...).
    for i, r in enumerate(rows[:10]):
        kinds = [_key_header_kind(c) for c in r]
        if "q" not in kinds:
            continue
        qi = kinds.index("q")
        set_cols = {j: set_name(c, labels) for j, c in enumerate(r)
                    if j != qi and set_name(c, labels)}
        if len(set_cols) >= 2:
            cols = {j: sl for j, sl in set_cols.items()}
        elif "a" in kinds:
            cols = {kinds.index("a"): ""}
        else:
            continue
        out: dict[str, list] = {sl: [] for sl in cols.values()}
        for rno, row in enumerate(rows[i + 1:], start=i + 2):
            qv = row[qi] if qi < len(row) else ""
            vals = {j: (row[j] if j < len(row) else "") for j in cols}
            if not str(qv).strip() and not any(str(v).strip() for v in vals.values()):
                continue
            q = _qnum(qv)
            if q is None:
                problems.append(f"{where} row {rno}: '{qv}' is not a question number")
                continue
            for j, sl in cols.items():
                out[sl].append((q, str(vals[j]).strip(), f"{where} row {rno}"))
        return out, problems

    cells = [(rno, c) for rno, r in enumerate(rows, start=1) for c in r
             if str(c).strip()]
    if not cells:
        return {}, [f"{where} is empty"]

    # 2. "1. A" written into single cells, in any arrangement (one column,
    #    several columns side by side like the printed sheet, ...).
    paired = [(rno, _PAIR_CELL.match(str(c))) for rno, c in cells]
    n_pair = sum(1 for _, m in paired if m)
    if n_pair and n_pair >= 0.6 * len(cells):
        out = []
        for (rno, c), (_, m) in zip(cells, paired):
            if m:
                out.append((int(m.group(1)), m.group(2), f"{where} row {rno}"))
            elif not (_key_header_kind(c) or set_name(c, labels)
                      or "answer" in str(c).lower() or "key" in str(c).lower()):
                problems.append(f"{where} row {rno}: could not read '{c}' "
                                f"(write it like '1. A')")
        return {"": out}, problems

    # 3. Two unlabelled columns (number, letter), or one column / one row of
    #    letters with question 1 first.
    width = max(len([c for c in r if str(c).strip()]) for r in rows)
    if width > 2 and len(rows) > 2:
        raise ValueError(
            f"could not understand the layout of {where}. Write it as "
            f"'1. A', '2. B' ... down one column, or use two columns headed "
            f"'Q No.' and 'Answer'.")
    if width == 2:
        out = []
        for rno, r in enumerate(rows, start=1):
            vals = [c for c in r if str(c).strip()]
            if len(vals) == 2 and _qnum(vals[0]) is not None:
                out.append((_qnum(vals[0]), str(vals[1]).strip(), f"{where} row {rno}"))
            elif rno > 1 or _letter(vals[-1], labels) is not None:
                problems.append(f"{where} row {rno}: could not read {vals}")
        return {"": out}, problems
    flat = [c for _, c in cells]
    if flat and _key_header_kind(flat[0]) and _letter(flat[0], labels) is None:
        flat = flat[1:]
    return {"": [(i + 1, str(c).strip(), f"{where} item {i + 1}")
                 for i, c in enumerate(flat)]}, problems


def _assemble(pairs, labels: list[str], n_questions: int, tag: str,
              problems: list[str]) -> list[int | None]:
    """Turn (question, answer) pairs into a key, recording every problem."""
    pre = f"set {tag}: " if tag else ""
    answers: list[int | None] = [None] * n_questions
    seen: dict[int, str] = {}
    # The exam may use fewer questions than the sheet prints: the key then
    # covers 1..N, where N is the highest question given an answer. Empty
    # rows after N (a template filled only part-way) are not part of it; an
    # empty row inside 1..N is still refused.
    last = max((q for q, raw, _ in pairs if 1 <= q <= n_questions and str(raw).strip()),
               default=0)
    pairs = [(q, raw, at) for q, raw, at in pairs if str(raw).strip() or q <= last]
    for q, raw, at in pairs:
        if not 1 <= q <= n_questions:
            problems.append(f"{pre}{at}: question {q} is outside 1-{n_questions}")
            continue
        if q in seen:
            problems.append(f"{pre}question {q} is given twice ({seen[q]} and {at})")
            continue
        seen[q] = at
        a = _letter(raw, labels)
        if a is None:
            problems.append(f"{pre}question {q}: '{raw}' is not one of "
                            f"{', '.join(labels)}" if raw else
                            f"{pre}question {q} has no answer")
            continue
        answers[q - 1] = labels.index(a)
    answers = answers[:last]
    missing = [i + 1 for i, a in enumerate(answers) if a is None and i + 1 not in seen]
    if missing:
        shown = ", ".join(map(str, missing[:15])) + (" ..." if len(missing) > 15 else "")
        problems.append(f"{pre}{len(missing)} question(s) have no answer: {shown}")
    return answers


def key_from_table(path: Path, cfg: Config, n_questions: int) -> AnswerKey:
    """Read an answer key typed into Excel or CSV.

    Accepted shapes, with or without a heading row:

      * "1. A", "2. B", ... one question per cell, down a column or in
        several columns side by side;
      * two columns - question number and answer letter (any order of rows);
      * one column of letters, question 1 at the top;
      * a question column plus one answer column per question set, headed
        "Set A", "Set B", ...; or one worksheet per set, named "Set A" ...

    Held to the same standard as a master sheet (rule R12): every question
    from 1 to N must appear exactly once with a valid option letter, or the
    whole key is refused with the problem rows named. Nothing is filled in or
    assumed. With several sets, every set must cover the same questions.
    """
    from .roster import _read_csv, _read_workbook

    p = Path(path)
    labels = [l.upper() for l in cfg.option_labels]
    if p.suffix.lower() in (".xlsx", ".xlsm", ".xls"):
        sheets = [(name, rows) for name, rows in _read_workbook(p) if rows]
    else:
        sheets = [(p.name, _read_csv(p))]
    if not sheets:
        raise ValueError(f"{p.name} is empty")

    problems: list[str] = []
    found: dict[str, list] = {}
    # One worksheet per set, when the tabs are named that way.
    per_tab = {set_name(name, labels): rows for name, rows in sheets
               if set_name(name, labels)}
    if len(per_tab) >= 2:
        for sl, rows in sorted(per_tab.items()):
            got, probs = _pairs_from_rows(rows, labels, f"sheet 'Set {sl}'")
            problems += probs
            if set(got) - {""}:
                problems.append(f"sheet 'Set {sl}' has set columns of its own")
            found[sl] = got.get("", [])
    else:
        name, rows = sheets[0]
        got, probs = _pairs_from_rows(rows, labels,
                                      "the sheet" if len(sheets) == 1 else f"sheet '{name}'")
        problems += probs
        found = got

    # A set column or tab left completely empty is a set this exam does not
    # use; sheets marked with it go to review rather than borrow another key.
    if len(found) > 1:
        found = {t: ps for t, ps in found.items() if any(str(r).strip() for _, r, _ in ps)}
    keys = {tag: _assemble(pairs, labels, n_questions, tag, problems)
            for tag, pairs in found.items()}
    if not keys or not any(keys.values()):
        problems.append("no answers were found")
    lengths = {tag: len(v) for tag, v in keys.items()}
    if len(set(lengths.values())) > 1:
        problems.append("the sets do not cover the same questions: "
                        + ", ".join(f"set {t} has 1-{n}" for t, n in lengths.items()))
    if problems:
        raise ValueError("The answer key was refused:\n  - "
                         + "\n  - ".join(problems[:20])
                         + (f"\n  ... and {len(problems) - 20} more" if len(problems) > 20 else ""))
    created = datetime.now().isoformat(timespec="seconds")
    if set(keys) == {""}:
        return AnswerKey(keys[""], source=p.name, created=created, labels=labels)
    first = sorted(keys)[0]
    return AnswerKey(keys[first], source=p.name, created=created, labels=labels,
                     sets=dict(sorted(keys.items())))


def write_key_template(path: Path, n_questions: int, labels: list[str],
                       sets: list[str] | None = None,
                       examples: bool = False) -> Path:
    """Write a blank answer key for the examiner to fill in.

    One row per question: "Q No." holds "1.", "2.", ... and the answer goes
    next to it - one "Answer" column, or one column per question set. Each
    answer cell only accepts the option letters, so a typo is stopped at
    entry rather than refused at load time.
    """
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill, Border, Side
    from openpyxl.worksheet.datavalidation import DataValidation

    wb = Workbook()
    ws = wb.active
    ws.title = "Answer Key"
    heads = ["Q No."] + ([f"Set {s}" for s in sets] if sets else ["Answer"])
    ws.append(heads)
    green = PatternFill("solid", fgColor="1E7B4A")
    thin = Side(style="thin", color="B7C9BE")
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = green
        c.alignment = Alignment(horizontal="center")
    # With ``examples`` the first three answers are filled in to show the
    # shape. Left in by mistake they are caught at load time: a key of only
    # three answers is a "3-question exam" the operator has to confirm.
    sample = ["A", "C", "B"] if examples else []
    for q in range(1, n_questions + 1):
        ans = sample[q - 1] if q <= len(sample) else ""
        ws.append([f"{q}."] + [ans] * (len(heads) - 1))
    dv = DataValidation(type="list", formula1='"' + ",".join(labels) + '"',
                        allow_blank=True, showErrorMessage=True,
                        errorTitle="Not an option",
                        error=f"Type one of {', '.join(labels)}.")
    ws.add_data_validation(dv)
    last_col = chr(ord("A") + len(heads) - 1)
    dv.add(f"B2:{last_col}{n_questions + 1}")
    for row in ws.iter_rows(min_row=2, max_row=n_questions + 1, max_col=len(heads)):
        for c in row:
            c.alignment = Alignment(horizontal="center")
            c.border = Border(top=thin, bottom=thin, left=thin, right=thin)
    ws.column_dimensions["A"].width = 9
    for i in range(1, len(heads)):
        ws.column_dimensions[chr(ord("A") + i)].width = 11
    ws.freeze_panes = "A2"
    note = ws.cell(row=1, column=len(heads) + 2,
                   value=("Type the correct option (" + "/".join(labels) + ") next to "
                          "each question. For a shorter exam, fill 1 to N and leave "
                          "the rest empty."))
    note.font = Font(italic=True, color="555555")
    p = Path(path)
    wb.save(p)
    return p
