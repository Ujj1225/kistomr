"""Command-line interface.

    # 1. read the examiner's filled sheet -> answer_key.json
    python cli.py key MASTER.jpg -o results

    # 2. score the whole batch against it
    python cli.py run scans/ -k results/answer_key.json -o results

    # with names from the student list (any Excel sheet with a roll/symbol
    # number column), and an answer key typed into Excel
    python cli.py run scans/ -k key.xlsx -o results --roster students.xlsx
    python cli.py run scans/ -k key.xlsx -o results --roster students.xlsx \
        --report name                  (full | name | id)

    # other
    python cli.py validate scans/ ground_truth.json
    python cli.py check scans/            # dry-run: alignment only, no scoring
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from omr.config import Config
from omr.keys import (AnswerKey, describe_key_problems, key_from_table,
                      write_key_template)
from omr.sheets import DEFAULT as DEFAULT_SHEET, PROFILES, load_profile
from omr.loader import iter_pages, probe_source
from omr.pipeline import calibrate_reference, process_batch, read_master_key
from omr.register import register_sheet
from omr.roster import Roster
from omr.rules import rule_summary
from omr.template import Template, default_template


def _load(args) -> tuple[Config, Template]:
    base_cfg, base_tpl = load_profile(getattr(args, "sheet", None) or DEFAULT_SHEET)
    cfg = Config.load(Path(args.config)) if getattr(args, "config", None) else base_cfg
    tpl = Template.load(Path(args.template)) if getattr(args, "template", None) \
        else base_tpl
    if getattr(args, "poppler", None):
        cfg.poppler_path = args.poppler
    if getattr(args, "no_annotate", False):
        cfg.save_annotated = False
    return cfg, tpl


def cmd_key(args) -> int:
    cfg, tpl = _load(args)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    key, info = read_master_key(Path(args.master), tpl, cfg, out)
    for w in info.get("warnings", []):
        print(f"  warning: {w}")
    if key is None:
        print("FAILED: the master sheet could not be aligned.")
        return 2
    problems = describe_key_problems(key, tpl.n_questions)
    if problems:
        print("FAILED: the master sheet did not read cleanly (rule R12):")
        for p in problems:
            print(f"  - {p}")
        return 3
    path = out / "answer_key.json"
    key.save(path)
    print(f"alignment confidence : {info.get('confidence', 0):.2%}")
    print(f"answers read         : {len(key.answers)}")
    print(f"written              : {path}")
    print("key: " + "".join(key.as_letters()))
    return 0


def cmd_key_template(args) -> int:
    cfg, tpl = _load(args)
    path = write_key_template(Path(args.out), tpl.n_questions,
                              list(cfg.option_labels))
    print(f"written: {path}  ({tpl.n_questions} questions)")
    return 0


def cmd_run(args) -> int:
    cfg, tpl = _load(args)
    kpath = Path(args.key)
    try:
        if kpath.suffix.lower() in (".xlsx", ".xlsm", ".xls", ".csv"):
            key = key_from_table(kpath, cfg, tpl.n_questions)
        else:
            key = AnswerKey.load(kpath)
    except ValueError as e:
        print(f"Refusing to run - {e}")
        return 3
    if key.missing and not args.force:
        print(f"Refusing to run - the key has no answer for question(s) "
              f"{', '.join(map(str, key.missing[:20]))}")
        return 3
    if len(key.answers) < tpl.n_questions:
        if not args.questions or args.questions != len(key.answers):
            print(f"Refusing to run - the key covers questions 1-{len(key.answers)} "
                  f"but the sheet has {tpl.n_questions}. If the exam really is "
                  f"{len(key.answers)} questions, confirm with "
                  f"--questions {len(key.answers)}")
            return 3
    problems = describe_key_problems(key, tpl.n_questions)
    if key.sets and tpl.set_grid is None:
        print("Refusing to run - the key has a column per question set, but "
              "every sheet is marked against one key. Keep a single 'Answer' column.")
        return 3
    if problems and not args.force:
        print("Refusing to run - the answer key has problems (use --force to override):")
        for p in problems:
            print(f"  - {p}")
        return 3

    roster = None
    if args.roster:
        try:
            roster = Roster.load(Path(args.roster), cfg.roll_digits,
                                 id_col=args.id_col,
                                 name_col="" if args.name_col == "-" else args.name_col)
        except ValueError as e:
            print(f"Refusing to run - the student list could not be read:\n  {e}")
            return 4
    # No list is built in any more: the program is general, and a built-in
    # list from one exam would put that exam's names on another's numbers.

    cols = {"full": ("id", "name", "marks"), "name": ("name", "marks"),
            "id": ("id", "marks")}[args.report]
    if "name" in cols and not (roster and roster.has_names):
        # Names come only from a student list; without one the report is
        # simply roll number and marks.
        cols = ("id", "marks")
        print("report : Roll No. + Marks (no student list with names)")

    if roster:
        # Which list is in use is always printed: a name and a program on a
        # published result should never come from a source the operator did
        # not see named.
        print(f"list   : {roster.entries} students from {roster.source} - "
              f"number column '{roster.id_label}', name column "
              f"'{roster.name_label or 'none'}'")
        for w in roster.warnings:
            print(f"  warning: {w}")
        if roster.has_programs():
            missing = roster.entries - len({roster.primary_of[k]
                                            for k in roster.programs})
            print(f"         {len(set(roster.programs.values()))} programs; "
                  f"{missing} candidate(s) with no program stated")
        if roster.has_colleges():
            print(f"         {len(set(roster.colleges.values()))} colleges")
        if roster.duplicates:
            print(f"  warning: {len(roster.duplicates)} symbol number(s) listed "
                  f"twice with different names; the first was kept")
        if roster.skipped:
            print(f"  warning: {roster.skipped} roster row(s) skipped "
                  f"(missing symbol number or name)")
    else:
        print("list   : none - mis-read roll numbers cannot be caught without "
              "a student list (--roster)")

    src = Path(args.source)
    out = Path(args.out)
    kind, total, desc = probe_source(src, cfg)
    print(f"source : {desc}")
    print(f"output : {out}")

    def on_progress(p):
        pct = 100.0 * p.index / p.total if p.total else 0
        eta = f"{int(p.eta // 60)}m{int(p.eta % 60):02d}s" if p.eta > 0 else "--"
        sys.stdout.write(
            f"\r  [{pct:5.1f}%] {p.index}/{p.total or '?'}  "
            f"{p.symbol or '--------':>8}  {p.marks:>5g}  {p.status:<20} ETA {eta}   ")
        sys.stdout.flush()

    outcome = process_batch(src, key, tpl, cfg, out, progress_cb=on_progress,
                            resume=args.resume, roster=roster,
                            report_columns=cols)
    print()
    print("-" * 58)
    print(f"scored cleanly      : {outcome.ok}")
    print(f"needs manual review : {outcome.review}")
    print(f"could not be read   : {outcome.failed}")
    print(f"blank pages skipped : {outcome.skipped}")
    if outcome.resumed:
        print(f"already scored      : {outcome.resumed} (skipped by --resume)")
    if roster:
        print(f"on the student list : {outcome.named}")
        if outcome.unnamed:
            print(f"NOT on the list     : {outcome.unnamed} "
                  f"(blank in the Name column)")
        if outcome.absent:
            print(f"no sheet scanned    : {outcome.absent} candidate(s) on the "
                  f"roster (absentees, or missing scans)")
    if outcome.copies:
        print(f"identical files     : {len(outcome.copies)} skipped "
              f"(same scan handed in twice - scored once)")
    if outcome.duplicates:
        print(f"duplicate symbols   : {len(outcome.duplicates)} number(s) on "
              f"more than one sheet, {outcome.duplicate_sheets} extra sheet(s)")
    for w in outcome.warnings:
        print(f"WARNING             : {w}")
    print(f"time                : {outcome.seconds / 60:.1f} min "
          f"({outcome.seconds / max(outcome.processed, 1):.2f} s/sheet)")
    print(f"excel               : {outcome.excel_path}")
    if outcome.name_read:
        print(f"names read off sheet: {outcome.name_read}"
              + (f", {outcome.name_confirmed} confirmed by the list"
                 if roster else ""))
        if outcome.name_mismatch:
            print(f"NAME MISMATCHES     : {outcome.name_mismatch} sheet(s) where "
                  f"the handwritten name does not match the candidate list for "
                  f"the symbol number read - check these first, they are the "
                  f"ones that put a score on the wrong person")
    if roster is None:
        if outcome.name_read:
            print("\nNo roster given, so the Name column holds the machine's own "
                  "reading of the handwriting, with unsure characters in "
                  "[brackets]. Check it against the 'Name Verification' tab "
                  "before publishing - it is a transcription, not a record.")
        else:
            print("\nNo roster given, so the Name column is blank: the name row on "
                  "the sheet is handwriting and was not transcribed. The workbook's "
                  "'Name Verification' tab shows each candidate's handwritten name "
                  "so you can read or type them in.")
    if outcome.review or outcome.failed or outcome.duplicates:
        print("\nReview needs_manual_review.csv and the annotated images "
              "before publishing results.")
    return 0


def cmd_check(args) -> int:
    """Dry run: how well does every sheet align? No scoring, no output files."""
    cfg, tpl = _load(args)
    n = ok = 0
    worst = []
    for page in iter_pages(Path(args.source), cfg):
        reg = register_sheet(page.image, tpl, cfg)
        n += 1
        ok += 1 if reg.ok else 0
        worst.append((reg.score, page.name, reg.method))
        sys.stdout.write(f"\r  checked {n} ...")
        sys.stdout.flush()
    print()
    worst.sort()
    print(f"aligned: {ok}/{n}")
    print("lowest confidence sheets:")
    for s, name, meth in worst[:10]:
        print(f"  {s:6.3f}  {meth:<22} {name}")
    return 0 if ok == n else 1


def cmd_validate(args) -> int:
    from omr.validate import validate
    cfg, tpl = _load(args)
    ref = calibrate_reference(Path(args.source), tpl, cfg)
    rep = validate(Path(args.source), Path(args.truth), tpl, cfg, ref)
    print(rep.render())
    return 0


def cmd_rules(args) -> int:
    print("OMR marking rules\n" + "=" * 58)
    for rid, desc in rule_summary():
        print(f"{rid:>4}  {desc}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(prog="kistomr", description="KISTOMR - OMR answer-sheet checker")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("-c", "--config", help="config JSON")
        p.add_argument("-t", "--template", help="template JSON")
        p.add_argument("--poppler", help="poppler bin folder (Windows PDF input)")
        p.add_argument("--no-annotate", action="store_true",
                       help="skip annotated images (faster)")
        p.add_argument("--sheet", choices=sorted(PROFILES), default=DEFAULT_SHEET,
                       help=argparse.SUPPRESS)   # internal: regression tests only

    p = sub.add_parser("key", help="read the master sheet into answer_key.json")
    p.add_argument("master")
    p.add_argument("-o", "--out", default="output")
    common(p)
    p.set_defaults(func=cmd_key)

    p = sub.add_parser("run", help="score a batch")
    p.add_argument("source", help="folder of scans, or a multi-page PDF")
    p.add_argument("-k", "--key", required=True,
                   help="answer key: answer_key.json, or Excel/CSV with "
                        "'Question' and 'Answer' columns")
    p.add_argument("--questions", type=int, metavar="N",
                   help="confirm the exam uses only questions 1..N of the sheet")
    p.add_argument("--report", choices=("full", "name", "id"), default="full",
                   help="Results sheet columns: full = number+name+marks, "
                        "name = name+marks, id = number+marks")
    p.add_argument("--id-col", metavar="HEADING",
                   help="force the student list's number column, by its heading")
    p.add_argument("--name-col", metavar="HEADING",
                   help="force the name column by its heading ('-' = no names)")
    p.add_argument("-o", "--out", default="output")
    p.add_argument("--resume", action="store_true",
                   help="skip files already present in final_results.csv")
    p.add_argument("--force", action="store_true",
                   help="run even if the answer key is incomplete")
    p.add_argument("--roster", metavar="FILE",
                   help="student list (Excel/CSV/PDF/JSON) with a roll/symbol "
                        "number column and optionally a name column")
    p.add_argument("--no-roster", action="store_true",
                   help=argparse.SUPPRESS)        # kept so old scripts still run
    common(p)
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("check", help="alignment dry-run, no scoring")
    p.add_argument("source")
    common(p)
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("validate", help="measure accuracy against ground truth")
    p.add_argument("source")
    p.add_argument("truth")
    common(p)
    p.set_defaults(func=cmd_validate)

    p = sub.add_parser("key-template",
                       help="write a blank answer-key Excel file to fill in")
    p.add_argument("out", nargs="?", default="answer_key.xlsx")
    common(p)
    p.set_defaults(func=cmd_key_template)

    p = sub.add_parser("rules", help="print the marking rules")
    p.set_defaults(func=cmd_rules)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
