@echo off
REM ============================================================
REM   KISTOMR  -  build KISTOMR.exe
REM
REM   Run this ONCE on a Windows PC that has Python installed.
REM   The .exe it produces is self-contained: copy it to any
REM   other Windows machine and it runs with nothing installed.
REM ============================================================
setlocal
cd /d "%~dp0"
title Building KISTOMR.exe

where py >nul 2>&1
if errorlevel 1 (
    echo.
    echo   Python was not found.
    echo.
    echo   Install Python 3.11 or newer from https://www.python.org/downloads/
    echo   and TICK THE BOX "Add Python to PATH" during setup.
    echo   Then run this file again.
    echo.
    pause
    exit /b 1
)

if not exist omrscanner.spec (
    echo.
    echo   omrscanner.spec is missing - this file must stay in the
    echo   folder it was unzipped into. Do not move it on its own.
    echo.
    pause
    exit /b 1
)

echo.
echo   [1/3] Creating a build environment...
if not exist .venv py -3 -m venv .venv
if errorlevel 1 goto fail
call .venv\Scripts\activate.bat

echo   [2/3] Downloading dependencies (needs internet, a few minutes)...
python -m pip install --upgrade pip --quiet
pip install -r requirements.txt
if errorlevel 1 goto fail

echo   [3/3] Building the executable (a few more minutes)...
pyinstaller omrscanner.spec --noconfirm --clean
if errorlevel 1 goto fail

if not exist dist\KISTOMR.exe goto fail

echo.
echo   ============================================================
echo    DONE.  Your program is:   dist\KISTOMR.exe
echo.
echo    Copy that ONE file anywhere you like - nothing else
echo    needs installing on the PC that runs it.
echo.
echo    Double-click it to open the app.
echo   ============================================================
echo.
pause
exit /b 0

:fail
echo.
echo   ============================================================
echo    BUILD FAILED - read the red text above.
echo.
echo    Most common cause: no internet while downloading packages.
echo    Fix that and run this file again.
echo   ============================================================
echo.
pause
exit /b 1
