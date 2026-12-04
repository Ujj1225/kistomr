"""KISTOMR - desktop application.

A general OMR marker: nothing in it is tied to one exam or one list.

    1. Student list   - any Excel sheet; the roll/symbol-number column and the
                        name column are found by their headings, whatever the
                        spelling ("Roll No.", "Symbol Number", "Roll/Symbol"...)
    2. Answer key     - typed into Excel, or read from a filled master sheet
    3. Scanned sheets - a folder of scans (or one multi-page PDF)
    4. Report         - Number + Name + Marks, Name + Marks, or Number + Marks

Runs identically on Windows and Kali Linux: Tkinter ships with Python, so
there is nothing extra to install for the interface itself.
"""
from __future__ import annotations

import os
import platform
import queue
import subprocess
import sys
import threading
import traceback
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

sys.path.insert(0, str(Path(__file__).resolve().parent))

from omr.config import Config
from omr.keys import (AnswerKey, describe_key_problems, key_from_table,
                      write_key_template)
from omr.sheets import load_profile
from omr.roster import write_roster_template
from omr.loader import probe_source
from omr.pipeline import calibrate_reference, process_batch, read_master_key
from omr.roster import Roster
from omr.rules import rule_summary
from omr.template import Template, default_template

APP_NAME = "KISTOMR"
APP_VERSION = "2.0"

# ---- palette: greens -----------------------------------------------------
BG = "#e3f1e7"          # window - soft mint
CARD = "#ffffff"
INK = "#15241b"
MUTED = "#5d7265"
LINE = "#c6dfcf"
PRIMARY = "#1b5e3a"     # header / badges - deep green
ACCENT = "#2e8b57"      # primary buttons - sea green
ACCENT_DARK = "#226b43"
SOFT = "#e6f2ea"        # secondary buttons / entries
SOFT_DARK = "#d2e7d9"
GOOD = "#1a7f3c"
WARN = "#a86a00"
BAD = "#b3261e"

NO_NAMES = "(no names)"

# Report layouts: (key, label template, columns)
REPORTS = (
    ("full", "{id} + Name + Marks", ("id", "name", "marks")),
    ("name", "Name + Marks", ("name", "marks")),
    ("id", "{id} + Marks", ("id", "marks")),
)


