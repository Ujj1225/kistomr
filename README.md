# KISTOMR

General-purpose optical mark recognition for multiple-choice answer sheets.
Give it three things and it writes an Excel report:

1. **Student list** - any Excel sheet with a roll/symbol-number column
   (names optional);
2. **Answer key** - typed into Excel, or read from a filled master sheet;
3. **Scanned answer sheets** - a folder of scans (or one multi-page PDF).

The report's first sheet is the publishable one - **Roll/Symbol No. + Name +
Marks**, **Name + Marks**, or **Roll/Symbol No. + Marks**, your choice - and the
other tabs are the audit trail.

> **Sheet layout.** KISTOMR reads the KIST College & SS answer sheet: 100
> questions (A-D) and a 5-digit card number. The printed "Question SET" row is
> not used - every sheet is marked against one answer key. The layout lives
> in `omr/template.py` (`kist_template`).
>
> **Answer key.** Click "Make a blank answer key" (or run
> `python cli.py key-template`), type the answers next to `1.`, `2.`, ... and
> load it with "From Excel". A key typed as `1. A`, `2. B`, ... down one
> column also works.
>
> **Marking.** One bubble per question. Two or more bubbles in a question
> score 0, the same as a wrong answer. A number that is not on the student
> list, or that appears on two sheets, is flagged, and the report shows the
> number and name as written on the sheet next to it.

---

## 1. Install

### Kali Linux / Debian / Ubuntu

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-tk poppler-utils

cd omrscanner
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

`python3-tk` is required for the interface. `poppler-utils` is only a fallback —
PDFs are normally read by PyMuPDF, which pip installs and which needs nothing else.

### Windows — machine with nothing installed (recommended)

Use the standalone **`KISTOMR.exe`**. It contains Python, OpenCV, the Excel
writer and the PDF reader inside one file. The target PC needs **nothing** —
no Python, no Poppler, no installer, no admin rights. Copy the file, double-click it.

There are two ways to obtain that .exe. You cannot build it on Linux —
a Windows executable has to be built on Windows.

**Option A — GitHub builds it for you (no Windows Python needed).**

1. Push this project to a GitHub repository.
2. Open the **Actions** tab → the *Build Windows executable* workflow runs
   automatically (or press *Run workflow*).
3. When it turns green, download the **KISTOMR-windows** artifact.
4. Unzip it. `KISTOMR.exe` is your program.

**Option B — build it once on any Windows PC that has Python.**

1. Install Python 3.11+ from python.org, ticking *"Add Python to PATH"*.
2. Copy this project folder to that PC.
3. Double-click **`build_exe.bat`** and wait a few minutes.
4. The result is `dist\KISTOMR.exe`.

Either way you end up with one file. Copy it to the exam machine — that
machine never needs Python.

> Windows SmartScreen may warn about an unsigned program the first time.
> Choose *More info → Run anyway*. Signing it requires a paid code-signing
> certificate, which is optional.

### Windows — running from source instead

Only if you would rather not build an executable:

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python gui.py
```

Tkinter ships with Python on Windows, so the interface needs nothing extra.


---

## 2. Scanner settings (this matters for accuracy)

On the Epson DS-530II (Epson ScanSmart / Document Capture Pro):

| Setting | Value | Why |
|---|---|---|
| Colour | **Colour** — not greyscale, not B&W | The reader separates the sheet's pink pre-printing from the student's black pen using the **red channel**. In greyscale that separation is gone and accuracy drops materially. |
| Resolution | **300 DPI** | Bubbles are ~24 px across. Lower loses precision, higher just costs time. |
| File type | **JPEG or PDF — both work** | Both are read at full quality. A folder of JPEGs is simplest and lets you resume a run file-by-file. |
| Auto de-skew / auto-rotate | **Off** | The tool deskews from the sheet's own fiducial marks, which is more precise and repeatable than the driver's guess. |
| Auto-crop | Off / "Full page" | Keep the four corner fiducials in frame. |
| Duplex | Off (unless you need side 2) | Blank back sides are detected and skipped, but scanning them just doubles the work. |

Feed all the sheets, let them land in one folder, then run the tool once.

---

## 3. Use - the graphical app

```bash
# Linux
./run_gui.sh

