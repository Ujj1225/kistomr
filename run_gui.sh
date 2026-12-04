#!/usr/bin/env bash
# Launch the KISTOMR interface on Linux.
# .venv314 is the Python 3.14 environment (has Tk); .venv is the older 3.13 one.
cd "$(dirname "$0")"
if [ -d .venv314 ]; then source .venv314/bin/activate
elif [ -d .venv ]; then source .venv/bin/activate; fi
exec python gui.py "$@"
