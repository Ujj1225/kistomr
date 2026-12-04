@echo off
REM Launch the KISTOMR interface on Windows.
cd /d "%~dp0"
if exist .venv\Scripts\activate.bat call .venv\Scripts\activate.bat
python gui.py %*
if errorlevel 1 pause
