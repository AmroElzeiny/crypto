$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot\..\..
$history = Join-Path $PSScriptRoot 'history'
$study = Join-Path $PSScriptRoot 'study'
Write-Host 'Waiting for Bybit historical data. Completed symbols:'
while (-not (Test-Path (Join-Path $history 'history.json'))) {
    $count = @(Get-ChildItem -LiteralPath $history -Filter '*.history.csv' -ErrorAction SilentlyContinue).Count
    Write-Host ("{0}  imported {1}/39" -f (Get-Date -Format 'HH:mm:ss'), $count)
    Start-Sleep -Seconds 30
}
Write-Host 'Import finished. Starting strict volume replay.'
$argsList = @('-u','-m','bybit_spot.backtest','run','--history',('"' + $history + '"'),'--period','M15','--variants','combined_hard','--train-days','0','--test-days','0','--fee-bps','10','--slippage-bps','5','--output',('"' + $study + '"'))
$process = Start-Process -FilePath python -ArgumentList $argsList -PassThru -WindowStyle Hidden
while (-not $process.HasExited) {
    $files = @(Get-ChildItem -LiteralPath $study -Filter '*.deals.csv' -ErrorAction SilentlyContinue)
    $profit = 0.0
    foreach ($file in $files) {
        try {
            foreach ($deal in @(Import-Csv -LiteralPath $file.FullName)) {
                $profit += [double]::Parse($deal.profit, [Globalization.CultureInfo]::InvariantCulture)
                $profit -= [double]::Parse($deal.quantity, [Globalization.CultureInfo]::InvariantCulture) * [double]::Parse($deal.price, [Globalization.CultureInfo]::InvariantCulture) * 0.0015
            }
        } catch { }
    }
    Write-Host ("{0}  replay files {1}  provisional summed PnL {2:N2} USDT" -f (Get-Date -Format 'HH:mm:ss'), $files.Count, $profit)
    Start-Sleep -Seconds 30
    $process.Refresh()
}
Write-Host ("Replay exit code: {0}. Report: {1}" -f $process.ExitCode, (Join-Path $study 'performance.pdf'))
Read-Host 'Press Enter to close'
