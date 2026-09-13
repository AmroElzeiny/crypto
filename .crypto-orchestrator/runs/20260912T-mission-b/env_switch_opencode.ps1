# Switch the crypto python/.env to AI_PROVIDER_SELECT=opencode (O3).
# Copies every OPENCODE_* line from the MT5 sibling .env (the operator's production settings,
# including the OpenCode Go credential) into the crypto .env WITHOUT printing any value.
# Prints key names and counts only. Backs up the crypto .env first.
$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..\..')).Path
$dst = Join-Path $repo 'python\.env'
$src = (Resolve-Path (Join-Path $repo '..\MT5\python\.env')).Path
$stamp = Get-Date -Format 'yyyyMMdd_HHmmss'
$backup = "$dst.bak_$stamp"
Copy-Item -LiteralPath $dst -Destination $backup
$srcLines = [IO.File]::ReadAllLines($src)
$dstLines = [Collections.Generic.List[string]]::new([IO.File]::ReadAllLines($dst))
$copied = @{}
foreach($line in $srcLines){
  if($line -match '^\s*(OPENCODE_[A-Z0-9_]+)\s*='){ $copied[$Matches[1]] = $line.Trim() }
}
$replaced = 0; $appended = 0
foreach($key in ($copied.Keys | Sort-Object)){
  $idx = -1
  for($i = 0; $i -lt $dstLines.Count; $i++){ if($dstLines[$i] -match ('^\s*' + [regex]::Escape($key) + '\s*=')){ $idx = $i } }
  if($idx -ge 0){ $dstLines[$idx] = $copied[$key]; $replaced++ } else {
    if($appended -eq 0){ $dstLines.Add(''); $dstLines.Add('# OpenCode Go transport - copied from ..\MT5\python\.env on ' + $stamp + ' (Mission B, O3)') }
    $dstLines.Add($copied[$key]); $appended++
  }
}
$sel = -1
for($i = 0; $i -lt $dstLines.Count; $i++){ if($dstLines[$i] -match '^\s*AI_PROVIDER_SELECT\s*='){ $sel = $i } }
if($sel -ge 0){ $dstLines[$sel] = 'AI_PROVIDER_SELECT=opencode' } else { $dstLines.Insert(0, 'AI_PROVIDER_SELECT=opencode') }
[IO.File]::WriteAllLines($dst, $dstLines, (New-Object Text.UTF8Encoding($false)))
"backup=$([IO.Path]::GetFileName($backup))"
"opencode_keys_copied=$($copied.Count) replaced=$replaced appended=$appended"
"keys=" + (($copied.Keys | Sort-Object) -join ',')
$after = [IO.File]::ReadAllLines($dst)
foreach($k in @('AI_PROVIDER_SELECT','OPENAI_API_KEY','OPENCODE_GO_API_KEY')){
  $hit = $after | Where-Object { $_ -match ('^\s*' + [regex]::Escape($k) + '\s*=') } | Select-Object -Last 1
  $v = if($hit){ ($hit -split '=',2)[1].Trim() } else { '' }
  if($k -eq 'AI_PROVIDER_SELECT'){ "AI_PROVIDER_SELECT=$v" } else { '{0} nonempty={1}' -f $k,([bool]$v.Length) }
}
