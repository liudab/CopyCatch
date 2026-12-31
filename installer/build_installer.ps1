# CopyCatch 学术图源核查 — Windows 安装包构建脚本（Tauri 2 壳）
# 用法：pwsh -File installer\build_installer.ps1
# 产物：dist_installer\CopyCatch-Setup-<version>-x64.exe
# 依赖：app-tauri\target\release\copycatch.exe（Tauri 壳，先跑 `cd app-tauri; npx tauri build --no-bundle`）、
#       dist\copycatch_engine.exe、dist_onedir\copycatch_server\（常驻引擎 onedir）、
#       Inno Setup 6（ISCC）、rcedit（可选：只用于把产品名/公司写成中文与版本号对齐）。
[CmdletBinding()]
param(
    [string]$VersionOverride = '',
    [switch]$SkipStage,
    [switch]$SkipCompile,
    [switch]$SkipShellBuild
)
$ErrorActionPreference = 'Stop'
$NL = [Environment]::NewLine

$scriptDir = $PSScriptRoot
$repo = Split-Path $scriptDir -Parent
$stage = Join-Path $scriptDir 'stage'
$distOut = Join-Path $repo 'dist_installer'
$tauriDir = Join-Path $repo 'app-tauri'
$shellExe = Join-Path $tauriDir 'target\release\copycatch.exe'
$engineExe = Join-Path $repo 'dist\copycatch_engine.exe'
$serverDir = Join-Path $repo 'dist_onedir\copycatch_server'
$serverExe = Join-Path $serverDir 'copycatch_server.exe'
$ico = Join-Path $scriptDir 'assets\CopyCatch.ico'
$iss = Join-Path $scriptDir 'CopyCatch.iss'
$userReadme = Join-Path $scriptDir '使用说明.txt'
$buildLog = Join-Path $scriptDir 'build_installer.log'

# 版本号取 Tauri 配置（Electron 壳已退为回退，不再作为版本来源）
$conf = Get-Content (Join-Path $tauriDir 'tauri.conf.json') -Raw -Encoding UTF8 | ConvertFrom-Json
$version = if ($VersionOverride) { $VersionOverride } else { [string]$conf.version }
$parts = @($version.Split('.'))
if ($parts.Count -eq 3) { $version4 = "$version.0" } elseif ($parts.Count -eq 4) { $version4 = $version } else { throw "非法的版本号: $version" }

# --- tool lookup ---
$iscc = (Get-Command ISCC.exe -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source)
if (-not $iscc) { $iscc = 'C:\Program Files (x86)\Inno Setup 6\ISCC.exe' }
if (-not (Test-Path -LiteralPath $iscc)) { throw "找不到 Inno Setup 编译器 ISCC.exe：$iscc" }
$rcedit = $null
foreach ($c in @(
    'C:\Users\liuda\AppData\Local\electron-builder\Cache\winCodeSign\winCodeSign-2.6.0\rcedit-x64.exe'
)) { if (Test-Path -LiteralPath $c) { $rcedit = $c; break } }
if (-not $rcedit) {
    $hit = Get-ChildItem (Join-Path $env:LOCALAPPDATA 'electron-builder\Cache\winCodeSign') -Recurse -Filter 'rcedit-x64.exe' -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($hit) { $rcedit = $hit.FullName }
}

# --- 可选：先构建 Tauri 壳 ---
if (-not $SkipShellBuild -and -not (Test-Path -LiteralPath $shellExe)) {
    Write-Host '== 构建 Tauri 壳（npx tauri build --no-bundle）=='
    Push-Location $tauriDir
    try { & npx tauri build --no-bundle; if ($LASTEXITCODE -ne 0) { throw "tauri build 失败 (exit $LASTEXITCODE)" } }
    finally { Pop-Location }
}

# --- preconditions ---
foreach ($p in @($shellExe, $engineExe, $serverExe, $ico, $iss, $userReadme)) {
    if (-not (Test-Path -LiteralPath $p)) { throw "缺少构建前置文件: $p" }
}
if (-not $rcedit) { Write-Warning '未找到 rcedit-x64.exe：CopyCatch.exe 保留 Tauri 内嵌的产品名/版本（CopyCatch / 1.0.0）。' }

Write-Host "== CopyCatch installer build (Tauri 2) =="
Write-Host "repo: $repo"
Write-Host "version: $version (v4: $version4)"
Write-Host "ISCC: $iscc"
Write-Host "rcedit: $(if ($rcedit) { $rcedit } else { '(none)' })"

