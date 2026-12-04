"""Single entry point for the frozen executable.

Run with no arguments -> the graphical app.
Run with arguments    -> the command line (``KISTOMR.exe rules``, etc).
"""
from __future__ import annotations

import multiprocessing
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def main() -> int:
    # Required or a frozen Windows build re-launches itself in worker processes.
    multiprocessing.freeze_support()
    # The Windows .exe is built without a console window, so there is no
    # stdout/stderr; printing would crash the command-line mode.
    import os
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w")

    if len(sys.argv) > 1:
        from cli import main as cli_main
        return cli_main()

    from gui import main as gui_main
    gui_main()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