# Windows
KISTOMR.exe        (or: python gui.py)
```

**Step 1 - Student list.** *Choose Excel file* (.xlsx or .xls; CSV also
works). The program finds the roll/symbol-number column by its heading, in
any of the usual spellings - `Roll`, `Roll No.`, `Roll Num`, `Roll Number`,
`Symbol`, `Symbol No.`, `Sym. No.`, `Symbol Number`, `Roll/Symbol No.` and so
on - and the name column likewise (`Name`, `Student Name`, `Full Name`,
`Name of Student`, or separate `First Name` / `Last Name` columns). Title rows
above the headings, a `S.N.` serial column, a `Father's Name` column and
several sheets in one workbook are all handled. The two columns it picked are
shown in drop-downs; if it picked wrongly, choose the right heading there.

What it reports about the list, and why:

- a number listed **twice** - any sheet carrying it goes to review, because
  the list itself cannot say whose sheet it is;
- a number with **letters or dashes** in it (`KIST-12`) - skipped and named,
  since a bubbled sheet can only carry digits;
- two columns that **could both** be the number (`Roll No` and `Symbol No`) -
  the first is used and you are told, so you can switch.

**Step 2 - Answer key.** *From Excel*: a sheet with a `Question` and an
`Answer` column (rows in any order, `A`-`D`, upper or lower case), or just one
column of letters with question 1 at the top. Every question from 1 to N must
appear exactly once with a valid letter, or the key is refused with the bad
rows named - nothing is filled in. If N is less than the sheet's question
count you are asked to confirm the exam is N questions long; bubbles after N
are then ignored. *Read master sheet* reads a sheet the examiner has filled
instead.

**Step 3 - Scanned sheets.** Pick the folder of scans (JPEG/PNG/TIFF/PDF).
Results go to `omr_output` inside it unless you choose another folder.

**Step 4 - Report.** Choose the columns and press *Start marking*. Results
appear as each sheet is scored and are written to disk immediately; tick
*Resume* to continue a run that was interrupted.

Without a student list the program will still mark (Number + Marks only),
but it warns you first: the list is what catches a roll number that was
bubbled wrongly or mis-read.

## 4. Use - the command line

```bash
python cli.py run scans/ -k key.xlsx --roster students.xlsx -o results
python cli.py run scans/ -k key.xlsx --roster students.xlsx -o results --report name
python cli.py run scans/ -k key.xlsx -o results --report id        # no list
python cli.py run scans/ -k key.xlsx --roster s.xlsx --questions 50   # 50-question exam
python cli.py run scans/ -k key.xlsx --roster s.xlsx --id-col "Symbol No"  # force a column
python cli.py key MASTER.jpg -o results     # read a master sheet into answer_key.json
python cli.py check scans/                  # alignment dry-run, no scoring
python cli.py rules                         # print the marking rules
```

`--report` is `full` (number + name + marks, the default), `name` or `id`.

---

## 5. What you get

```
omr_output/
├── final_results.xlsx      Results | Details | Needs Review | Summary | ...
├── final_results.csv       appended live, one row per sheet
├── needs_manual_review.csv only the sheets a person must look at
├── answer_key.json         the key the run used
└── annotated_scans/        every sheet, marked up
```

**Results** carries the columns you chose, using the list's own heading for
the number column (`Roll No.`, `Symbol Number`...), plus a **Remarks** column
that is empty for a clean result and otherwise says why it is not final.
Program and College columns appear only if your list has them.

- A sheet whose number is **not on the list** is sent to review; in a
  *Name + Marks* report its name cell reads `NOT ON LIST (number read: ...)`
  in red rather than being left blank.
- Students on the list with **no sheet** are listed on the *No Sheet Scanned*
  tab (absentees, or a sheet that never went through the scanner).
- **Needs Review** names the exact questions to look at on each sheet.

On an annotated sheet: **green** = marked and correct, **red** = marked and
wrong (the correct answer ringed thin blue), **yellow** = ambiguous or
over-marked.

Names are never read from the handwriting on the sheet into the report: they
come only from your list, matched on the bubbled number, exactly - nothing is
fuzzy-matched. Excel's habit of dropping leading zeros is allowed for
(`1234567` in the list matches sheet `01234567`).

---

## 6. The marking rules

These live in `omr/rules.py` and nowhere else, so they can be audited without
reading the rest of the code. `python cli.py rules` prints them.

