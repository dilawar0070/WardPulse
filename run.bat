@echo off
REM WardPulse AI - one-click start on Windows
cd /d "%~dp0"

REM 1) Reuse the old WardPulse venv if it exists (it already has most packages)
set "PY="
if exist "%~dp0venv\Scripts\python.exe" set "PY=%~dp0venv\Scripts\python.exe"
if not defined PY if exist "%USERPROFILE%\wardpulse-ai\venv\Scripts\python.exe" set "PY=%USERPROFILE%\wardpulse-ai\venv\Scripts\python.exe"

REM 2) Otherwise create a new venv (can take 1-3 minutes on Windows, please wait)
if not defined PY (
  echo [1/3] Creating virtual environment... this can take a few minutes, please wait.
  python -m venv venv || (echo Python not found. Install Python 3.10+ from python.org & pause & exit /b 1)
  set "PY=%~dp0venv\Scripts\python.exe"
)

echo Using Python: %PY%
echo [2/3] Installing / checking packages...
"%PY%" -m pip install --disable-pip-version-check -r requirements.txt
echo [3/3] Starting WardPulse AI...
"%PY%" app.py
pause
