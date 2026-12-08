@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
set "SELF_BAT=%~f0"
for %%V in ("%~dp0.") do set "TARGET_VER=%%~nxV"
for %%P in ("%~dp0..\..") do set "PROJECT_ROOT=%%~fP"
set "AUTO_YES=0"
if /i "%~1"=="--yes" set "AUTO_YES=1"
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -Command "$code = [IO.File]::ReadAllText($env:SELF_BAT, [Text.Encoding]::UTF8); $idx = $code.LastIndexOf('#__PS_START__'); Invoke-Expression $code.Substring($idx)"
set "EXIT_CODE=%ERRORLEVEL%"
if "%AUTO_YES%"=="0" pause
exit /b %EXIT_CODE%
#__PS_START__
$ErrorActionPreference = 'Stop'
$target = $env:TARGET_VER
$project = $env:PROJECT_ROOT
$autoYes = $env:AUTO_YES -eq '1'

if ($target -cnotmatch '^v[0-9]+\.[0-9]+\.[0-9]+$') {
    Write-Host ('当前目录名不是有效版本号：' + $target) -ForegroundColor Red
    exit 1
}

$verDir = Join-Path (Join-Path $project 'versions') $target
if (-not (Test-Path -LiteralPath (Join-Path $verDir '启动本版本.bat')) -or
    -not (Test-Path -LiteralPath (Join-Path $project '启动当前稳定版.bat'))) {
    Write-Host '未检测到完整的项目根目录结构，请从 versions\vX.Y.Z 目录内运行。' -ForegroundColor Red
    exit 1
}

$curFile = Join-Path $project 'current_version.txt'
$current = if (Test-Path -LiteralPath $curFile) { [IO.File]::ReadAllText($curFile).Trim() } else { '（未设置）' }
Write-Host ('当前稳定版：' + $current)
Write-Host ('目标版本  ：' + $target)

if (-not $autoYes) {
    $ans = Read-Host '确认将上述目标版本设为当前稳定版？输入 Y 回车继续 [y/N]'
    if ($ans.Trim().ToLowerInvariant() -ne 'y') {
        Write-Host '已取消切换。'
        exit 0
    }
}

$dataDir = Join-Path $project 'shared_runtime\data'
if (-not (Test-Path -LiteralPath $dataDir)) {
    [IO.Directory]::CreateDirectory($dataDir) | Out-Null
}
$lockPath = Join-Path $dataDir 'manager.lock'
$fs = [IO.File]::Open($lockPath, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::ReadWrite)
try {
    try {
        $fs.Lock(0, 1)
    } catch {
        Write-Host '检测到管理器窗口正在运行，请先关闭所有管理器窗口后再切换稳定版。' -ForegroundColor Red
        exit 2
    }
    try {
        $stateFile = Join-Path $dataDir 'state.json'
        if (Test-Path -LiteralPath $stateFile) {
            $st = [IO.File]::ReadAllText($stateFile, [Text.Encoding]::UTF8) | ConvertFrom-Json
            if ($st.active -and ($st.active.phase -eq 'deploying' -or $st.active.phase -eq 'clearing')) {
                Write-Host ('检测到上次部署或清理尚未完成（phase=' + $st.active.phase + '），请先在原版本完成恢复后再切换。') -ForegroundColor Red
                exit 3
            }
        }
        $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
        $tmp = Join-Path $project ('.current_version-' + [Guid]::NewGuid().ToString('N') + '.tmp')
        try {
            [IO.File]::WriteAllText($tmp, $target + "`n", $utf8NoBom)
            if (Test-Path -LiteralPath $curFile) {
                Move-Item -LiteralPath $tmp -Destination $curFile -Force
            } else {
                [IO.File]::Move($tmp, $curFile)
            }
        } finally {
            if (Test-Path -LiteralPath $tmp) {
                Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
            }
        }
        Write-Host ('切换成功：当前稳定版已更新为 ' + $target + '。') -ForegroundColor Green
    } finally {
        $fs.Unlock(0, 1)
    }
} finally {
    $fs.Dispose()
}