| | |
|---|---|
| **R1** | One answer per question. |
| **R2** | A bubble counts as filled when more than half of it is darkened. Only the area inside the printed ring is measured, and the sheet's own pre-printed ink is subtracted first. |
| **R3** | Exactly one bubble over half filled, with no other bubble close, is accepted outright. |
| **R4** | Two or more bubbles filled: the question is rejected and scores zero. The reader never guesses which one was meant. |
| **R5** | No bubble marked: blank, scores zero. |
| **R6** | Faint or contested marks are flagged for a human, never guessed. |
| **R7** | Below the half-filled line, a mark must beat the runner-up by 12 points to be accepted. |
| **R8** | All 8 symbol-number columns must read cleanly, or the sheet goes to manual review — a score cannot be published against an unidentified candidate. |
| **R9** | A sheet that cannot be aligned is never scored. |
| **R10** | +1 correct; 0 for wrong, blank, over-marked or flagged. No negative marking unless set in *Settings* (marks per wrong answer). |
| **R11** | Duplicate symbol numbers are flagged. |
| **R12** | The answer key must read perfectly or it is rejected - a typed Excel key too: every question 1..N exactly once, each a valid letter. |
| **R13** | A key for questions 1..N marks only those N; bubbles after N are ignored. The operator confirms N first. |

---

## 7. How it works

1. **Register.** Four solid black fiducial discs are located, and several
   corner hypotheses are proposed. Each is warped and then *verified* by
   checking that real discs sit at the four expected fiducial positions. This
   matters: the bubble lattice is periodic, so a grid shifted by one column
   still lands on rings and looks correct — the fiducials are not periodic, so
   they pin down the absolute position. Sheets fed upside down are detected
   and corrected automatically.
2. **Separate the ink.** The sheet is pre-printed in magenta; pen is black or
   blue. In the **red channel** the pre-printing reads as near-white while pen
   stays dark, so every printed ring, heading and shaded band disappears.
3. **Lock the grid.** A morphological top-hat isolates the thin printed rings
   from the large shaded bands, and each block is shifted onto them
   independently, absorbing residual rotation and scale.
4. **Subtract the baseline.** Each bubble is pre-printed with its own letter,
   so an *empty* bubble already reads ~0.28 ink. The per-bubble baseline is
   learned from the median of ~30 sheets in the batch and subtracted. Empty
   bubbles then read ~0.00 and filled ones ~0.89.
5. **Decide** using the rules above, and refuse rather than guess.

---

## 8. Measured accuracy

Against 150 synthetic sheets with known ground truth, degraded with 1–5° skew,
translation, scale, uneven illumination, sensor noise, JPEG compression, some
sheets fed upside down, and deliberately imperfect human fills:

```
symbol numbers correct : 150/150 (100.00%)
questions read correctly: 14869/15000 (99.13%)
flagged for review      :   131      (0.87%)
SILENTLY WRONG          :     0      (0.0000%)
throughput              : ~0.15 s/sheet -> 850 sheets in about 2-3 minutes
```

The number that matters for a public exam is the last one: **zero questions
were answered confidently and wrongly.** Everything the reader could not see
clearly was flagged rather than guessed.

### Stress test - 100 sheets across 10 adverse conditions

Feed stretch, roller streaks, dust specks, edge shadow, a folded corner over a
fiducial, erasure ghosts, ticks instead of fills, a dying pen, and over- and
under-exposure:

```
sheets registered       : 100/100
symbol numbers correct  : 100/100
questions correct       : 98.23%
flagged for review      : 1.77%
SILENTLY WRONG          : 0  (0.0000%)
```

Weakest condition is heavy under-exposure (92.6% correct, everything else
flagged rather than guessed) - which is why the scanner table above insists on
a normal exposure.

**These figures come from synthetic sheets, not from your scanner.** Before
publishing any result, run the tool over a batch you have also marked by hand
and compare — `python cli.py validate` exists for exactly that. Real scans
differ from simulated ones in ways no simulation fully captures.

## 9. Before publishing results

1. Confirm the answer key: the app shows it after loading (and the log prints
   all of it). For a master sheet, also open
   `annotated_scans/MASTER_ANSWER_KEY.jpg` and check the green rings.
2. Work through `needs_manual_review.csv`. It names the exact question numbers
   to look at, so it is a handful of bubbles per sheet, not a re-mark.
3. Check the **Duplicates** sheet if it is present.
4. Spot-check 20–30 `OK` sheets against their annotated images.
5. Confirm the row count in **Results** plus **No Sheet Scanned** equals the
   number of students on the list.
