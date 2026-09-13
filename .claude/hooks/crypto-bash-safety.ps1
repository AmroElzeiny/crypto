# Prevent Claude Code from bypassing delegation through shell mutation.
# Also blocks obvious direct Bybit mainnet mutation attempts by Claude shell.
# ASCII-only for Windows PowerShell 5.1 compatibility.

$ErrorActionPreference = "Stop"
$raw = [Console]::In.ReadToEnd()
try { $evt = $raw | ConvertFrom-Json } catch { exit 0 }
if ($evt.tool_name -ne "Bash") { exit 0 }

$cmd = [string]$evt.tool_input.command
if (-not $cmd) { exit 0 }

function Deny([string]$reason) {
    @{
        hookSpecificOutput = @{
            hookEventName = "PreToolUse"
            permissionDecision = "deny"
            permissionDecisionReason = $reason
        }
    } | ConvertTo-Json -Depth 6 -Compress
    exit 0
}

$approved = @(
    "tools\crypto-orchestrator\delegate.ps1",
    "tools/crypto-orchestrator/delegate.ps1",
    "tools\crypto-orchestrator\refresh-models.ps1",
    "tools/crypto-orchestrator/refresh-models.ps1",
    "tools\crypto-orchestrator\verify-system.ps1",
    "tools/crypto-orchestrator/verify-system.ps1",
    "tools\crypto-orchestrator\watch-run.ps1",
    "tools/crypto-orchestrator/watch-run.ps1",
    "tools\crypto-orchestrator\grant-takeover.ps1",
    "tools/crypto-orchestrator/grant-takeover.ps1",
    "tools\crypto-orchestrator\revoke-takeover.ps1",
    "tools/crypto-orchestrator/revoke-takeover.ps1",
    "tools\crypto-orchestrator\run-model.ps1",
    "tools/crypto-orchestrator/run-model.ps1"
)
foreach ($a in $approved) {
    if ($cmd -like "*$a*") { exit 0 }
}

# Never let Claude itself drive known Bybit mainnet hosts from a shell.
$mainnetHostPattern = '(?i)(api\.bybit\.(com|eu|nl|tr|kz|ae|id)|api\.bytick\.com|api\.spark-fintech\.com|api\.manepa\.jp)'
if ($cmd -match $mainnetHostPattern) {
    Deny "Exchange safety: direct Bybit mainnet access from Claude shell is blocked. Use offline/testnet delegated verification; real-money actions stay manual."
}

$mutationPatterns = @(
    '(?i)\bSet-Content\b',
    '(?i)\bAdd-Content\b',
    '(?i)\bOut-File\b',
    '(?i)\bRemove-Item\b',
    '(?i)\bCopy-Item\b',
    '(?i)\bMove-Item\b',
    '(?i)\bRename-Item\b',
    '(?i)\bNew-Item\b',
    '(?i)(^|[;&|]\s*)rm(\s|$)',
    '(?i)(^|[;&|]\s*)del(\s|$)',
    '(?i)(^|[;&|]\s*)erase(\s|$)',
    '(?i)(^|[;&|]\s*)cp(\s|$)',
    '(?i)(^|[;&|]\s*)mv(\s|$)',
    '(?i)(^|[;&|]\s*)touch(\s|$)',
    '(?i)(^|[;&|]\s*)tee(\s|$)',
    '(?i)\bsed\s+-i\b',
    '(?i)\bperl\s+-pi\b',
    '(?i)\bgit\s+(apply|checkout|restore|reset|clean|commit|merge|rebase|cherry-pick|am)\b',
    '(?i)\b(pip|pip3)\s+install\b',
    '(?i)\bpython\s+-m\s+pip\s+install\b',
    '(?i)\b(npm|pnpm|yarn|bun)\s+(install|add|remove|uninstall)\b',
    '(?i)\bfs\.(writeFile|writeFileSync|appendFile|appendFileSync)\b',
    '(?i)\bwrite_text\s*\(',
    '(?i)\bwrite_bytes\s*\('
)
foreach ($pat in $mutationPatterns) {
    if ($cmd -match $pat) {
        Deny "Crypto delegation gate: Claude shell is read/test/orchestration-only. Delegate product mutation to OpenCode, or use Edit/Write after a valid file-scoped escalation."
    }
}

$redirectionNormalized = $cmd -replace '\d+>&\d+', ''
if ($redirectionNormalized -match '(?<![<>=])>>?\s*["'']?[^&\s]') {
    Deny "Crypto delegation gate: shell file redirection is blocked for Claude."
}

exit 0
