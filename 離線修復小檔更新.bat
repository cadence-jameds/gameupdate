@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
echo Close all RO Classic game and launcher windows.
echo Drag the original extracted game folder here, or type its full path.
set /p "GAME=Game folder: "
set "GAME=%GAME:"=%"
if not defined GAME goto bad
if not exist "%GAME%\game\version.json" goto bad
where py >nul 2>nul
if not errorlevel 1 (
  py -3 -B "%~dp0updater.py" --game "%GAME%" --local "%~dp0."
  goto done
)
where python >nul 2>nul
if not errorlevel 1 (
  python -B "%~dp0updater.py" --game "%GAME%" --local "%~dp0."
  goto done
)
echo Python 3 is required.
goto done
:bad
echo Invalid game folder. No files changed.
:done
pause
