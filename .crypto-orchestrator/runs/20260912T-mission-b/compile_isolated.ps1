# Isolated MQL5 compile for the crypto fork. Never compiles inside a terminal data
# directory: the standard library is copied read-only out of the FxPro terminal and the
# repo sources go into the fork namespace (Include\PO3_Codex_Crypto, Experts\PO3_Codex_Crypto).
# Every run uses a fresh timestamped build root. Exit 0 only when every Expert compiles
# with 0 errors. Takes about 3-4 minutes.
param([string]$BuildRoot = (Join-Path $env:TEMP ("po3_crypto_mql_build_" + (Get-Date -Format "yyyyMMdd_HHmmss"))))
$ErrorActionPreference = "Stop"
$repo = (Resolve-Path (Join-Path $PSScriptRoot "..\..\..")).Path
$editor = Join-Path $env:ProgramFiles "FxPro - MetaTrader 5\metaeditor64.exe"
$stdInclude = Join-Path $env:APPDATA "MetaQuotes\Terminal\0148BD5691B65B0F2157627A4231F3DE\MQL5\Include"
$mql5 = Join-Path $BuildRoot "MQL5"
$inc = Join-Path $mql5 "Include"
$incNs = Join-Path $inc "PO3_Codex_Crypto"
$exp = Join-Path $mql5 "Experts\PO3_Codex_Crypto"
New-Item -ItemType Directory -Force $incNs, $exp | Out-Null
Get-ChildItem $stdInclude | Where-Object { $_.Name -notin @("MT5_PO3_Codex", "PO3_Codex_Crypto") } | ForEach-Object { Copy-Item $_.FullName -Destination $inc -Recurse -Force }
Get-ChildItem (Join-Path $repo "MT5_PO3_Codex Include") -File | Where-Object { $_.Extension -eq ".mqh" } | ForEach-Object { Copy-Item $_.FullName -Destination $incNs -Force }
Get-ChildItem (Join-Path $repo "MT5_PO3_Codex Experts") -File | Where-Object { $_.Extension -eq ".mq5" } | ForEach-Object { Copy-Item $_.FullName -Destination $exp -Force }
$failed = $false
foreach ($ea in Get-ChildItem $exp -File | Where-Object { $_.Extension -eq ".mq5" }) {
    $log = Join-Path $BuildRoot ($ea.BaseName + ".compile.log")
    $sw = [Diagnostics.Stopwatch]::StartNew()
    Start-Process -FilePath $editor -ArgumentList @("/compile:`"$($ea.FullName)`"", "/include:`"$mql5`"", "/log:`"$log`"") -Wait -WindowStyle Hidden | Out-Null
    $sw.Stop()
    if (-not (Test-Path $log)) { Write-Output "[compile] ea=$($ea.Name) result=NO_LOG"; $failed = $true; continue }
    $text = Get-Content $log -Raw
    $m = [regex]::Match($text, "(?i)result:\s*(\d+)\s+errors?,\s*(\d+)\s+warnings?")
    $errors = if ($m.Success) { [int]$m.Groups[1].Value } else { -1 }
    $warnings = if ($m.Success) { [int]$m.Groups[2].Value } else { -1 }
    $ex5 = [IO.Path]::ChangeExtension($ea.FullName, ".ex5")
    Write-Output ("[compile] ea={0} errors={1} warnings={2} ex5_exists={3} elapsed_ms={4} log={5}" -f $ea.Name, $errors, $warnings, (Test-Path $ex5), $sw.ElapsedMilliseconds, $log)
    $text -split "`r?`n" | Where-Object { $_ -match "(?i)\b(error|warning)\b" -and $_ -notmatch "(?i)^result:" } | Select-Object -First 60 | ForEach-Object { Write-Output "  $_" }
    if ($errors -ne 0) { $failed = $true }
}
if ($failed) { exit 1 } else { exit 0 }
