# PyInstaller spec - builds a single self-contained executable.
#
#   pyinstaller omrscanner.spec --noconfirm
#
# On Windows this produces dist/KISTOMR.exe, which runs on a machine with
# no Python and no other software installed. PDFs work too, because PyMuPDF is
# a self-contained wheel and gets bundled - no Poppler needed.

import os
import sys

block_cipher = None

hidden = [
    "omr", "omr.annotate", "omr.config", "omr.keys", "omr.loader",
    "omr.pipeline", "omr.preprocess", "omr.reference", "omr.register",
    "omr.report", "omr.roster", "omr.rules", "omr.score", "omr.template",
    "omr.validate", "omr.charnet", "omr.handwriting", "omr.namematch",
    "omr.candidates", "omr.sheets",
    "cli", "gui",
    "openpyxl", "openpyxl.styles", "openpyxl.utils",
    "xlrd",                       # old-style .xls student lists
    # reading an .xlsx roster, and embedding the name crops in the workbook
    "openpyxl.reader.excel", "openpyxl.drawing.image", "PIL", "PIL.Image",
    "pymupdf", "fitz",
    "tkinter", "tkinter.filedialog", "tkinter.messagebox", "tkinter.ttk",
]

# Trim the wheels that pull in large unused stacks.
excludes = [
    "matplotlib", "scipy", "pandas", "IPython", "jupyter", "notebook",
    "PyQt5", "PyQt6", "PySide2", "PySide6", "torch", "tensorflow",
    "sphinx", "pytest", "setuptools._distutils",
]

# Data files shipped inside the .exe. Each is listed only if it is actually
# present, because PyInstaller aborts the whole build on a missing data file
# and both of these are optional to a working program.
datas = [("assets/kist_logo.png", "assets"), ("assets/kist_icon.png", "assets")]

# No candidate list is bundled: KISTOMR is general, and every exam brings
# its own student list (an Excel file chosen in step 1). Shipping one exam's
# list would put that exam's names on another exam's roll numbers.

# The handwriting classifier's weights. Without these the .exe still runs -
# omr.charnet treats missing weights as "no transcription" - but the name
# written on the sheet stops being read, so the Name Verification tab falls
# back to the cropped images alone.
if os.path.exists("omr/data/charnet.npz"):
    datas.append(("omr/data/charnet.npz", "omr/data"))
else:
    print("NOTE: omr/data/charnet.npz missing - building without handwriting "
          "transcription. Names still come from the candidate list.")

a = Analysis(
    ["main.py"],
    pathex=["."],
    binaries=[],
    datas=datas,
    hiddenimports=hidden,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name="KISTOMR",
    icon="assets/kist.ico",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    runtime_tmpdir=None,
    # console=False hides the terminal window behind the GUI on Windows.
    # The CLI still works: run it from cmd and output goes to that console.
    console=(sys.platform != "win32"),
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
