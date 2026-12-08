@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
"%~dp0启动本版本.bat" --sandbox
