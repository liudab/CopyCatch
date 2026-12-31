# CopyCatch 安装包冒烟测试（Tauri 2 壳）
# 静默安装到临时目录 → 校验文件 → 启动已安装 GUI（COPYCATCH_E2E 注入一次真实检测）→ 收尸 → 静默卸载
# 用法：pwsh -File installer\test_installer.ps1 [-InstallerPath <exe>] [-InstallDir <dir>] [-ImagePath <img>]
# 说明：Tauri 壳在 Windows 上没有 Electron 的 CDP 端口，冒烟改用壳自带的 E2E 钩子
#       （COPYCATCH_E2E / _INPUT / _OUT / _MODES / _DEVICE / _SMOKE），与 _bench/tauri_e2e_verify.py 同源。
[CmdletBinding()]
param(
    [string]$InstallerPath = '',
    [string]$InstallDir = '',
    [string]$ImagePath = '',
    [int]$TimeoutSec = 300
)
$ErrorActionPreference = 'Stop'
$scriptDir = $PSScriptRoot
$repo = Split-Path $scriptDir -Parent
if (-not $InstallerPath) {
    $InstallerPath = Get-ChildItem (Join-Path $repo 'dist_installer') -Filter 'CopyCatch-Setup-*-x64.exe' -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending | Select-Object -First 1 -ExpandProperty FullName
}
if (-not $InstallerPath -or -not (Test-Path -LiteralPath $InstallerPath)) { throw '找不到安装包；先运行 installer\build_installer.ps1' }
if (-not $InstallDir) { $InstallDir = Join-Path $scriptDir '_test_install' }
if (-not $ImagePath) { $ImagePath = Join-Path $repo '_testset\图片3.png' }
if (-not (Test-Path -LiteralPath $ImagePath)) { throw "找不到冒烟测试图片: $ImagePath" }

$logPath = Join-Path $scriptDir 'test_install.log'
$smokeOut = Join-Path $scriptDir 'test_install_smoke.json'
$bootOut = "$smokeOut.boot"
$installLog = Join-Path $scriptDir 'test_install_inno.log'
$results = New-Object System.Collections.Generic.List[object]
function Check([string]$name, [bool]$ok, [string]$detail = '') {
    $results.Add([pscustomobject]@{ name = $name; ok = $ok; detail = $detail })
    Write-Host ("[{0}] {1}  {2}" -f $(if ($ok) { 'PASS' } else { 'FAIL' }), $name, $detail)
}
function Get-InstallProcs {
    Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith($InstallDir, [System.StringComparison]::OrdinalIgnoreCase) }
}

Write-Host "== CopyCatch installer smoke (Tauri 2) =="
Write-Host "installer: $InstallerPath"
Write-Host "install dir: $InstallDir"

# 0. 清理上次测试残留（仅限测试目录）
Get-InstallProcs | ForEach-Object { try { & taskkill.exe /PID $_.ProcessId /T /F *> $null } catch {} }
if (Test-Path -LiteralPath $InstallDir) {
    $resolved = (Resolve-Path -LiteralPath $InstallDir).Path
    if (-not $resolved.StartsWith($scriptDir, [System.StringComparison]::OrdinalIgnoreCase)) { throw "拒绝删除非 installer 目录: $resolved" }
    Remove-Item -LiteralPath $InstallDir -Recurse -Force
}
foreach ($f in @($logPath, $smokeOut, $bootOut, "$smokeOut.smoke", $installLog)) { if (Test-Path -LiteralPath $f) { Remove-Item -LiteralPath $f -Force } }

# 1. 静默安装
Write-Host ""
Write-Host '[1/5] silent install…'
$argsList = @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', ('/DIR="' + $InstallDir + '"'), '/TASKS="!desktopicon"', '/NOICONS', ('/LOG="' + $installLog + '"'))
$p = Start-Process -FilePath $InstallerPath -ArgumentList $argsList -Wait -PassThru
Check 'installer exit code 0' ($p.ExitCode -eq 0) ("exit=" + $p.ExitCode)
if (-not (Test-Path -LiteralPath (Join-Path $InstallDir 'CopyCatch.exe'))) { throw '安装后未找到 CopyCatch.exe' }

