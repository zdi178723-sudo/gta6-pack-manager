@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
set "SELF_BAT=%~f0"
for %%P in ("%~dp0.") do set "PROJECT_ROOT=%%~fP"
set "PICK_VER=%~1"
set "AUTO_YES=0"
if /i "%~2"=="--yes" set "AUTO_YES=1"
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -Command "$code = [IO.File]::ReadAllText($env:SELF_BAT, [Text.Encoding]::UTF8); $idx = $code.LastIndexOf('#__PS_START__'); Invoke-Expression $code.Substring($idx)"
set "EXIT_CODE=%ERRORLEVEL%"
if "%AUTO_YES%"=="0" pause
exit /b %EXIT_CODE%
#__PS_START__
$ErrorActionPreference = 'Stop'
$project = $env:PROJECT_ROOT
$pickVer = $env:PICK_VER
$autoYes = $env:AUTO_YES -eq '1'

$versionsDir = Join-Path $project 'versions'
if (-not (Test-Path -LiteralPath $versionsDir)) {
    Write-Host '找不到 versions 目录。' -ForegroundColor Red
    exit 1
}

$list = @(Get-ChildItem -LiteralPath $versionsDir -Directory | Where-Object {
    $_.Name -cmatch '^v[0-9]+\.[0-9]+\.[0-9]+$' -and (Test-Path -LiteralPath (Join-Path $_.FullName '启动本版本.bat'))
} | Sort-Object Name)

if ($list.Count -eq 0) {
    Write-Host 'versions 目录下没有可切换的有效版本。' -ForegroundColor Red
    exit 1
}

$curFile = Join-Path $project 'current_version.txt'
$current = if (Test-Path -LiteralPath $curFile) { [IO.File]::ReadAllText($curFile).Trim() } else { '' }
$target = $null

if ($pickVer) {
    $match = @($list | Where-Object { $_.Name -ceq $pickVer })
    if ($match.Count -eq 0) {
        Write-Host ('未找到指定有效版本：' + $pickVer) -ForegroundColor Red
        exit 1
    }
    $target = $match[0].Name
} else {
    Write-Host '可用版本列表：'
    for ($i = 0; $i -lt $list.Count; $i++) {
        $mark = if ($list[$i].Name -ceq $current) { '  [当前稳定版]' } else { '' }
        Write-Host ('  ' + ($i + 1) + '. ' + $list[$i].Name + $mark)
    }
    $raw = Read-Host '请输入要切换为稳定版的序号（直接回车取消）'
    if ([string]::IsNullOrWhiteSpace($raw)) {
        Write-Host '已取消切换。'
        exit 0
    }
    $idx = 0
    if (-not [int]::TryParse($raw.Trim(), [ref]$idx) -or $idx -lt 1 -or $idx -gt $list.Count) {
        Write-Host '序号无效。' -ForegroundColor Red
        exit 1
    }
    $target = $list[$idx - 1].Name
}

Write-Host ('当前稳定版：' + $(if ($current) { $current } else { '（未设置）' }))
Write-Host ('目标版本  ：' + $target)

if (-not $autoYes) {
    $ans = Read-Host '确认切换稳定版？输入 Y 回车继续 [y/N]'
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
