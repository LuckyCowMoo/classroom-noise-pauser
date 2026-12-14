@echo off
setlocal EnableDelayedExpansion
cd /d "%~dp0"

set "PYTHON_EXE="

:: 1. Check if Python is already available (avoiding Windows Store stub)
python -c "import sys" >nul 2>&1
if not errorlevel 1 (
    for /f "delims=" %%P in ('python -c "import sys; print(sys.executable)"') do set "PYTHON_EXE=%%P"
    goto :check_deps
)

py -3 -c "import sys" >nul 2>&1
if not errorlevel 1 (
    for /f "delims=" %%P in ('py -3 -c "import sys; print(sys.executable)"') do set "PYTHON_EXE=%%P"
    goto :check_deps
)

:: 2. Python not found — try installing via winget
echo Python was not found on this PC.
where winget >nul 2>&1
if errorlevel 1 (
    echo.
    echo Automatic install requires winget, which is not available on this PC.
    echo Please install Python 3.11+ from https://www.python.org/downloads/
    echo ^(make sure to check "Add python.exe to PATH" during installation^).
    pause
    exit /b 1
)

echo Installing Python 3.11 via winget...
winget install -e --id Python.Python.3.11 --accept-package-agreements --accept-source-agreements
if errorlevel 1 (
    echo.
    echo Python installation failed. Please install Python 3.11+ manually from https://www.python.org/downloads/
    pause
    exit /b 1
)

:: Locate the newly installed Python (current cmd PATH isn't refreshed yet)
if exist "%LocalAppData%\Programs\Python\Python311\python.exe" (
    set "PYTHON_EXE=%LocalAppData%\Programs\Python\Python311\python.exe"
) else if exist "%ProgramFiles%\Python311\python.exe" (
    set "PYTHON_EXE=%ProgramFiles%\Python311\python.exe"
) else (
    py -3 -c "import sys" >nul 2>&1
    if not errorlevel 1 (
        for /f "delims=" %%P in ('py -3 -c "import sys; print(sys.executable)"') do set "PYTHON_EXE=%%P"
    )
)

if not defined PYTHON_EXE (
    echo.
    echo Python was installed, but could not be located in this window.
    echo Please close this window and double-click run.bat again.
    pause
    exit /b 1
)

:check_deps
:: 3. Install required Python packages if any are missing
"%PYTHON_EXE%" -c "import sounddevice, numpy, scipy, pyaudiowpatch, winrt.windows.media.control" >nul 2>&1
if errorlevel 1 (
    echo Installing required Python packages...
    "%PYTHON_EXE%" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo.
        echo Failed to install dependencies from requirements.txt.
        pause
        exit /b 1
    )
)

:: 4. Launch the app
"%PYTHON_EXE%" noise_pauser.py
if errorlevel 1 pause
