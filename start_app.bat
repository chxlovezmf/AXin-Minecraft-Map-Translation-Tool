@echo off
setlocal
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Python was not found on PATH.
    echo Install Python or activate the environment used by this project, then try again.
    pause
    exit /b 1
)

python -c "import customtkinter, nbtlib, PIL, numpy, requests" >nul 2>nul
if errorlevel 1 (
    echo Installing project dependencies from requirements.txt...
    python -m pip install --retries 0 --timeout 15 -r "%~dp0requirements.txt"
    if errorlevel 1 (
        echo [ERROR] Dependency installation failed. Check your network and Python environment.
        pause
        exit /b 1
    )
)

python app.py
set "APP_EXIT=%ERRORLEVEL%"
if not "%APP_EXIT%"=="0" (
    echo [ERROR] The application exited with code %APP_EXIT%.
    pause
)
exit /b %APP_EXIT%
