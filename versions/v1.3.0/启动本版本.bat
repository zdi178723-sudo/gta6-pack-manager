@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
for %%V in ("%~dp0.") do set "release=%%~nxV"
set "mode="
if /i "%~1"=="--sandbox" set "mode=--sandbox"
if exist "%~dp0dist\GTA6转译包管理器_%release%.exe" (
    start "" /d "%~dp0." "%~dp0dist\GTA6转译包管理器_%release%.exe" %mode%
    exit /b
)
python -B -c "import sys, tkinter; sys.exit(sys.version_info < (3,12))" >nul 2>nul
if not errorlevel 1 (
    where pythonw.exe >nul 2>nul
    if not errorlevel 1 (
        start "" /d "%~dp0." pythonw.exe -B "%~dp0src\main.py" %mode%
        exit /b
    )
)
py -3 -B -c "import sys, tkinter; sys.exit(sys.version_info < (3,12))" >nul 2>nul
if not errorlevel 1 (
    start "" /d "%~dp0." pyw.exe -3 -B "%~dp0src\main.py" %mode%
    exit /b
)
echo 找不到带 Tk 的 Python 3.12 或更高版本。请安装 Python 或使用打包好的 EXE。
pause
exit /b 1
