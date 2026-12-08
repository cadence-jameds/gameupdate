@echo off
setlocal
cd /d "%~dp0"
if not exist "..\..\game\version.json" (
  echo Move the tools folder into the RO Classic game folder first.
  pause
  exit /b 1
)
echo Close RO Classic and both launcher windows before updating.
echo This will keep your browser saves and game ports.
choice /C YN /N /M "Continue? [Y/N] "
if errorlevel 2 exit /b 0
where py >nul 2>nul
if errorlevel 1 goto python
py -3 "%~dp0updater.py" %*
goto done
:python
python "%~dp0updater.py" %*
:done
set "rc=%errorlevel%"
pause
exit /b %rc%
