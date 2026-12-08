@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
set "rc=1"
python -B -c "import sys, tkinter; sys.exit(sys.version_info < (3,12))" >nul 2>nul
if not errorlevel 1 (
    python -B -X utf8 "%~dp0build.py"
    goto done
)
py -3 -B -c "import sys, tkinter; sys.exit(sys.version_info < (3,12))" >nul 2>nul
if not errorlevel 1 (
    py -3 -B -X utf8 "%~dp0build.py"
    goto done
)
echo 打包需要带 Tk 的 Python 3.12 或更高版本。
pause
exit /b 1
:done
set "rc=%errorlevel%"
pause
exit /b %rc%
