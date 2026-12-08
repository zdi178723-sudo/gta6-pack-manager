@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
pushd "%~dp0" || exit /b 1
set "release="
for /f "delims=" %%V in ('powershell.exe -NoProfile -NonInteractive -Command "$v = [IO.File]::ReadAllText('current_version.txt').Trim(); if ($v -cmatch '^v[0-9]+\.[0-9]+\.[0-9]+$') { [Console]::WriteLine($v) }" 2^>nul') do set "release=%%V"
popd
if not defined release (
    echo current_version.txt 中没有有效的版本号。请填写类似 v1.0.0 的版本号。
    pause
    exit /b 1
)
if not exist "%~dp0versions\%release%\启动本版本.bat" (
    echo 找不到版本 %release% 的启动脚本，请检查 versions 目录。
    pause
    exit /b 1
)
"%~dp0versions\%release%\启动本版本.bat"
