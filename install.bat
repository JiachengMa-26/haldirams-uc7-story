@echo off
rem ============================================================
rem  Haldiram's UC7 WhatsApp Floor Alerts: one time installer
rem  Needs only Python 3.10 or newer. Installs everything else
rem  into this folder: Python packages (.venv) and ngrok (tools).
rem  Then double click start_demo.bat.
rem ============================================================
setlocal EnableExtensions
cd /d "%~dp0"
title UC7 installer

echo.
echo  [1/6] Looking for Python 3.10 or newer...
set "BASEPY="
for %%C in ("py -3" "python") do if not defined BASEPY (
  %%~C -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1 && set "BASEPY=%%~C"
)
if not defined BASEPY (
  echo  Python 3.10 or newer was not found.
  echo  Install it from https://www.python.org/downloads/ and tick "Add python.exe to PATH".
  echo  Then run install.bat again.
  pause
  exit /b 1
)
echo  Using: %BASEPY%

echo.
echo  [2/6] Creating a private Python environment in .venv ...
if not exist ".venv\Scripts\python.exe" (
  %BASEPY% -m venv .venv
)
if not exist ".venv\Scripts\python.exe" (
  echo  Could not create .venv. Take a screenshot of this window.
  pause
  exit /b 1
)
set "PY=%~dp0.venv\Scripts\python.exe"

echo.
echo  [3/6] Installing packages (about a minute)...
"%PY%" -m pip install --upgrade pip --quiet
"%PY%" -m pip install -r requirements.txt --quiet
if errorlevel 1 (
  echo  Package install failed. Check the internet connection and run install.bat again.
  pause
  exit /b 1
)
"%PY%" -m pytest -q
if errorlevel 1 echo  WARNING: some tests failed. The demo may still work; send a screenshot to check.

echo.
echo  [4/6] Getting ngrok...
if not exist "tools\ngrok.exe" (
  powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; [Net.ServicePointManager]::SecurityProtocol='Tls12'; New-Item -ItemType Directory -Force 'tools' | Out-Null; Invoke-WebRequest -UseBasicParsing 'https://bin.equinox.io/c/bNyj1mQVY4c/ngrok-v3-stable-windows-amd64.zip' -OutFile 'tools\ngrok.zip'; Expand-Archive -Force 'tools\ngrok.zip' 'tools'; Remove-Item 'tools\ngrok.zip'"
)
if exist "tools\ngrok.exe" (
  echo  ngrok is ready in the tools folder.
) else (
  echo  Could not download ngrok. Get the Windows zip from https://ngrok.com/download
  echo  and put ngrok.exe into the "tools" folder here, then run install.bat again.
)

echo.
echo  [5/6] ngrok sign in
echo  Your authtoken is at https://dashboard.ngrok.com/get-started/your-authtoken
set "NGTOKEN="
set /p "NGTOKEN=  Paste your ngrok authtoken (or press Enter to skip if already done): "
if defined NGTOKEN if exist "tools\ngrok.exe" "tools\ngrok.exe" config add-authtoken %NGTOKEN%

echo.
echo  [6/6] Your Twilio keys and phone number
set "DOMAIN=your-dev-domain.ngrok-free.dev"
if exist ".env" (
  echo  .env already exists, keeping it.
  goto contacts
)
echo  Twilio Console home page shows the Account SID and Auth Token.
set "SID="
set "TOKEN="
set /p "SID=  Twilio Account SID: "
set /p "TOKEN=  Twilio Auth Token: "
set "NEWDOMAIN="
set /p "NEWDOMAIN=  ngrok domain (press Enter for %DOMAIN%): "
if defined NEWDOMAIN set "DOMAIN=%NEWDOMAIN%"
set "DOMAIN=%DOMAIN:https://=%"
set "DOMAIN=%DOMAIN:/=%"
> ".env" (
  echo WA_PROVIDER=twilio
  echo DRY_RUN=false
  echo TWILIO_ACCOUNT_SID=%SID%
  echo TWILIO_AUTH_TOKEN=%TOKEN%
  echo TWILIO_WHATSAPP_FROM=+14155238886
  echo PUBLIC_BASE_URL=https://%DOMAIN%
  echo FORCE_SHIFT=2
  echo DEMO_START_TIME=15:15
)
echo  Saved .env

:contacts
if exist "config\contacts.yaml" (
  echo  config\contacts.yaml already exists, keeping it.
  goto done
)
set "PHONE="
:askphone
set /p "PHONE=  Your WhatsApp number with country code, e.g. 16461234567: "
if not defined PHONE goto askphone
set "PHONE=%PHONE:+=%"
set "PHONE=%PHONE: =%"
set "PHONE=%PHONE:-=%"
> "config\contacts.yaml" (
  echo # Demo with ONE phone: every role goes to this number.
  echo people:
  echo   jc: { name: "JC", phone: "%PHONE%" }
  echo roles:
  echo   S1: jc
  echo   S2: jc
  echo   S3: jc
  echo   S4: jc
  echo   shift_in_charge: jc
  echo   plant_manager: jc
)
echo  Saved config\contacts.yaml

:done
echo.
echo  ============================================================
echo   Installed. Before the demo:
echo   1. Close ngrok on any other laptop that uses the same domain.
echo   2. If the Sandbox was joined more than 3 days ago, send
echo        join hard-pretty
echo      to +1 415 523 8886 on WhatsApp.
echo   3. Twilio Sandbox settings, "When a message comes in" must be
echo        https://%DOMAIN%/twilio/inbound   (POST)
echo   4. Double click start_demo.bat
echo  ============================================================
pause
endlocal