# 2. 文件校验（Tauri 布局：壳 + 引擎与 exe 同级）
Write-Host ""
Write-Host '[2/5] installed files…'
$required = @(
    'CopyCatch.exe',
    'dist\copycatch_engine.exe',
    'dist_onedir\copycatch_server\copycatch_server.exe',
    'dist_onedir\copycatch_server\_internal\cv2\cv2.pyd',
    '使用说明.txt',
    'VERSION.txt'
)
$missing = @()
foreach ($rel in $required) { if (-not (Test-Path -LiteralPath (Join-Path $InstallDir $rel))) { $missing += $rel } }
Check 'required files present' ($missing.Count -eq 0) $(if ($missing.Count) { 'missing: ' + ($missing -join ', ') } else { "$($required.Count) files" })
Check 'no Electron leftovers' (-not (Test-Path -LiteralPath (Join-Path $InstallDir 'resources\app'))) 'resources\app 不应存在'
Check 'no Chromium locales dir' (-not (Test-Path -LiteralPath (Join-Path $InstallDir 'locales'))) 'locales 不应存在'
$vi = (Get-Item -LiteralPath (Join-Path $InstallDir 'CopyCatch.exe')).VersionInfo
Check 'exe version resource' ($vi.FileVersion -like '1.0.0*') ("ProductName=" + $vi.ProductName + " FileVersion=" + $vi.FileVersion)
$instStat = Get-ChildItem -LiteralPath $InstallDir -Recurse -File | Measure-Object Length -Sum
Write-Host ("  installed size: {0:N0} files, {1:N1} MiB" -f $instStat.Count, ($instStat.Sum / 1MB))

# 2b. 安装目录内引擎回退 exe 可独立运行
$eng = Join-Path $InstallDir 'dist\copycatch_engine.exe'
$sw = [Diagnostics.Stopwatch]::StartNew(); & $eng --help *> $null; $sw.Stop()
Check 'installed onefile engine --help' ($LASTEXITCODE -eq 0) ("rc=$LASTEXITCODE wall=" + [math]::Round($sw.Elapsed.TotalSeconds, 2) + 's')

# 3. 启动已安装 GUI，用 E2E 钩子跑一次真实检测
Write-Host ""
Write-Host '[3/5] launching installed GUI + E2E smoke…'
$appProc = $null
try {
    $env:COPYCATCH_E2E = '1'
    $env:COPYCATCH_E2E_INPUT = $ImagePath
    $env:COPYCATCH_E2E_OUT = $smokeOut
    $env:COPYCATCH_E2E_MODES = 'intra,forensic'
    $env:COPYCATCH_E2E_DEVICE = 'cpu'
    $env:COPYCATCH_E2E_SMOKE = '1'
    $appProc = Start-Process -FilePath (Join-Path $InstallDir 'CopyCatch.exe') -PassThru
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        if ((Test-Path -LiteralPath $smokeOut) -and (Test-Path -LiteralPath "$smokeOut.smoke")) { break }
        if ($appProc.HasExited) { break }
        Start-Sleep -Seconds 2
    }
} finally {
    try { if ($appProc -and -not $appProc.HasExited) { & taskkill.exe /PID $appProc.Id /T /F *> $null } } catch {}
    Start-Sleep -Seconds 2
    foreach ($k in @('COPYCATCH_E2E', 'COPYCATCH_E2E_INPUT', 'COPYCATCH_E2E_OUT', 'COPYCATCH_E2E_MODES', 'COPYCATCH_E2E_DEVICE', 'COPYCATCH_E2E_SMOKE')) {
        try { Remove-Item "Env:$k" -ErrorAction SilentlyContinue } catch {}
    }
}

