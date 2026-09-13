param([string]$Lane, [string]$Model, [string]$PromptFile, [string]$Mode = "Write")
$ErrorActionPreference = "Continue"
$run = $PSScriptRoot
$repo = (Resolve-Path (Join-Path $run "..\..\..")).Path
$agent = if ($Mode -eq "Write") { "crypto-direct-write" } else { "crypto-direct-read" }
$tag = "$Lane.$Model"
$log = Join-Path $run "logs\$tag.log"
$status = Join-Path $run "logs\$tag.status.json"
$start = (Get-Date).ToUniversalTime().ToString("o")
@{ lane = $Lane; model = $Model; state = "running"; pid = $PID; start_utc = $start } | ConvertTo-Json | Set-Content -LiteralPath $status -Encoding utf8
$msg = "You are lane $Lane of Mission B. The attached file $(Split-Path $PromptFile -Leaf) is your complete and authoritative task. Execute all of it now, without asking questions, and finish with the required final message."
& opencode run $msg --agent $agent --model "opencode-go/$Model" --auto --dir $repo --file $PromptFile 2>&1 | ForEach-Object { "$_" } | Out-File -LiteralPath $log -Encoding utf8
$code = $LASTEXITCODE
@{ lane = $Lane; model = $Model; state = "exited"; exit_code = $code; pid = $PID; start_utc = $start; end_utc = (Get-Date).ToUniversalTime().ToString("o") } | ConvertTo-Json | Set-Content -LiteralPath $status -Encoding utf8
