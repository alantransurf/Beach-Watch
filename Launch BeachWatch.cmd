@echo off
setlocal
set "demo=%~dp0beachwatch_demo.py"

py -3 -c "import tkinter, sqlite3" >nul 2>&1
if not errorlevel 1 (
    py -3 "%demo%" %*
    goto :finished
)

python -c "import tkinter, sqlite3" >nul 2>&1
if not errorlevel 1 (
    python "%demo%" %*
    goto :finished
)

set "runtime=%USERPROFILE%\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe"
if exist "%runtime%" (
    "%runtime%" "%demo%" %*
    goto :finished
)

echo BeachWatch requires Python 3 with Tkinter.
pause
exit /b 1

:finished
if not errorlevel 1 exit /b 0
echo BeachWatch stopped with an error. See the output above.
pause
exit /b 1