def asset(name: str) -> Path:
    """A bundled file, both from source and inside the PyInstaller .exe."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / "assets" / name


def load_image(name: str, height: int):
    """PhotoImage of an asset scaled to ``height`` px, or None if unavailable."""
    try:
        from PIL import Image, ImageTk
        with Image.open(asset(name)) as im:
            im = im.convert("RGBA")
            w = max(1, round(im.width * height / im.height))
            return ImageTk.PhotoImage(im.resize((w, height), Image.LANCZOS))
    except Exception:
        return None


def ui_font(size=10, bold=False):
    fam = "Segoe UI" if platform.system() == "Windows" else "DejaVu Sans"
    return (fam, size, "bold" if bold else "normal")


def mono_font(size=9):
    fam = "Consolas" if platform.system() == "Windows" else "DejaVu Sans Mono"
    return (fam, size)


def open_path(path: Path) -> None:
    """Open a file or folder in the OS file manager / default application."""
    path = Path(path)
    try:
        if platform.system() == "Windows":
            os.startfile(str(path))                       # noqa: S606
        elif platform.system() == "Darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
    except Exception as e:
        messagebox.showerror(APP_NAME, f"Could not open:\n{path}\n\n{e}")


class Card(tk.Frame):
    """A white panel with a step number, title and body area."""

    def __init__(self, parent, step: str, title: str, subtitle: str = ""):
        super().__init__(parent, bg=CARD, highlightbackground=LINE,
                         highlightthickness=1, bd=0)
        head = tk.Frame(self, bg=CARD)
        head.pack(fill="x", padx=16, pady=(12, 0))
        tk.Label(head, text=step, bg=PRIMARY, fg="white",
                 font=ui_font(9, True), width=3, pady=2).pack(side="left")
        tk.Label(head, text=title, bg=CARD, fg=INK,
                 font=ui_font(11, True)).pack(side="left", padx=(10, 0))
        if subtitle:
            tk.Label(head, text=subtitle, bg=CARD, fg=MUTED,
                     font=ui_font(9)).pack(side="left", padx=(10, 0))
        self.body = tk.Frame(self, bg=CARD)
        self.body.pack(fill="both", expand=True, padx=16, pady=12)


class ScrollColumn(tk.Frame):
    """A vertically scrolling column, so the steps fit on a laptop screen."""

    def __init__(self, parent):
        super().__init__(parent, bg=BG)
        self.canvas = tk.Canvas(self, bg=BG, highlightthickness=0, bd=0)
        sb = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.inner = tk.Frame(self.canvas, bg=BG)
        self._win = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.canvas.configure(yscrollcommand=sb.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.inner.bind("<Configure>", lambda e: self.canvas.configure(
            scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(
            self._win, width=e.width))
        for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.bind_all(seq, self._wheel, add="+")

    def _wheel(self, e):
        w = e.widget
        while w is not None and w is not self:      # only when over this column
            w = getattr(w, "master", None)
        if w is None:
            return
        step = -1 if (getattr(e, "num", 0) == 4 or getattr(e, "delta", 0) > 0) else 1
        self.canvas.yview_scroll(step, "units")


class OMRApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"{APP_NAME} {APP_VERSION}")
        self.geometry("1200x800")
        self.minsize(980, 640)
        self.configure(bg=BG)
        self._icon = load_image("kist_icon.png", 64)
        if self._icon is not None:
            self.iconphoto(True, self._icon)

        # The KIST College & SS sheet: 5-digit card number, Question SET row,
        # 100 questions (omr/sheets.py).
        self.cfg, self.tpl = load_profile()
        self.key: AnswerKey | None = None
        # No list is built in: every exam brings its own.
        self.roster: Roster | None = None
        self.roster_path: str = ""

        self.scan_dir = tk.StringVar()
        self.out_dir = tk.StringVar()
        self.key_status = tk.StringVar(value="")
        self.scan_status = tk.StringVar(value="No folder selected")
        self.roster_status = tk.StringVar(value="")
        self.roster_warn = tk.StringVar(value="")
        self.id_choice = tk.StringVar()
        self.name_choice = tk.StringVar()
        self.report_kind = tk.StringVar(value="full")
        self.progress_text = tk.StringVar(value="Idle")
        self.save_annotated = tk.BooleanVar(value=True)

        self.queue: queue.Queue = queue.Queue()
        self.cancel_flag = threading.Event()
        self.worker: threading.Thread | None = None
        self.outcome = None

        self._build_style()
        self._build_ui()
        self.after(80, self._drain_queue)

    # ------------------------------------------------------------ styling
    def _build_style(self):
        st = ttk.Style(self)
        try:
            st.theme_use("clam")
        except tk.TclError:
            pass
        st.configure("TProgressbar", troughcolor=SOFT_DARK, background=ACCENT,
                     bordercolor=SOFT_DARK, lightcolor=ACCENT, darkcolor=ACCENT,
                     thickness=18)
        st.configure("Treeview", font=ui_font(9), rowheight=23,
                     fieldbackground=CARD, background=CARD, foreground=INK)
        st.configure("Treeview.Heading", font=ui_font(9, True),
                     background=SOFT_DARK, foreground=INK)
        st.map("Treeview", background=[("selected", "#bfe3cc")],
               foreground=[("selected", INK)])
        st.configure("TCombobox", fieldbackground=SOFT, background=SOFT)
        st.configure("Vertical.TScrollbar", background=SOFT_DARK,
                     troughcolor=BG, bordercolor=BG, arrowcolor=PRIMARY)

    def _button(self, parent, text, cmd, primary=False, width=None):
        b = tk.Button(parent, text=text, command=cmd,
                      bg=ACCENT if primary else SOFT,
                      fg="white" if primary else INK,
                      font=ui_font(10, primary), relief="flat", bd=0,
                      activebackground=ACCENT_DARK if primary else SOFT_DARK,
                      activeforeground="white" if primary else INK,
                      cursor="hand2", padx=14, pady=7)
        if width:
            b.configure(width=width)
        return b

    def _label(self, parent, var=None, text="", fg=MUTED):
        return tk.Label(parent, textvariable=var, text=text, bg=CARD, fg=fg,
                        font=ui_font(9), anchor="w", justify="left",
                        wraplength=415)

    # ----------------------------------------------------------------- UI
    def _build_ui(self):
        self._build_header()
        body = tk.Frame(self, bg=BG)
        body.pack(fill="both", expand=True, padx=16, pady=(0, 12))
        body.columnconfigure(0, weight=0, minsize=500)
        body.columnconfigure(1, weight=1)
        body.rowconfigure(0, weight=1)

        col = ScrollColumn(body)
        col.grid(row=0, column=0, sticky="nsew", padx=(0, 12))
        right = tk.Frame(body, bg=BG)
        right.grid(row=0, column=1, sticky="nsew")

        left = col.inner
        self._build_roster_card(left)
        self._build_key_card(left)
        self._build_scan_card(left)
        self._build_run_card(left)
        self._build_results(right)
        self._refresh_report_labels()

    def _build_header(self):
        h = tk.Frame(self, bg=PRIMARY, height=64)
        h.pack(fill="x")
        h.pack_propagate(False)
        self._logo = load_image("kist_logo.png", 46)
        if self._logo is not None:
            badge = tk.Frame(h, bg="white", padx=8, pady=3)
            badge.pack(side="left", padx=(14, 0), pady=6)
            tk.Label(badge, image=self._logo, bg="white", bd=0).pack()
        tk.Label(h, text=APP_NAME, bg=PRIMARY, fg="white",
                 font=ui_font(17, True)).pack(side="left", padx=(14, 20))
        tk.Label(h, text=f"OMR answer-sheet marking  ·  {self.tpl.n_questions} "
                         f"questions  ·  {self.cfg.roll_digits}-digit roll/symbol number",
                 bg=PRIMARY, fg="#bfe6cf", font=ui_font(9)).pack(side="left")
        rp = tk.Frame(h, bg=PRIMARY)
        rp.pack(side="right", padx=16)
        for txt, cmd in (("Marking rules", self._show_rules),
                         ("Settings", self._show_settings)):
            tk.Button(rp, text=txt, command=cmd, bg=PRIMARY, fg="white",
                      font=ui_font(9), relief="flat", bd=0, cursor="hand2",
                      activebackground="#14472c", activeforeground="white",
                      highlightthickness=0,
                      padx=10).pack(side="left")

    def _build_roster_card(self, parent):
        c = Card(parent, "1", "Student list", "Excel sheet")
        c.pack(fill="x", pady=(12, 0))
        row = tk.Frame(c.body, bg=CARD)
        row.pack(fill="x")
        self._button(row, "Choose Excel file", self._pick_roster,
                     primary=True).pack(side="left")
        self._button(row, "Clear", self._clear_roster).pack(side="left", padx=8)
        self._button(row, "Sample list", self._make_roster_template).pack(side="left")
        self.roster_lbl = self._label(c.body, self.roster_status)
        self.roster_lbl.pack(fill="x", pady=(10, 0))

        # Which columns were taken - shown so the operator can see it, and
        # changeable in case the guess was wrong.
        self.col_frame = tk.Frame(c.body, bg=CARD)
        grid = self.col_frame
        tk.Label(grid, text="Roll/Symbol number column", bg=CARD, fg=INK,
                 font=ui_font(9)).grid(row=0, column=0, sticky="w", pady=2)
        self.id_combo = ttk.Combobox(grid, textvariable=self.id_choice,
                                     state="readonly", width=28)
        self.id_combo.grid(row=0, column=1, sticky="w", padx=(8, 0), pady=2)
        tk.Label(grid, text="Name column", bg=CARD, fg=INK,
                 font=ui_font(9)).grid(row=1, column=0, sticky="w", pady=2)
        self.name_combo = ttk.Combobox(grid, textvariable=self.name_choice,
                                       state="readonly", width=28)
        self.name_combo.grid(row=1, column=1, sticky="w", padx=(8, 0), pady=2)
        self.id_combo.bind("<<ComboboxSelected>>", lambda e: self._reload_roster())
        self.name_combo.bind("<<ComboboxSelected>>", lambda e: self._reload_roster())
        self.warn_lbl = self._label(c.body, self.roster_warn, fg=WARN)

    def _build_key_card(self, parent):
        c = Card(parent, "2", "Answer key")
        c.pack(fill="x", pady=(12, 0))
        row = tk.Frame(c.body, bg=CARD)
        row.pack(fill="x")
        self._button(row, "From Excel", self._load_key_table,
                     primary=True).pack(side="left")
        self._button(row, "Read master sheet", self._pick_master).pack(side="left", padx=(8, 0))
        self._button(row, "Saved key", self._load_key).pack(side="left", padx=(8, 0))
        row2 = tk.Frame(c.body, bg=CARD)
        row2.pack(fill="x", pady=(8, 0))
        self._button(row2, "Sample key", self._make_key_template).pack(side="left")
        self.key_lbl = self._label(c.body, self.key_status)
        self.key_lbl.pack(fill="x", pady=(10, 0))

    def _build_scan_card(self, parent):
        c = Card(parent, "3", "Scanned answer sheets", "a folder of scans")
        c.pack(fill="x", pady=(12, 0))
        row = tk.Frame(c.body, bg=CARD)
        row.pack(fill="x")
        tk.Entry(row, textvariable=self.scan_dir, font=ui_font(9), relief="flat",
                 bg=SOFT, bd=6).pack(side="left", fill="x", expand=True)
        self._button(row, "Folder", self._pick_folder,
                     primary=True).pack(side="left", padx=(8, 0))
        self._button(row, "PDF", self._pick_pdf).pack(side="left", padx=(6, 0))
        self._label(c.body, self.scan_status).pack(fill="x", pady=(8, 0))

        row2 = tk.Frame(c.body, bg=CARD)
        row2.pack(fill="x", pady=(8, 0))
        tk.Label(row2, text="Save results in:", bg=CARD, fg=MUTED,
                 font=ui_font(9)).pack(side="left")
        tk.Entry(row2, textvariable=self.out_dir, font=ui_font(9), relief="flat",
                 bg=SOFT, bd=6).pack(side="left", fill="x", expand=True, padx=(6, 0))
        self._button(row2, "...", self._pick_out).pack(side="left", padx=(8, 0))

    def _build_run_card(self, parent):
        c = Card(parent, "4", "Report", "choose the columns, then start")
        c.pack(fill="x", pady=(12, 12))

        self.report_radios = {}
        for kind, label, _ in REPORTS:
            rb = tk.Radiobutton(c.body, text=label.format(id="Roll No."),
                                variable=self.report_kind, value=kind, bg=CARD,
                                fg=INK, font=ui_font(10), activebackground=CARD,
                                selectcolor=SOFT, anchor="w", bd=0,
                                highlightthickness=0)
            rb.pack(anchor="w")
            self.report_radios[kind] = rb

        opts = tk.Frame(c.body, bg=CARD)
        opts.pack(fill="x", pady=(8, 0))
        for var, txt in ((self.save_annotated, "Save marked-up images of every sheet"),):
            tk.Checkbutton(opts, text=txt, variable=var, bg=CARD, fg=INK,
                           font=ui_font(9), activebackground=CARD,
                           selectcolor=SOFT, bd=0,
                           highlightthickness=0).pack(anchor="w")

        row = tk.Frame(c.body, bg=CARD)
        row.pack(fill="x", pady=(10, 0))
        self.start_btn = self._button(row, "Start marking", self._start, primary=True)
        self.start_btn.pack(side="left")
        self.cancel_btn = self._button(row, "Cancel", self._cancel)
        self.cancel_btn.pack(side="left", padx=8)
        self.cancel_btn.configure(state="disabled")

        self.pbar = ttk.Progressbar(c.body, mode="determinate", maximum=100)
        self.pbar.pack(fill="x", pady=(12, 4))
        self._label(c.body, self.progress_text).pack(fill="x")

        counts = tk.Frame(c.body, bg=CARD)
        counts.pack(fill="x", pady=(10, 0))
        self.count_lbls = {}
        for k, colour in (("Scored", GOOD), ("Check", WARN), ("Failed", BAD)):
            f = tk.Frame(counts, bg=CARD)
            f.pack(side="left", expand=True, fill="x")
            v = tk.Label(f, text="0", bg=CARD, fg=colour, font=ui_font(16, True))
            v.pack()
            tk.Label(f, text=k, bg=CARD, fg=MUTED, font=ui_font(8)).pack()
            self.count_lbls[k] = v

        row3 = tk.Frame(c.body, bg=CARD)
        row3.pack(fill="x", pady=(12, 0))
        self.excel_btn = self._button(row3, "Open report (Excel)", self._open_excel)
        self.excel_btn.pack(side="left")
        self.excel_btn.configure(state="disabled")
        self.folder_btn = self._button(row3, "Open output folder", self._open_out)
        self.folder_btn.pack(side="left", padx=8)
        self.folder_btn.configure(state="disabled")

    def _build_results(self, parent):
        c = tk.Frame(parent, bg=CARD, highlightbackground=LINE, highlightthickness=1)
        c.pack(fill="both", expand=True, pady=(12, 0))
        tk.Label(c, text="Results", bg=CARD, fg=INK, font=ui_font(11, True),
                 anchor="w").pack(fill="x", padx=16, pady=(12, 6))

        wrap = tk.Frame(c, bg=CARD)
        wrap.pack(fill="both", expand=True, padx=16, pady=(0, 8))
        cols = ("symbol", "name", "marks", "status", "file")
        self.tree = ttk.Treeview(wrap, columns=cols, show="headings", height=14)
        for cid, txt, w, anchor in (("symbol", "Roll No.", 120, "center"),
                                    ("name", "Name", 170, "w"),
                                    ("marks", "Marks", 58, "center"),
                                    ("status", "Status", 120, "w"),
                                    ("file", "File", 130, "w")):
            self.tree.heading(cid, text=txt)
            self.tree.column(cid, width=w, anchor=anchor)
        sb = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.tag_configure("ok", foreground=INK)
        self.tree.tag_configure("review", foreground=WARN)
        self.tree.tag_configure("bad", foreground=BAD)

        tk.Label(c, text="Activity log", bg=CARD, fg=INK, font=ui_font(10, True),
                 anchor="w").pack(fill="x", padx=16, pady=(4, 4))
        lw = tk.Frame(c, bg=CARD)
        lw.pack(fill="both", expand=False, padx=16, pady=(0, 14))
        self.log = tk.Text(lw, height=9, font=mono_font(9), bg="#0f2a1c",
                           fg="#cdeedd", relief="flat", wrap="word", bd=8)
        lsb = ttk.Scrollbar(lw, orient="vertical", command=self.log.yview)
        self.log.configure(yscrollcommand=lsb.set, state="disabled")
        self.log.pack(side="left", fill="both", expand=True)
        lsb.pack(side="right", fill="y")

    # -------------------------------------------------------------- helpers
    def _log(self, msg: str, level: str = "info"):
        self.log.configure(state="normal")
        prefix = {"info": "  ", "warn": "! ", "err": "X ", "ok": "+ "}.get(level, "  ")
        self.log.insert("end", f"{prefix}{msg}\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def _set_key_status(self, text: str, colour: str = MUTED):
        self.key_status.set(text)
        self.key_lbl.configure(fg=colour)

    def _id_label(self) -> str:
        return (self.roster.id_label if self.roster and self.roster.id_label
                else "Roll No.")

    def _refresh_report_labels(self):
        has_names = bool(self.roster and self.roster.has_names)
        for kind, label, cols in REPORTS:
            self.report_radios[kind].configure(
                text=label.format(id=self._id_label()),
                state="normal" if (has_names or "name" not in cols) else "disabled")
        # Without names only "Roll No. + Marks" is possible, so it is picked
        # automatically; when a list with names arrives the full report comes
        # back, but only if it was this code - not the operator - that chose id.
        if not has_names:
            if self.report_kind.get() != "id":
                self.report_kind.set("id")
                self._auto_id = True
        elif getattr(self, "_auto_id", False):
            self.report_kind.set("full")
            self._auto_id = False
        self.tree.heading("symbol", text=self._id_label())

    # ------------------------------------------------------- step 1: list
    def _pick_roster(self):
        path = filedialog.askopenfilename(
            title="Student list (Excel)",
            filetypes=[("Excel", "*.xlsx *.xls *.xlsm"),
                       ("CSV", "*.csv"), ("All files", "*.*")])
        if path:
            self._load_roster(path)

    def _load_roster(self, path: str, id_col: str | None = None,
                     name_col: str | None = None):
        try:
            roster = Roster.load(Path(path), self.cfg.roll_digits,
                                 id_col=id_col, name_col=name_col)
        except Exception as e:
            what = ("Could not read the student list" if isinstance(e, ValueError)
                    else "Could not open the file")
            messagebox.showerror(APP_NAME, f"{what}:\n\n{e}")
            # A rejected column choice leaves the previous list in force, so
            # put the drop-downs back to what is actually being used.
            if self.roster is not None:
                self.id_choice.set(self.roster.id_label)
                self.name_choice.set(self.roster.name_label or NO_NAMES)
            return
        self.roster, self.roster_path = roster, path

        note = (f"{roster.entries} students from {Path(path).name}"
                + (f" ({len(roster.sheets_used)} sheets)"
                   if len(roster.sheets_used) > 1 else ""))
        if not roster.has_names:
            note += (f"\nNo names in this list - the report will use "
                     f"'{roster.id_label} + Marks'.")
        if roster.has_programs():
            note += f"\nPrograms: {len(set(roster.programs.values()))}"
        if roster.has_colleges():
            note += f"   Colleges: {len(set(roster.colleges.values()))}"
        self.roster_status.set(note)
        self.roster_lbl.configure(fg=GOOD)

        heads = [h for h in roster.headers if h]
        if heads and not heads[0].startswith("Column "):
            self.id_combo.configure(values=heads)
            self.name_combo.configure(values=heads + [NO_NAMES])
            self.id_choice.set(roster.id_label)
            self.name_choice.set(roster.name_label or NO_NAMES)
            self.col_frame.pack(fill="x", pady=(8, 0), after=self.roster_lbl)
        else:
            self.col_frame.pack_forget()

        warns = list(roster.warnings)
        if roster.duplicates:
            dup = sorted(set(roster.duplicates))
            warns.append(f"{len(dup)} number(s) are listed more than once "
                         f"({', '.join(dup[:6])}). Sheets with these numbers "
                         f"will be sent to 'Needs Review'.")
        if roster.skipped:
            warns.append(f"{roster.skipped} row(s) without a number were skipped.")
        self.roster_warn.set("\n".join("• " + w for w in warns))
        if warns:
            self.warn_lbl.pack(fill="x", pady=(8, 0))
        else:
            self.warn_lbl.pack_forget()

        self._refresh_report_labels()
        if not roster.has_names:
            self.report_kind.set("id")
        self._log(f"Student list: {roster.entries} students, number column "
                  f"'{roster.id_label}', name column "
                  f"'{roster.name_label or 'none'}'", "ok")
        for w in warns:
            self._log(w, "warn")

    def _reload_roster(self):
        """Re-read the list after the operator picked a different column."""
        if not self.roster_path:
            return
        name = self.name_choice.get()
        heads = [h for h in (self.roster.headers if self.roster else []) if h]
        if name == NO_NAMES:
            name_col = ""
        elif name in heads:
            name_col = name
        else:
            name_col = None          # e.g. "First Name + Last Name": auto-detect
        self._load_roster(self.roster_path, id_col=self.id_choice.get() or None,
                          name_col=name_col)

    def _clear_roster(self):
        self.roster, self.roster_path = None, ""
        self.roster_status.set("")
        self.roster_lbl.configure(fg=MUTED)
        self.roster_warn.set("")
        self.col_frame.pack_forget()
        self.warn_lbl.pack_forget()
        self._refresh_report_labels()

    # -------------------------------------------------------- step 2: key
    def _accept_key(self, key: AnswerKey, where: str) -> bool:
        """Final checks every key passes, however it was made."""
        n_sheet = self.tpl.n_questions
        problems = describe_key_problems(key, n_sheet)
        if key.sets and self.tpl.set_grid is None:
            problems.append("This key has a column per question set ("
                            + ", ".join(f"Set {s}" for s in key.sets)
                            + "). KISTOMR uses one answer key for every sheet - "
                            "keep a single 'Answer' column.")
        if problems:
            self._set_key_status("Answer key refused - see the log.", BAD)
            for p in problems:
                self._log(p, "err")
            messagebox.showerror(APP_NAME, "The answer key was refused:\n\n"
                                 + "\n".join(problems))
            return False
        n = len(key.answers)
        if n < n_sheet and not messagebox.askyesno(
                APP_NAME,
                f"This key has answers for questions 1 to {n}, but the sheet "
                f"has {n_sheet} questions.\n\nIs this exam {n} questions long?\n\n"
                f"Yes - mark questions 1-{n} only; anything bubbled in "
                f"{n + 1}-{n_sheet} is ignored.\nNo - go back and fix the key."):
            self._set_key_status("Answer key not used.", BAD)
            return False
        self.key = key
        if key.sets:
            n = len(key.answers)
            self._set_key_status(
                f"{n} answers per set for sets {', '.join(key.sets)} from {where}"
                + (f"  (exam of {n} questions)" if n < n_sheet else ""), GOOD)
            for sl, ans in key.sets.items():
                self._log(f"Answer key set {sl}: "
                          + "".join(key.labels[a] for a in ans), "ok")
            return True
        letters = "".join(key.as_letters())
        # Short on purpose: the full key is in the activity log.
        self._set_key_status(
            "Loaded"
            + (f" - {n} questions" if n < n_sheet else "")
            + (f" - left out {self._qlist(key.dropped)}" if key.dropped else ""),
            GOOD)
        self._log(f"Answer key ready: {n} answers from {where}: {letters}", "ok")
        return True

    def _make_roster_template(self):
        path = filedialog.asksaveasfilename(
            title="Save a sample student list", defaultextension=".xlsx",
            initialfile="student_list.xlsx", filetypes=[("Excel", "*.xlsx")])
        if not path:
            return
        try:
            write_roster_template(Path(path))
        except Exception as e:
            messagebox.showerror(APP_NAME, f"Could not write the file:\n\n{e}")
            return
        self._log(f"Sample student list written: {path}", "ok")
        if messagebox.askyesno(
                APP_NAME, "Sample student list saved.\n\n"
                "Column A: Roll No. (the card number, e.g. 00101)\n"
                "Column B: Name\n\n"
                "Replace the example rows with your students, save, then load "
                "it with 'Choose Excel file'.\n\nOpen it now?"):
            open_path(Path(path))

    def _make_key_template(self):
        path = filedialog.asksaveasfilename(
            title="Save a sample answer key", defaultextension=".xlsx",
            initialfile="answer_key.xlsx", filetypes=[("Excel", "*.xlsx")])
        if not path:
            return
        try:
            write_key_template(Path(path), self.tpl.n_questions,
                               list(self.cfg.option_labels), examples=True)
        except Exception as e:
            messagebox.showerror(APP_NAME, f"Could not write the file:\n\n{e}")
            return
        self._log(f"Sample answer key written: {path}", "ok")
        if messagebox.askyesno(
                APP_NAME, "Sample answer key saved.\n\n"
                "Column A: question number (1., 2., 3. ...)\n"
                "Column B: the correct answer - A, B, C or D\n\n"
                "Questions 1-3 are filled in as an example. Replace them with "
                "the real answers, fill in the rest, save, then load it with "
                "'From Excel'.\n\nOpen it now?"):
            open_path(Path(path))

    def _load_key_table(self):
        path = filedialog.askopenfilename(
            title="Answer key (Excel)",
            filetypes=[("Excel or CSV", "*.xlsx *.xls *.xlsm *.csv"),
                       ("All files", "*.*")])
        if not path:
            return
        try:
            key = key_from_table(Path(path), self.cfg, self.tpl.n_questions)
        except ValueError as e:
            self._set_key_status("Answer key refused - see the log.", BAD)
            self._log(str(e), "err")
            messagebox.showerror(APP_NAME, str(e))
            return
        self._accept_key(key, Path(path).name)

    @staticmethod
    def _qlist(qs: list[int]) -> str:
        return ", ".join(map(str, qs[:15])) + (" ..." if len(qs) > 15 else "")

    def _pick_master(self):
        path = filedialog.askopenfilename(
            title="Select the filled master answer sheet",
            filetypes=[("Scans", "*.jpg *.jpeg *.png *.tif *.tiff *.bmp *.pdf"),
                       ("All files", "*.*")])
        if not path:
            return
        self._log(f"Reading master answer sheet: {Path(path).name}")
        self.cfg.save_annotated = self.save_annotated.get()
        out = Path(self.out_dir.get()) if self.out_dir.get() else Path(path).parent / "omr_output"
        try:
            key, info = read_master_key(Path(path), self.tpl, self.cfg, out)
        except Exception as e:
            self._log(f"Failed to read master sheet: {e}", "err")
            messagebox.showerror(APP_NAME, f"Could not read the master sheet:\n\n{e}")
            return
        for w in info.get("warnings", []):
            self._log(w, "warn")
        if key is None:
            self._set_key_status("Master sheet could not be read. See log.", BAD)
            messagebox.showerror(APP_NAME, "The master answer sheet could not be "
                                 "aligned.\n\n" + "\n".join(info.get("warnings", [])))
            return
        guessed = info.get("guessed") or []
        if guessed and not messagebox.askyesno(
                APP_NAME, "On the master sheet these question(s) are not clearly "
                "marked. The darkest bubble was taken:\n\n"
                + ", ".join(f"Q{n} = {a}" for n, a in guessed)
                + "\n\nUse these answers?\n\nYes - use them.\n"
                "No - stop, so the master sheet can be fixed or the key typed "
                "into Excel."):
            self._set_key_status("Answer key not used.", BAD)
            return
        if key.missing:
            reading = info.get("reading")
            status = ({q.index + 1: q.status for q in reading.questions}
                      if reading is not None else {})
            # A question with no bubble at all on the master is the examiner
            # leaving it out. One that is half-filled or double-marked is a
            # bubble nobody can be sure of - R12 still refuses those, because
            # a wrong key entry marks every candidate wrong.
            unclear = [n for n in key.missing if status.get(n) != "BLANK"]
            if unclear:
                self._set_key_status(
                    f"Key refused - question(s) {self._qlist(unclear)} not clearly "
                    f"marked on the master sheet.", BAD)
                self._log(f"Master sheet: question(s) {self._qlist(unclear)} are "
                          f"half-filled or marked twice", "err")
                messagebox.showwarning(
                    APP_NAME, f"On the master sheet, question(s) "
                    f"{self._qlist(unclear)} are not clearly marked (half-filled "
                    f"or more than one bubble).\n\nFix those bubbles and read it "
                    f"again, or type the key into Excel and use 'From Excel'.")
                return
            # Blanks after the last answered question: a shorter exam
            # (_accept_key asks to confirm the length).
            last = max((i + 1 for i, a in enumerate(key.answers) if a is not None),
                       default=0)
            key.answers = key.answers[:last]
            inner = [n for n in key.missing if n <= last]
            if inner and not messagebox.askyesno(
                    APP_NAME, f"Question(s) {self._qlist(inner)} are left blank on "
                    f"the master sheet.\n\nLeave them out of the exam?\n\n"
                    f"Yes - nobody gets a mark for them, nobody loses one.\n"
                    f"No - stop, so the master sheet can be filled in."):
                self._set_key_status("Answer key not used.", BAD)
                return
            key.dropped = inner
            if inner:
                self._log(f"Left out of the exam (blank on the master sheet): "
                          f"question(s) {self._qlist(inner)}", "warn")
        if self._accept_key(key, f"{Path(path).name} (alignment "
                                 f"{info.get('confidence', 0.0):.0%})"):
            if not self.out_dir.get():
                self.out_dir.set(str(out))

    def _load_key(self):
        path = filedialog.askopenfilename(
            title="Load a saved answer key",
            filetypes=[("Saved key", "*.json"), ("All files", "*.*")])
        if not path:
            return
        try:
            key = AnswerKey.load(Path(path))
        except Exception as e:
            messagebox.showerror(APP_NAME, f"Could not load the key:\n\n{e}")
            return
        if key.missing:
            messagebox.showerror(APP_NAME, "This saved key has questions with no "
                                 "answer: " + ", ".join(map(str, key.missing[:20])))
            return
        self._accept_key(key, Path(path).name)

    # ---------------------------------------------------- step 3: scans
    def _pick_folder(self):
        d = filedialog.askdirectory(title="Folder containing the scanned sheets")
        if d:
            self.scan_dir.set(d)
            self._probe()

    def _pick_pdf(self):
        f = filedialog.askopenfilename(title="Multi-page PDF from the scanner",
                                       filetypes=[("PDF", "*.pdf")])
        if f:
            self.scan_dir.set(f)
            self._probe()

    def _pick_out(self):
        d = filedialog.askdirectory(title="Where should results be written?")
        if d:
            self.out_dir.set(d)

    def _probe(self):
        src = Path(self.scan_dir.get())
        try:
            kind, n, desc = probe_source(src, self.cfg)
        except Exception as e:
            self.scan_status.set(f"Could not read: {e}")
            return
        self.scan_status.set(desc)
        self._log(f"Scans: {desc}")
        if not self.out_dir.get():
            base = src if src.is_dir() else src.parent
            self.out_dir.set(str(base / "omr_output"))

    # ----------------------------------------------------- step 4: run
    def _start(self):
        if self.key is None:
            messagebox.showwarning(APP_NAME, "Load the answer key first (step 2).")
            return
        if not self.scan_dir.get():
            messagebox.showwarning(APP_NAME, "Choose the folder of scanned sheets (step 3).")
            return
        src = Path(self.scan_dir.get())
        if not src.exists():
            messagebox.showerror(APP_NAME, f"Not found:\n{src}")
            return
        cols = next(c for k, _, c in REPORTS if k == self.report_kind.get())
        if "name" in cols and not (self.roster and self.roster.has_names):
            # Names can only come from a list; without one the report is
            # simply roll number and marks.
            cols = ("id", "marks")
            self.report_kind.set("id")
            self._log("No student list with names - the report will show "
                      "Roll No. and Marks.", "info")
        out = Path(self.out_dir.get() or (src if src.is_dir() else src.parent) / "omr_output")
        resume = False
        existing = out / "final_results.csv"
        if existing.exists():
            try:
                with existing.open(encoding="utf-8-sig") as f:
                    n_old = max(0, sum(1 for _ in f) - 1)
            except OSError:
                n_old = 0
            ans = messagebox.askyesnocancel(
                APP_NAME, f"This results folder already has a report "
                f"({n_old} sheet(s)):\n{out}\n\n"
                "Yes - ADD these sheets to it. Sheets already marked are "
                "skipped, so you can continue a run that stopped, or add "
                "another folder.\n\n"
                "No - start a NEW report. The old one is moved into a backup "
                "folder inside it.")
            if ans is None:
                return
            if ans:
                resume = True
            else:
                try:
                    self._backup_old_report(out)
                except OSError as e:
                    messagebox.showerror(APP_NAME, f"Could not move the old report "
                                         f"aside:\n\n{e}")
                    return
        try:
            out.mkdir(parents=True, exist_ok=True)
            self.key.save(out / "answer_key.json")
        except OSError as e:
            messagebox.showerror(APP_NAME, f"Cannot write to the results folder:\n{out}\n\n{e}")
            return
        # The next folder goes into the same report unless changed.
        self.out_dir.set(str(out))

        for i in self.tree.get_children():
            self.tree.delete(i)
        for lbl in self.count_lbls.values():
            lbl.configure(text="0")
        self.cancel_flag.clear()
        self.start_btn.configure(state="disabled")
        self.cancel_btn.configure(state="normal")
        self.excel_btn.configure(state="disabled")
        self.folder_btn.configure(state="disabled")
        self.pbar.configure(value=0)
        self.cfg.save_annotated = self.save_annotated.get()
        self._log(f"Starting -> {out}")

        # Tkinter variables may only be touched from the main thread, so
        # snapshot everything the worker needs before handing off.
        args = (src, out, resume, self.roster, cols)
        self.worker = threading.Thread(target=self._run_batch, args=args, daemon=True)
        self.worker.start()

    def _run_batch(self, src: Path, out: Path, resume: bool,
                   roster: Roster | None, cols: tuple[str, ...]):
        try:
            self.queue.put(("log", "Calibrating bubble baselines from a sample "
                                   "of the batch...", "info"))
            ref = calibrate_reference(src, self.tpl, self.cfg)
            if ref is None:
                self.queue.put(("log", "Baseline calibration unavailable - "
                                       "continuing without it (more sheets may "
                                       "be flagged).", "warn"))
            else:
                self.queue.put(("log", f"Baselines learned from {ref.n_sheets} "
                                       f"sheets.", "ok"))
            outcome = process_batch(
                src, self.key, self.tpl, self.cfg, out,
                progress_cb=lambda p: self.queue.put(("progress", p)),
                cancel_cb=self.cancel_flag.is_set,
                resume=resume, roster=roster, ref=ref, auto_calibrate=False,
                report_columns=cols,
            )
            self.queue.put(("done", outcome))
        except Exception as e:
            self.queue.put(("error", f"{e}\n\n{traceback.format_exc(limit=4)}"))

    @staticmethod
    def _backup_old_report(out: Path) -> Path:
        """Move a previous report's files into out/old_report_<time>/."""
        import shutil
        from datetime import datetime
        dest = out / f"old_report_{datetime.now():%Y-%m-%d_%H%M%S}"
        dest.mkdir(parents=True)
        for name in ("final_results.csv", "final_results.xlsx",
                     "final_results_locked.xlsx", "needs_manual_review.csv",
                     "copies_counted_once.csv", "bubble_baseline.npz",
                     "answer_key.json", "annotated_scans", "name_strips"):
            src = out / name
            if src.exists():
                shutil.move(str(src), str(dest / name))
        return dest

    def _cancel(self):
        self.cancel_flag.set()
        self._log("Cancelling after the current sheet...", "warn")

    # ------------------------------------------------------------- events
    def _drain_queue(self):
        try:
            while True:
                item = self.queue.get_nowait()
                kind = item[0]
                if kind == "progress":
                    self._on_progress(item[1])
                elif kind == "log":
                    self._log(item[1], item[2] if len(item) > 2 else "info")
                elif kind == "done":
                    self._on_done(item[1])
                elif kind == "error":
                    self._on_error(item[1])
        except queue.Empty:
            pass
        self.after(80, self._drain_queue)

    def _on_progress(self, p):
        if p.total:
            self.pbar.configure(value=100.0 * p.index / p.total)
        eta = f"{int(p.eta // 60)}m {int(p.eta % 60)}s" if p.eta > 0 else "--"
        self.progress_text.set(
            f"{p.index} / {p.total or '?'}   ·   {p.file_name}   ·   ETA {eta}")
        tag = "ok"
        if p.status in ("REGISTRATION_FAILED", "ERROR"):
            tag = "bad"
        elif p.status not in ("OK", "BLANK_PAGE_SKIPPED"):
            tag = "review"
        self.tree.insert("", "end", tags=(tag,), values=(
            p.symbol or "-", p.name or "-", f"{p.marks:g}", p.status, p.file_name))
        self.tree.yview_moveto(1.0)
        for key, statuses in (("Scored", ("OK",)),
                              ("Check", ("NEEDS_REVIEW", "ROLL_UNREAD")),
                              ("Failed", ("REGISTRATION_FAILED", "ERROR"))):
            if p.status in statuses:
                cur = int(self.count_lbls[key]["text"])
                self.count_lbls[key].configure(text=str(cur + 1))

    def _on_done(self, outcome):
        self.outcome = outcome
        self.start_btn.configure(state="normal")
        self.cancel_btn.configure(state="disabled")
        self.pbar.configure(value=100)
        # The live counters can be stale: the end-of-run checks against the
        # list move some sheets into review. Show the final numbers.
        self.count_lbls["Scored"].configure(text=str(outcome.ok))
        self.count_lbls["Check"].configure(text=str(outcome.review))
        self.count_lbls["Failed"].configure(text=str(outcome.failed))
        mins = outcome.seconds / 60.0
        self.progress_text.set(
            f"Finished {outcome.processed} sheet(s) in {mins:.1f} min"
            + (" (cancelled)" if outcome.cancelled else ""))
        self._log(f"Done. scored={outcome.ok}  to check={outcome.review}  "
                  f"failed={outcome.failed}  blank={outcome.skipped}  "
                  f"resumed={outcome.resumed}", "ok")
        if self.roster:
            self._log(f"Sheets matched to the student list: {outcome.named}"
                      + (f"  ({outcome.unnamed} NOT on the list - see Needs Review)"
                         if outcome.unnamed else ""),
                      "warn" if outcome.unnamed else "ok")
            if outcome.absent:
                self._log(f"{outcome.absent} student(s) on the list have no "
                          f"scanned sheet - see the 'No Sheet Scanned' tab.", "warn")
        if outcome.copies:
            self._log(f"{len(outcome.copies)} sheet(s) were copies of another scan "
                      f"and were counted once - see the 'Copies' tab.", "info")
        if outcome.duplicates:
            self._log(f"{len(outcome.duplicates)} number(s) appear on more than one "
                      f"sheet - see the Duplicates tab.", "warn")
        for w in getattr(outcome, "warnings", []):
            self._log(w, "err")
        if outcome.excel_path:
            self._log(f"Report written: {outcome.excel_path}", "ok")
            self.excel_btn.configure(state="normal")
        self.folder_btn.configure(state="normal")

        msg = (f"Scored cleanly:        {outcome.ok}\n"
               f"Need checking by hand: {outcome.review}\n"
               f"Could not be read:     {outcome.failed}\n"
               f"Blank pages skipped:   {outcome.skipped}\n"
               f"Already scored:        {outcome.resumed}\n\n"
               f"Time: {mins:.1f} minutes")
        if self.roster:
            msg += f"\n\nMatched to the student list: {outcome.named}"
            if outcome.unnamed:
                msg += f"\nNOT on the list: {outcome.unnamed}"
            if outcome.absent:
                msg += f"\nOn the list, no sheet: {outcome.absent}"
        if outcome.duplicates:
            msg += f"\n\nSame number on several sheets: {len(outcome.duplicates)}"
        for w in getattr(outcome, "warnings", []):
            msg += f"\n\nWARNING: {w}"
        if outcome.review or outcome.failed or outcome.duplicates or outcome.unnamed:
            msg += ("\n\nBefore publishing: open the report's 'Needs Review' tab and "
                    "check those sheets against the marked-up images.")
        messagebox.showinfo(APP_NAME, msg)

    def _on_error(self, text: str):
        self.start_btn.configure(state="normal")
        self.cancel_btn.configure(state="disabled")
        self._log(text, "err")
        messagebox.showerror(APP_NAME, f"Marking stopped:\n\n{text}")

    # ------------------------------------------------------------ dialogs
    def _open_excel(self):
        if self.outcome and self.outcome.excel_path:
            open_path(self.outcome.excel_path)

    def _open_out(self):
        if self.out_dir.get():
            open_path(Path(self.out_dir.get()))

    def _show_rules(self):
        w = tk.Toplevel(self)
        w.title("Marking rules")
        w.geometry("640x500")
        w.configure(bg=CARD)
        tk.Label(w, text="How a sheet is marked", bg=CARD, fg=INK,
                 font=ui_font(13, True)).pack(anchor="w", padx=18, pady=(16, 2))
        tk.Label(w, text="These rules decide every mark. Nothing else in the "
                         "program makes that decision.",
                 bg=CARD, fg=MUTED, font=ui_font(9), wraplength=580,
                 justify="left").pack(anchor="w", padx=18, pady=(0, 10))
        frame = tk.Frame(w, bg=CARD)
        frame.pack(fill="both", expand=True, padx=18, pady=(0, 16))
        txt = tk.Text(frame, font=ui_font(9), bg="#f3f9f5", fg=INK, relief="flat",
                      wrap="word", bd=10)
        sb = ttk.Scrollbar(frame, orient="vertical", command=txt.yview)
        txt.configure(yscrollcommand=sb.set)
        for rid, desc in rule_summary():
            txt.insert("end", f"{rid}   ", "id")
            txt.insert("end", f"{desc}\n\n")
        txt.tag_configure("id", font=ui_font(9, True), foreground=PRIMARY)
        txt.configure(state="disabled")
        txt.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

    def _show_settings(self):
        w = tk.Toplevel(self)
        w.title("Settings")
        w.geometry("480x430")
        w.configure(bg=CARD)
        tk.Label(w, text="Marking", bg=CARD, fg=INK,
                 font=ui_font(12, True)).pack(anchor="w", padx=18, pady=(16, 8))
        fields = [
            ("Marks per correct answer", "marks_correct"),
            ("Marks per wrong answer (e.g. -0.25)", "marks_incorrect"),
            ("Filled (bubble counts as marked)", "filled_threshold"),
            ("Decisive (more than half filled)", "decisive_threshold"),
            ("Blank (below this = unmarked)", "blank_threshold"),
            ("Minimum margin over runner-up", "min_margin"),
            ("Minimum alignment confidence", "min_registration_score"),
        ]
        entries = {}
        for label, attr in fields:
            row = tk.Frame(w, bg=CARD)
            row.pack(fill="x", padx=18, pady=3)
            tk.Label(row, text=label, bg=CARD, fg=INK, font=ui_font(9),
                     anchor="w", width=36).pack(side="left")
            v = tk.StringVar(value=str(getattr(self.cfg, attr)))
            tk.Entry(row, textvariable=v, font=ui_font(9), width=8, relief="flat",
                     bg=SOFT, bd=5).pack(side="left")
            entries[attr] = v

        tk.Label(w, text="Scanner", bg=CARD, fg=INK,
                 font=ui_font(12, True)).pack(anchor="w", padx=18, pady=(14, 6))
        prow = tk.Frame(w, bg=CARD)
        prow.pack(fill="x", padx=18)
        tk.Label(prow, text="Poppler path (Windows PDF only)", bg=CARD, fg=INK,
                 font=ui_font(9), anchor="w", width=36).pack(side="left")
        pv = tk.StringVar(value=self.cfg.poppler_path or "")
        tk.Entry(prow, textvariable=pv, font=ui_font(9), width=8, relief="flat",
                 bg=SOFT, bd=5).pack(side="left", fill="x", expand=True)

        def apply():
            try:
                vals = {attr: float(var.get()) for attr, var in entries.items()}
            except ValueError as e:
                messagebox.showerror(APP_NAME, f"Invalid number: {e}")
                return
            for attr, val in vals.items():
                setattr(self.cfg, attr, val)
            self.cfg.poppler_path = pv.get().strip() or None
            self._log(f"Settings updated: +{self.cfg.marks_correct:g} per correct, "
                      f"{self.cfg.marks_incorrect:g} per wrong answer.", "ok")
            w.destroy()

        br = tk.Frame(w, bg=CARD)
        br.pack(fill="x", padx=18, pady=18)
        self._button(br, "Apply", apply, primary=True).pack(side="right")
        self._button(br, "Cancel", w.destroy).pack(side="right", padx=8)


def main():
    app = OMRApp()
    app.mainloop()


if __name__ == "__main__":
    main()
