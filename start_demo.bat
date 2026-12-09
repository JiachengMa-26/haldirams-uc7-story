@echo off
rem ============================================================
rem  Haldiram's UC7 WhatsApp Floor Alerts: one click showcase
rem  Opens 3 windows: alert service, ngrok tunnel, demo menu.
rem  Close the windows (or press Ctrl+C in them) to stop.
rem ============================================================
setlocal
cd /d "%~dp0"

rem ---- find the python.exe of the conda environment "wa" ----------
set "PY="
rem install.bat puts a private environment in .venv; a conda env named "wa" also works
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"
for %%P in ("%USERPROFILE%\miniconda3\envs\wa" "%USERPROFILE%\.conda\envs\wa" "%USERPROFILE%\anaconda3\envs\wa" "%LOCALAPPDATA%\miniconda3\envs\wa" "%LOCALAPPDATA%\anaconda3\envs\wa" "%ProgramData%\miniconda3\envs\wa" "%ProgramData%\anaconda3\envs\wa") do (
  if not defined PY if exist "%%~P\python.exe" set "PY=%%~P\python.exe"
)
if not defined PY (
  echo Python environment not found. Double click install.bat first.
  pause
  exit /b 1
)
"%PY%" -c "import httpx, uvicorn, fastapi" 2>nul
if errorlevel 1 (
  echo Packages are missing in %PY%
  echo Run:  "%PY%" -m pip install -r requirements.txt
  pause
  exit /b 1
)
echo Using %PY%

rem ---- archive the previous run so old incidents do not block new alerts ----
powershell -NoProfile -Command "if (Test-Path 'alerts.db') { New-Item -ItemType Directory -Force 'runs' | Out-Null; Move-Item 'alerts.db' ('runs/alerts-' + (Get-Date -Format 'yyyyMMdd-HHmmss') + '.db') }"

echo.
echo  Reminder: the Twilio Sandbox drops your phone 3 days after joining.
echo  If it has been more than 3 days, send   join hard-pretty   to +1 415 523 8886 on WhatsApp first.
echo.

rem Fast demo mode: one configured minute lasts one second. The windows below inherit PY and TIME_SCALE.
set "TIME_SCALE=60"
rem Times shown in WhatsApp start at 3:15 PM (inside Shift 2) at the first event, not the real time in India.
if not defined DEMO_START_TIME set "DEMO_START_TIME=15:15"

rem Free-text replies and guardrails run on the scripted demo reader: no API key needed.
rem To use a real model instead, put NLU_PROVIDER=anthropic and ANTHROPIC_API_KEY in .env.
set "NLUP="
if exist ".env" for /f "usebackq tokens=1,* delims==" %%A in (".env") do if /i "%%A"=="NLU_PROVIDER" set "NLUP=%%B"
if /i not "%NLUP%"=="anthropic" set "NLU_PROVIDER=demo"

rem ---- 1. alert service ----
start "1 Alert service" cmd /k ""%PY%" -m uvicorn app.main:app --port 8000"
timeout /t 6 /nobreak >nul

rem ---- 2. public https door for Twilio replies ----
set "NGROK=ngrok"
if exist "%~dp0tools\ngrok.exe" set "NGROK=%~dp0tools\ngrok.exe"
set "PUBURL="
if exist ".env" for /f "usebackq tokens=1,* delims==" %%A in (".env") do if /i "%%A"=="PUBLIC_BASE_URL" set "PUBURL=%%B"
if not defined PUBURL set "PUBURL=https://your-dev-domain.ngrok-free.dev"
start "2 ngrok" cmd /k ""%NGROK%" http 8000 --url %PUBURL%"
timeout /t 6 /nobreak >nul

rem ---- 3. demo menu ----
start "3 Demo menu" cmd /k demo.bat
endlocal
