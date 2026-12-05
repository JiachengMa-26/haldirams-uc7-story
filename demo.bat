@echo off
rem Demo menu. start_demo.bat opens this for you.
cd /d "%~dp0"
if not defined PY set "PY=python"
:menu
echo.
echo  ============ Haldiram's UC7 demo ============
echo   1  Phone on the floor, Zone 3      (R4, instant)
echo   2  Wrong apron colour, Zone 3      (R2, about 5 s)
echo   3  Zone 1 empty                    (R3, about 3 s)
echo   4  Zone 2 below plan               (R1, about 15 s)
echo   5  Bathroom dip, Zone 1            (no alert: grace window)
echo   6  Same phone alert 3 times        (1 alert, rest suppressed)
echo   7  Send the hourly digest now
echo   H  Load a sample week of Zone 2 history  (for tips and the weekly review)
echo   R  Send the weekly review to the plant manager  (learning loop)
echo   S  Send waiting summaries now      (alerts held by a supervisor's freq setting)
echo   8  Open metrics in the browser
echo   9  Open incident log in the browser
echo   0  Exit
echo  ============================================
echo  Reply on WhatsApp: 1 Working on it, 2 Resolved, 3 False alert, 4 Pause alerts 30 min, 5 Translate
echo  Also: tips = what worked before, note ^<text^> = save what you did, or write in your own words (AI on).
echo  Leaders: review, then right ^<numbers^> or wrong ^<numbers^>. Plant manager: approve T1 or reject T1.
echo  Demo mode: no reply within 10 s escalates to the shift in charge, 20 s to the plant manager.
echo  To fire the same alert again: reply 2 (Resolved) first, then wait 30 s (cooldown).
echo  On WhatsApp: freq daily = hold R1/R2 for a summary, freq instant = back to normal, help = all commands.
set "c="
set /p c=Choose:
if "%c%"=="1" "%PY%" simulator\simulate.py --scenario r4 --speed 60
if "%c%"=="2" "%PY%" simulator\simulate.py --scenario r2 --speed 60
if "%c%"=="3" "%PY%" simulator\simulate.py --scenario r3 --speed 60
if "%c%"=="4" "%PY%" simulator\simulate.py --scenario r1 --speed 60
if "%c%"=="5" "%PY%" simulator\simulate.py --scenario bathroom --speed 60
if "%c%"=="6" "%PY%" simulator\simulate.py --scenario spam --speed 60
if "%c%"=="7" "%PY%" -c "import httpx; print(httpx.post('http://127.0.0.1:8000/dev/digest', timeout=30).json())"
if /i "%c%"=="H" "%PY%" -c "import httpx; print(httpx.post('http://127.0.0.1:8000/dev/history', timeout=30).json())"
if /i "%c%"=="R" "%PY%" -c "import httpx; print(httpx.post('http://127.0.0.1:8000/dev/review', timeout=60).json())"
if /i "%c%"=="S" "%PY%" -c "import httpx; print(httpx.post('http://127.0.0.1:8000/dev/summary', timeout=60).json())"
if "%c%"=="8" start "" http://127.0.0.1:8000/metrics
if "%c%"=="9" start "" http://127.0.0.1:8000/incidents
if "%c%"=="0" exit /b 0
goto menu
