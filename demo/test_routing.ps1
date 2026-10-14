# Test whether tamias really switches the model, offline, with no key and no network.
#
#   powershell -ExecutionPolicy Bypass -File demo\test_routing.ps1
#
# What it does, end to end:
#   1. starts the test suite's mock upstream on 127.0.0.1:9001;
#   2. starts `tamias serve` in ACTIVE mode with two-way task routing on,
#      --min-gap 0, against the mock upstream;
#   3. sends a WEAK prompt (asking for the STRONG model) and a STRONG prompt
#      (asking for the CHEAP model) in one session;
#   4. reads the request log back and prints whether model_used != model_requested
#      in both directions, i.e. whether the model actually switched.
#
# Exit code 0 means both directions switched. Any other code means a failure and
# the rows are printed so you can see what happened.

$ErrorActionPreference = 'Stop'

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$Python = Join-Path $RepoRoot '.venv\Scripts\python.exe'
if (-not (Test-Path $Python)) {
    [Console]::Error.WriteLine("no venv python at $Python")
    exit 1
}

function Get-FreePort {
    $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, 0)
    $listener.Start()
    $port = $listener.LocalEndpoint.Port
    $listener.Stop()
    return $port
}

$ProxyPort = Get-FreePort
$MockPort = Get-FreePort
$StrongModel = 'nvidia/nemotron-3-ultra-550b-a55b:free'
$CheapModel = 'nvidia/nemotron-3.5-lightning:free'
$Prices = 'prices.openrouter-sim.toml'
$Session = 'routing-check'
$DbPath = Join-Path $env:TEMP 'tamias-routing-check.db'

$WeakPrompt = 'Rename the variable and fix the typo in the docstring.'
$StrongPrompt = 'Investigate the concurrency deadlock and refactor the architecture.'

$script:ProxyProcess = $null
$script:MockProcess = $null

function Cleanup {
    foreach ($p in @($script:ProxyProcess, $script:MockProcess)) {
        if ($null -ne $p -and -not $p.HasExited) {
            Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
        }
    }
    $script:ProxyProcess = $null
    $script:MockProcess = $null
}

function Quote-Arg([string]$Value) {
    if ($Value -ne '' -and $Value -notmatch '[ \t"]') { return $Value }
    $sb = New-Object System.Text.StringBuilder
    [void]$sb.Append('"')
    $backslashes = 0
    foreach ($ch in $Value.ToCharArray()) {
        if ($ch -eq '\') { $backslashes++; continue }
        if ($ch -eq '"') {
            [void]$sb.Append('\' * ($backslashes * 2 + 1)); [void]$sb.Append('"'); $backslashes = 0; continue
        }
        if ($backslashes -gt 0) { [void]$sb.Append('\' * $backslashes); $backslashes = 0 }
        [void]$sb.Append($ch)
    }
    if ($backslashes -gt 0) { [void]$sb.Append('\' * ($backslashes * 2)) }
    [void]$sb.Append('"')
    return $sb.ToString()
}

function Test-Port([int]$Port) {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $iar = $client.BeginConnect('127.0.0.1', $Port, $null, $null)
        if ($iar.AsyncWaitHandle.WaitOne(200)) { $client.EndConnect($iar); return $true }
        return $false
    } catch { return $false } finally { $client.Close() }
}

function Wait-ForPort([int]$Port) {
    for ($i = 0; $i -lt 100; $i++) { if (Test-Port $Port) { return $true }; Start-Sleep -Milliseconds 100 }
    return $false
}

function Start-Background([string[]]$Parts, [string]$Tag) {
    $quoted = ($Parts | ForEach-Object { Quote-Arg $_ }) -join ' '
    $out = Join-Path $env:TEMP "tamias-$Tag.out.log"
    $err = Join-Path $env:TEMP "tamias-$Tag.err.log"
    return Start-Process -FilePath $Python -ArgumentList $quoted -WorkingDirectory $RepoRoot `
        -NoNewWindow -PassThru -RedirectStandardOutput $out -RedirectStandardError $err
}

try {
    if (Test-Path $DbPath) { Remove-Item -Force $DbPath }

    Write-Host '--- starting mock upstream on port' $MockPort
    $script:MockProcess = Start-Background -Tag 'mock' -Parts @(
        '-m', 'uvicorn', '--factory', 'tests.mock_upstream:create_mock_upstream',
        '--host', '127.0.0.1', '--port', "$MockPort", '--log-level', 'warning'
    )
    if (-not (Wait-ForPort $MockPort)) { throw "mock upstream never listened on $MockPort" }

    Write-Host '--- starting tamias serve (active, task-routing on) on port' $ProxyPort
    $script:ProxyProcess = Start-Background -Tag 'serve' -Parts @(
        '-m', 'tamias.cli', 'serve',
        '--upstream', "http://127.0.0.1:$MockPort",
        '--prices', $Prices,
        '--db', $DbPath,
        '--host', '127.0.0.1', '--port', "$ProxyPort",
        '--router-mode', 'active',
        '--task-routing', 'on',
        '--min-gap', '0',
        '--cheap-model', $CheapModel,
        '--strong-model', $StrongModel,
        '--inject-usage'
    )
    if (-not (Wait-ForPort $ProxyPort)) {
        [Console]::Error.WriteLine('--- serve stderr tail ---')
        Get-Content (Join-Path $env:TEMP 'tamias-serve.err.log') -Tail 20 -ErrorAction SilentlyContinue |
            ForEach-Object { [Console]::Error.WriteLine($_) }
        throw "tamias serve never listened on $ProxyPort"
    }

    $headers = @{ 'content-type' = 'application/json'; 'x-tamias-session' = $Session }
    $url = "http://127.0.0.1:$ProxyPort/v1/chat/completions"

    Write-Host '--- sending WEAK prompt (asked for the STRONG model)'
    $weakBody = @{ model = $StrongModel; messages = @(@{ role = 'user'; content = $WeakPrompt }) } |
        ConvertTo-Json -Depth 6 -Compress
    Invoke-RestMethod -Uri $url -Method Post -Headers $headers -Body $weakBody | Out-Null

    Write-Host '--- sending STRONG prompt (asked for the CHEAP model)'
    $strongBody = @{ model = $CheapModel; messages = @(@{ role = 'user'; content = $StrongPrompt }) } |
        ConvertTo-Json -Depth 6 -Compress
    Invoke-RestMethod -Uri $url -Method Post -Headers $headers -Body $strongBody | Out-Null

    $checker = Join-Path $env:TEMP 'tamias-routing-check.py'
    @'
import sqlite3, sys
con = sqlite3.connect(sys.argv[1])
rows = list(con.execute(
    "SELECT model_requested, model_used, decision_action, decision_target_model, decision_reason "
    "FROM requests ORDER BY id"))
print()
print("id | requested | used | action | target | reason")
ok = len(rows) >= 2
for i, (req, used, action, target, reason) in enumerate(rows):
    if used == req:
        ok = False
    print(f"{i+1:>2} | {req} | {used} | {action} | {target} | {reason}")
if len(rows) < 2:
    print(f"FAIL: only {len(rows)} request(s) logged; expected 2")
print()
print("VERDICT:", "MODEL SWITCHING WORKS - every row ran a different model than requested"
      if ok else "NO SWITCH - see rows above")
sys.exit(0 if ok else 1)
'@ | Set-Content -Path $checker -Encoding UTF8
    & $Python $checker $DbPath
    $verdict = $LASTEXITCODE
}
finally {
    Cleanup
}

exit $verdict