if (-not $SkipStage) {
    Write-Host ""
    Write-Host "[1/3] staging → $stage"
    if (Test-Path -LiteralPath $stage) {
        $resolved = (Resolve-Path -LiteralPath $stage).Path
        if (-not $resolved.StartsWith($scriptDir, [System.StringComparison]::OrdinalIgnoreCase)) { throw "拒绝删除非 installer 目录: $resolved" }
        Remove-Item -LiteralPath $stage -Recurse -Force
    }
    New-Item -ItemType Directory -Force -Path $stage | Out-Null

    # Tauri 壳（3.5 MiB，自带图标与版本资源；无 Electron 运行时 / locales / koffi）
    Write-Host '  copying Tauri shell…'
    $exe = Join-Path $stage 'CopyCatch.exe'
    Copy-Item -LiteralPath $shellExe -Destination $exe -Force
    if ($rcedit) {
        $rcArgs = @(
            $exe,
            '--set-icon', $ico,
            '--set-file-version', $version4,
            '--set-product-version', $version4,
            '--set-version-string', 'ProductName', 'CopyCatch 学术图源核查',
            '--set-version-string', 'FileDescription', 'CopyCatch 学术图源核查',
            '--set-version-string', 'CompanyName', 'CopyCatch',
            '--set-version-string', 'LegalCopyright', 'Copyright (C) 2026 CopyCatch',
            '--set-version-string', 'OriginalFilename', 'CopyCatch.exe',
            '--set-version-string', 'InternalName', 'CopyCatch'
        )
        & $rcedit @rcArgs | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "rcedit 失败 (exit $LASTEXITCODE)" }
        Write-Host '  rcedit: icon + version resources written'
    }

    # 引擎：onedir server（GUI 首选）+ onefile 引擎（回退）——与 CopyCatch.exe 同级，
    # 命中 Rust 侧 search_roots 的 exe 目录分支
    Write-Host '  copying engine artifacts (onedir server + onefile fallback)…'
    $distDest = Join-Path $stage 'dist'
    New-Item -ItemType Directory -Force -Path $distDest | Out-Null
    Copy-Item -LiteralPath $engineExe -Destination (Join-Path $distDest 'copycatch_engine.exe') -Force
    $onedirDest = Join-Path $stage 'dist_onedir'
    New-Item -ItemType Directory -Force -Path $onedirDest | Out-Null
    Copy-Item -LiteralPath $serverDir -Destination (Join-Path $onedirDest 'copycatch_server') -Recurse -Force

    # 使用说明 + 版本信息
    Copy-Item -LiteralPath $userReadme -Destination (Join-Path $stage '使用说明.txt') -Force
    $gitHead = (git -C $repo rev-parse --short HEAD 2>$null)
    $gitDirty = ((git -C $repo status --porcelain 2>$null | Measure-Object).Count -gt 0)
    $versionLines = @(
        'CopyCatch 学术图源核查 — 安装内容版本信息',
        '================================================',
        "版本: $version",
        "构建时间: $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')",
        "源码提交: $gitHead$(if ($gitDirty) { ' (工作区含未提交修改)' } else { '' })",
        '桌面壳: Tauri 2 + Rust（CopyCatch.exe，3.5 MiB；渲染层与 Electron 壳共用同一份）',
        '引擎: dist_onedir\copycatch_server（常驻服务，CPU）；dist\copycatch_engine.exe（回退，CPU）',
        '运行前提: Windows 10 1809+ / 11，Microsoft Edge WebView2 运行时（Win11 自带；安装包会检测）',
        '架构: Windows x64；安装包不含 Python / torch / CUDA',
        ''
    )
    [System.IO.File]::WriteAllText((Join-Path $stage 'VERSION.txt'), ($versionLines -join $NL), [System.Text.UTF8Encoding]::new($true))

    $stageStat = Get-ChildItem -LiteralPath $stage -Recurse -File | Measure-Object Length -Sum
    Write-Host ("  stage ready: {0:N0} files, {1:N1} MiB" -f $stageStat.Count, ($stageStat.Sum / 1MB))
}

if (-not (Test-Path -LiteralPath (Join-Path $stage 'CopyCatch.exe'))) { throw "stage 不完整（缺 CopyCatch.exe）；请去掉 -SkipStage 重跑。" }

if (-not $SkipCompile) {
    Write-Host ""
    Write-Host "[2/3] compiling installer with Inno Setup…"
    New-Item -ItemType Directory -Force -Path $distOut | Out-Null
    $isccArgs = @('/Qp', "/DMyAppVersion=$version", "/DMyAppVersion4=$version4", $iss)
    & $iscc @isccArgs *> $buildLog
    $rc = $LASTEXITCODE
    if ($rc -ne 0) {
        Write-Host (Get-Content -LiteralPath $buildLog -Encoding UTF8 -Tail 40 | Out-String)
        throw "ISCC 编译失败 (exit $rc)；日志: $buildLog"
    }
    $outFile = Join-Path $distOut ("CopyCatch-Setup-{0}-x64.exe" -f $version)
    if (-not (Test-Path -LiteralPath $outFile)) { throw "未找到预期产物: $outFile" }
    $sha = (Get-FileHash -LiteralPath $outFile -Algorithm SHA256).Hash
    $sizeMb = (Get-Item -LiteralPath $outFile).Length / 1MB
    [System.IO.File]::WriteAllText((Join-Path $distOut ('CopyCatch-Setup-{0}-x64.sha256.txt' -f $version)), ("$sha  CopyCatch-Setup-$version-x64.exe" + $NL), [System.Text.UTF8Encoding]::new($false))
    Copy-Item -LiteralPath $userReadme -Destination (Join-Path $distOut '使用说明.txt') -Force
    Write-Host ""
    Write-Host "[3/3] DONE"
    Write-Host ("  installer: {0}" -f $outFile)
    Write-Host ("  size: {0:N1} MiB ({1:N0} bytes)" -f $sizeMb, (Get-Item -LiteralPath $outFile).Length)
    Write-Host ("  sha256: {0}" -f $sha)
} else {
    Write-Host ""
    Write-Host "[2/3] skipped compile (-SkipCompile)"
}