$det = $null
if (Test-Path -LiteralPath $smokeOut) { $det = Get-Content -LiteralPath $smokeOut -Raw -Encoding UTF8 | ConvertFrom-Json }
Check 'E2E detection ok' ($null -ne $det -and $det.ok -eq $true) $(if ($det) { 'resultsPath=' + $det.resultsPath } else { 'no output' })
if ($det -and $det.ok -eq $true -and (Test-Path -LiteralPath $det.resultsPath)) {
    $r = Get-Content -LiteralPath $det.resultsPath -Raw -Encoding UTF8 | ConvertFrom-Json
    Check 'detection results non-empty' ($r.assets.Count -gt 0) ("assets=" + $r.assets.Count + " matches=" + $r.matches.Count + " flags=" + $r.flags.Count)
}
if (Test-Path -LiteralPath $bootOut) {
    $b = Get-Content -LiteralPath $bootOut -Raw -Encoding UTF8 | ConvertFrom-Json
    Check 'renderer platform = win32' ($b.platform -eq 'win32') ("platform=" + $b.platform + " dpr=" + $b.dpr)
    Check 'frosted backdrop ready' ($b.cls -like '*backdrop-ready*') ("cls=" + $b.cls)
} else { Check 'boot record written' $false }
if (Test-Path -LiteralPath "$smokeOut.smoke") {
    $sm = Get-Content -LiteralPath "$smokeOut.smoke" -Raw -Encoding UTF8 | ConvertFrom-Json
    $errs = @()
    foreach ($prop in $sm.PSObject.Properties) {
        if ($prop.Value -is [string] -and $prop.Value.StartsWith('ERR: ')) { $errs += ($prop.Name + '=' + $prop.Value) }
    }
    Check 'command smoke no errors' ($errs.Count -eq 0) $(if ($errs.Count) { $errs -join '; ' } else { 'ok' })
    Check 'captureBackdrop returned payload' ($null -ne $sm.captureBackdrop) ("img=" + $sm.captureBackdrop.imgW + 'x' + $sm.captureBackdrop.imgH)
} else { Check 'smoke detail written' $false }
$leftover = Get-InstallProcs
Check 'no leftover installed processes after kill' ($leftover.Count -eq 0) ("n=" + $leftover.Count)

# 4. 静默卸载
Write-Host ""
Write-Host '[4/5] silent uninstall…'
$unins = Join-Path $InstallDir 'unins000.exe'
if (Test-Path -LiteralPath $unins) {
    $up = Start-Process -FilePath $unins -ArgumentList @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART') -Wait -PassThru
    Check 'uninstaller exit code 0' ($up.ExitCode -eq 0) ("exit=" + $up.ExitCode)
} else { Check 'unins000.exe exists' $false }
Start-Sleep -Seconds 3
$stillThere = Test-Path -LiteralPath (Join-Path $InstallDir 'CopyCatch.exe')
Check 'uninstall removed CopyCatch.exe' (-not $stillThere)
$leftFiles = @()
if (Test-Path -LiteralPath $InstallDir) { $leftFiles = @(Get-ChildItem -LiteralPath $InstallDir -Recurse -File -ErrorAction SilentlyContinue) }
Check 'install dir cleaned' ($leftFiles.Count -eq 0) ("left files=" + $leftFiles.Count + $(if ($leftFiles.Count) { ' e.g. ' + ($leftFiles[0].FullName) } else { '' }))
if (Test-Path -LiteralPath $InstallDir) { Remove-Item -LiteralPath $InstallDir -Recurse -Force -ErrorAction SilentlyContinue }

# 5. 汇总
Write-Host ""
Write-Host '[5/5] summary'
$n = $results.Count; $ok = @($results | Where-Object { $_.ok }).Count
Write-Host ("==== INSTALLER SMOKE {0}/{1} PASS ====" -f $ok, $n)
if ($ok -ne $n) {
    $results | Where-Object { -not $_.ok } | ForEach-Object { Write-Host ("  FAILED: " + $_.name + ' ' + $_.detail) }
    exit 1
}
exit 0
