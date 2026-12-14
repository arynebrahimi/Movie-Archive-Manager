@echo off
setlocal
cd /d "%~dp0"
title Movie Archive Manager

echo ==================================================
echo             MOVIE ARCHIVE MANAGER v2.2.0
echo       AI-assisted movie archive organization
echo ==================================================
echo.

where py >nul 2>nul
if not errorlevel 1 (
    set "PYTHON_CMD=py -3"
) else (
    where python >nul 2>nul
    if errorlevel 1 (
        echo Python 3.10 or newer was not found.
        echo Install it from https://www.python.org/downloads/windows/
        echo Make sure Python and Tcl/Tk are included.
        pause
        exit /b 1
    )
    set "PYTHON_CMD=python"
)

echo Checking Python version...
%PYTHON_CMD% -c "import sys; print(sys.version); sys.exit(0 if sys.version_info >= (3,10) else 1)"
if errorlevel 1 (
    echo Python 3.10 or newer is required.
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo Creating an isolated virtual environment...
    %PYTHON_CMD% -m venv .venv
    if errorlevel 1 (
        echo Could not create the virtual environment.
        pause
        exit /b 1
    )
)

echo Installing/checking required packages...
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.txt
if errorlevel 1 (
    echo.
    echo Package installation failed. Check your internet connection.
    pause
    exit /b 1
)

echo.
echo Starting Movie Archive Manager...
".venv\Scripts\python.exe" app.py
if errorlevel 1 (
    echo.
    echo The application exited with an error.
    pause
)
endlocal
