# Windows (PowerShell) port of demo/run_arm.sh.
#
# Run one demo arm -- baseline (shadow, no cheap model) or routed (shadow, with
# a cheap model configured) -- end to end, with no bash required.
#
#   powershell -ExecutionPolicy Bypass -File demo\run_arm.ps1 <baseline|routed> <n> [--dry-run] [--force]
#
# In the 0.1.0a4 alpha tamias cannot rewrite provider requests: `active` routing
# is rejected.  Both arms therefore run under `--router-mode shadow`, which
# records what the router *would* do without touching the bytes.  `baseline`
# configures no cheap model, so nothing can switch; `routed` configures one, so
# SWITCH decisions are recorded.  Neither arm changes the model the upstream
# runs.  What differs is only the router's recorded intent.
#
# Runs are non-destructive by default: if the target .db or .json already
# exists the script refuses to overwrite it unless --force is given.  This
# protects the committed evidence under demo/runs/ from a rehearsal.
#
# The behaviour is deliberately identical to run_arm.sh.  The only platform
# differences are mechanical: the venv python lives in .venv\Scripts\python.exe,
# the task project is generated under %TEMP%, and background processes are
# started and stopped by recorded PID with Start-Process / Stop-Process.

$ErrorActionPreference = 'Stop'

$ArgList = @($args)

function Show-Usage {
    [Console]::Error.WriteLine('usage: demo\run_arm.ps1 <baseline|routed> <n> [--dry-run] [--force]')
    [Console]::Error.WriteLine('  --dry-run  use the mock upstream; no key, no network, no agent')
    [Console]::Error.WriteLine('  --force    overwrite an existing demo\runs\<arm>-<n>.{db,json}')
    [Console]::Error.WriteLine('  -h, --help print this message')
}

function Die([string]$Message) {
    [Console]::Error.WriteLine("run_arm: $Message")
    Cleanup
    exit 1
}

# --------------------------------------------------------------------------
# Arguments
# --------------------------------------------------------------------------

foreach ($a in $ArgList) {
    if ($a -eq '-h' -or $a -eq '--help') {
        Show-Usage
        exit 0
    }
}

$Positional = @($ArgList | Where-Object { $_ -notin @('--dry-run', '--force', '-h', '--help') })
$Arm = if ($Positional.Count -ge 1) { $Positional[0] } else { '' }
$N = if ($Positional.Count -ge 2) { $Positional[1] } else { '' }
$DryRun = $ArgList -contains '--dry-run'
$Force = $ArgList -contains '--force'

if ($Arm -eq '' -or $N -eq '') {
    Show-Usage
    exit 2
}
if ($Arm -ne 'baseline' -and $Arm -ne 'routed') {
    Die "unknown arm '$Arm': expected baseline or routed"
}
if ($N -notmatch '^[0-9]+$') {
    Die "run number '$N' must be a positive integer"
}
if ([int]$N -lt 1) {
    Die "run number '$N' must be 1 or more"
}

# --------------------------------------------------------------------------
# Paths and interpreter
# --------------------------------------------------------------------------

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$DemoDir = Join-Path $RepoRoot 'demo'
$RunsDir = Join-Path $DemoDir 'runs'
$TaskDir = Join-Path $env:TEMP 'tamias-demo-task'
$Config = Join-Path $DemoDir 'config.env'

$Python = Join-Path $RepoRoot '.venv\Scripts\python.exe'
if (-not (Test-Path $Python)) {
    $PosixPython = Join-Path $RepoRoot '.venv/bin/python'
    if (Test-Path $PosixPython) { $Python = $PosixPython }
}
if (-not (Test-Path $Python)) {
    Die "no venv python at $RepoRoot\.venv\Scripts\python.exe"
}
if (-not (Test-Path $Config)) {
    Die "no $Config; copy demo\config.env.example to demo\config.env"
}

$ProxyPort = 8000
$MockPort = 9001
$AgentTimeout = 900
$TaskTimeout = 120
$ClientTimeout = 180
$PytestTimeout = 300

# The two real OpenRouter ids priced by prices.openrouter-sim.toml.
$SimStrong = 'nvidia/nemotron-3-ultra-550b-a55b:free'
$SimCheap = 'nvidia/nemotron-3.5-lightning:free'
$SimPrices = 'prices.openrouter-sim.toml'

# --------------------------------------------------------------------------
# Process helpers
# --------------------------------------------------------------------------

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

# Quote one argument for the Windows command line, following the rules the C
# runtime uses (subprocess.list2cmdline).  Needed because repo paths contain
# spaces and Start-Process otherwise splits them.
function Quote-Arg([string]$Value) {
    if ($Value -ne '' -and $Value -notmatch '[ \t"]') { return $Value }
    $sb = New-Object System.Text.StringBuilder
    [void]$sb.Append('"')
    $backslashes = 0
    foreach ($ch in $Value.ToCharArray()) {
        if ($ch -eq '\') { $backslashes++; continue }
        if ($ch -eq '"') {
            [void]$sb.Append('\' * ($backslashes * 2 + 1))
            [void]$sb.Append('"')
            $backslashes = 0
            continue
        }
        if ($backslashes -gt 0) { [void]$sb.Append('\' * $backslashes); $backslashes = 0 }
        [void]$sb.Append($ch)
    }
    if ($backslashes -gt 0) { [void]$sb.Append('\' * ($backslashes * 2)) }
    [void]$sb.Append('"')
    return $sb.ToString()
}

function Format-CommandLine([string[]]$Parts) {
    return (($Parts | ForEach-Object { Quote-Arg $_ }) -join ' ')
}

function Test-Port([int]$Port) {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $iar = $client.BeginConnect('127.0.0.1', $Port, $null, $null)
        if ($iar.AsyncWaitHandle.WaitOne(200)) {
            $client.EndConnect($iar)
            return $true
        }
        return $false
    } catch {
        return $false
    } finally {
        $client.Close()
    }
}

function Wait-ForPort([int]$Port) {
    for ($i = 0; $i -lt 100; $i++) {
        if (Test-Port $Port) { return $true }
        Start-Sleep -Milliseconds 100
    }
    return $false
}

function Start-Background([string[]]$Parts, [string]$OutLog, [string]$ErrLog) {
    return Start-Process -FilePath $Python -ArgumentList (Format-CommandLine $Parts) `
        -WorkingDirectory $RepoRoot -NoNewWindow -PassThru `
        -RedirectStandardOutput $OutLog -RedirectStandardError $ErrLog
}

function Show-Tail([string[]]$LogFiles, [int]$Lines = 20) {
    foreach ($f in $LogFiles) {
        if (Test-Path $f) {
            [Console]::Error.WriteLine("--- $f ---")
            Get-Content -Path $f -Tail $Lines | ForEach-Object { [Console]::Error.WriteLine($_) }
        }
    }
}

# Run a process to completion, killing it if it outlives the timeout.
# Returns $null on timeout, else the integer exit code.  Uses the .NET API
# rather than Start-Process because Start-Process -PassThru leaves ExitCode
# empty on Windows PowerShell 5.1.
function Invoke-Process([string]$FilePath, [string[]]$Parts, [int]$TimeoutSeconds, [string]$WorkDir) {
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $FilePath
    $psi.Arguments = Format-CommandLine $Parts
    $psi.WorkingDirectory = $WorkDir
    $psi.UseShellExecute = $false
    $proc = [System.Diagnostics.Process]::Start($psi)
    if (-not $proc.WaitForExit($TimeoutSeconds * 1000)) {
        try { $proc.Kill() } catch {}
        return $null
    }
    return $proc.ExitCode
}

# --------------------------------------------------------------------------
# Load demo\config.env (KEY=value, no spaces around '=')
# --------------------------------------------------------------------------

Get-Content -Path $Config | ForEach-Object {
    $line = $_.Trim()
    if ($line -eq '' -or $line.StartsWith('#')) { return }
    $eq = $line.IndexOf('=')
    if ($eq -lt 1) { return }
    $key = $line.Substring(0, $eq).Trim()
    $val = $line.Substring($eq + 1)
    Set-Item -Path "Env:$key" -Value $val
}

if (-not $env:STRONG_MODEL) { $env:STRONG_MODEL = $SimStrong }
if (-not $env:CHEAP_MODEL) { $env:CHEAP_MODEL = $SimCheap }
if (-not $env:UPSTREAM) { $env:UPSTREAM = 'https://openrouter.ai/api' }
if ($null -eq $env:EFFORT_POLICY) { $env:EFFORT_POLICY = '' }
if (-not $env:PRICES) { $env:PRICES = $SimPrices }

if ($DryRun) {
    # Rehearsal against the mock upstream, whatever config.env says about the
    # real world.  Prices and models must agree, or rows come out UNKNOWN.
    $env:PRICES = $SimPrices
    $env:STRONG_MODEL = $SimStrong
    $env:CHEAP_MODEL = $SimCheap
    $env:UPSTREAM = "http://127.0.0.1:$MockPort"
}

$DB = Join-Path $RunsDir "$Arm-$N.db"
$JSON = Join-Path $RunsDir "$Arm-$N.json"

# Non-destructive by default: the runs under demo/runs/ are committed evidence,
# so a rehearsal must not silently replace them.  --force is the explicit opt-in.
if (-not $Force) {
    foreach ($existing in @($DB, $JSON)) {
        if (Test-Path $existing) {
            Die "$existing exists; pass --force to overwrite (or pick another <n>)"
        }
    }
}

# A stale listener on the proxy port is worse than a plain failure: our own
# serve would die with "address already in use" but the port would still accept
# connections, so the readiness check below would report success and the run
# would quietly talk to the wrong proxy and log to the wrong database.
if (Test-Port $ProxyPort) {
    Die "port $ProxyPort is already in use; stop that listener first (Get-NetTCPConnection -LocalPort $ProxyPort) and retry"
}

# --------------------------------------------------------------------------
# 1. The task project
# --------------------------------------------------------------------------

New-Item -ItemType Directory -Force -Path $RunsDir | Out-Null
if (Test-Path $TaskDir) { Remove-Item -Recurse -Force $TaskDir }

$made = Invoke-Process -FilePath $Python -Parts @("$DemoDir\make_task.py", '--out', $TaskDir) `
    -TimeoutSeconds $TaskTimeout -WorkDir $RepoRoot
if ($null -eq $made -or $made -ne 0) {
    Die 'make_task.py failed or timed out'
}

# The prompt the agent is given: the template with {PYTEST} replaced by the
# absolute command that runs *this* repo's pytest against the task project.
$PytestCmd = "$Python -m pytest -q"
$Template = [System.IO.File]::ReadAllText((Join-Path $DemoDir 'TASK_PROMPT.txt'))
$Prompt = $Template.Replace('{PYTEST}', $PytestCmd)
$PromptFile = Join-Path $TaskDir 'prompt.txt'
[System.IO.File]::WriteAllText($PromptFile, $Prompt, (New-Object System.Text.UTF8Encoding($false)))
if (-not (Test-Path $PromptFile) -or (Get-Item $PromptFile).Length -eq 0) {
    Die 'prompt.txt is empty'
}

$ModeWord = if ($DryRun) { '(dry run)' } else { '(live)' }
Write-Host "== $Arm $N $ModeWord"
Write-Host "   task     $TaskDir"
Write-Host "   db       $DB"
Write-Host "   prices   $env:PRICES"
Write-Host "   models   strong=$env:STRONG_MODEL  cheap=$env:CHEAP_MODEL"
Write-Host "   upstream $env:UPSTREAM"
Write-Host '   note     0.1.0a4 does not rewrite requests; both arms run shadow.'
if ($Arm -eq 'routed') {
    Write-Host '            routed records SWITCH decisions; no provider request changes.'
}

# --------------------------------------------------------------------------
# 2. The proxy
# --------------------------------------------------------------------------

if (Test-Path $DB) { Remove-Item -Force $DB }

# The dry run's upstream is the test suite's own mock, served over a real socket.
if ($DryRun) {
    if (Test-Port $MockPort) {
        Die "port $MockPort is already in use; stop that listener first (Get-NetTCPConnection -LocalPort $MockPort) and retry"
    }
    Write-Host "   starting mock upstream on port $MockPort"
    $script:MockProcess = Start-Background `
        -Parts @('-m', 'uvicorn', '--factory', 'tests.mock_upstream:create_mock_upstream', '--host', '127.0.0.1', '--port', "$MockPort", '--log-level', 'warning') `
        -OutLog (Join-Path $RunsDir "$Arm-$N.mock.log") `
        -ErrLog (Join-Path $RunsDir "$Arm-$N.mock.err.log")
    if (-not (Wait-ForPort $MockPort)) { Die "mock upstream never listened on $MockPort" }
}

# Both arms run shadow.  baseline configures no cheap model, so nothing can
# switch and every decision is STAY with no target.  routed configures one.
if ($Arm -eq 'baseline') {
    $ServeArgs = @('-m', 'tamias.cli', 'serve', '--upstream', $env:UPSTREAM, '--prices', $env:PRICES, '--db', $DB, '--host', '127.0.0.1', '--port', "$ProxyPort", '--router-mode', 'shadow', '--inject-usage')
} else {
    $ServeArgs = @('-m', 'tamias.cli', 'serve', '--upstream', $env:UPSTREAM, '--prices', $env:PRICES, '--db', $DB, '--host', '127.0.0.1', '--port', "$ProxyPort", '--router-mode', 'shadow', '--cheap-model', $env:CHEAP_MODEL, '--strong-model', $env:STRONG_MODEL, '--inject-usage')
    if ($env:EFFORT_POLICY) { $ServeArgs += @('--effort-policy', $env:EFFORT_POLICY) }
}

$ServeOut = Join-Path $RunsDir "$Arm-$N.serve.log"
$ServeErr = Join-Path $RunsDir "$Arm-$N.serve.err.log"
Write-Host "   tamias serve $($ServeArgs -join ' ')"
$script:ProxyProcess = Start-Background -Parts $ServeArgs -OutLog $ServeOut -ErrLog $ServeErr

# Wait for the proxy: it must still be alive and accepting connections.
$proxyUp = $false
for ($i = 0; $i -lt 100; $i++) {
    if ($script:ProxyProcess.HasExited) { break }
    if (Test-Port $ProxyPort) { $proxyUp = $true; break }
    Start-Sleep -Milliseconds 100
}
if (-not $proxyUp) {
    [Console]::Error.WriteLine('run_arm: proxy did not come up; last log lines:')
    Show-Tail @($ServeErr, $ServeOut)
    Die "proxy never listened on $ProxyPort"
}
Write-Host "   proxy up (pid $($script:ProxyProcess.Id))"

$StartedAt = Get-Date

# --------------------------------------------------------------------------
# 3. The work
# --------------------------------------------------------------------------

if ($DryRun) {
    Write-Host '   sending the 12-request dry-run session'
    $clientCode = Invoke-Process -FilePath $Python `
        -Parts @("$DemoDir\dry_run_client.py", '--proxy', "http://127.0.0.1:$ProxyPort", '--model', $env:STRONG_MODEL, '--session', "demo-$Arm-$N") `
        -TimeoutSeconds $ClientTimeout -WorkDir $RepoRoot
    if ($null -eq $clientCode -or $clientCode -ne 0) {
        Die 'dry-run client failed or timed out'
    }
} else {
    # Never print, echo or expand the key: only whether it is there.
    if ($env:OPENROUTER_API_KEY) {
        Write-Host '   key set'
    } else {
        Write-Host '   key missing'
        Die 'OPENROUTER_API_KEY is not set; see demo/RUNBOOK.md step 3'
    }

    $OpenCodeConfig = [ordered]@{
        '$schema' = 'https://opencode.ai/config.json'
        provider  = [ordered]@{
            tamias = [ordered]@{
                npm     = '@ai-sdk/openai-compatible'
                name    = 'tamias (local proxy)'
                options = [ordered]@{
                    baseURL = "http://127.0.0.1:$ProxyPort/v1"
                    apiKey  = '{env:OPENROUTER_API_KEY}'
                }
                models  = [ordered]@{
                    ($env:STRONG_MODEL) = [ordered]@{ name = 'strong' }
                    ($env:CHEAP_MODEL)  = [ordered]@{ name = 'cheap' }
                }
            }
        }
        model = "tamias/$($env:STRONG_MODEL)"
    }
    ($OpenCodeConfig | ConvertTo-Json -Depth 10) | Set-Content -Path (Join-Path $TaskDir 'opencode.json') -Encoding UTF8

    Write-Host "   opencode run --auto (timeout ${AgentTimeout}s)"
    $OpenCode = Get-Command opencode -ErrorAction SilentlyContinue
    if ($null -ne $OpenCode) {
        $agentPrompt = [System.IO.File]::ReadAllText($PromptFile)
        $agentCode = Invoke-Process -FilePath $OpenCode.Source -Parts @('run', '--auto', $agentPrompt) `
            -TimeoutSeconds $AgentTimeout -WorkDir $TaskDir
        if ($null -eq $agentCode -or $agentCode -ne 0) {
            Write-Host '   opencode exited non-zero; recording tests_passed=false'
        }
    } else {
        Write-Host '   opencode not found on PATH; recording tests_passed=false'
    }
}

# --------------------------------------------------------------------------
# 4. Score the task
# --------------------------------------------------------------------------

Write-Host "   running the task's pytest"
$TestsPassed = $false
$pytestCode = Invoke-Process -FilePath $Python -Parts @('-m', 'pytest', '-q') `
    -TimeoutSeconds $PytestTimeout -WorkDir $TaskDir
if ($pytestCode -eq 0) { $TestsPassed = $true }

$WallSeconds = [int]((Get-Date) - $StartedAt).TotalSeconds

# --------------------------------------------------------------------------
# 5. Stop the proxy, by the PID we recorded at step 2
# --------------------------------------------------------------------------

if ($null -ne $script:ProxyProcess -and -not $script:ProxyProcess.HasExited) {
    Write-Host "   stopping proxy (pid $($script:ProxyProcess.Id))"
    Stop-Process -Id $script:ProxyProcess.Id -Force -ErrorAction SilentlyContinue
}
$script:ProxyProcess = $null

# --------------------------------------------------------------------------
# 6. Record the run
# --------------------------------------------------------------------------

$Document = [ordered]@{
    arm          = $Arm
    n            = [int]$N
    dry_run      = [bool]$DryRun
    tests_passed = [bool]$TestsPassed
    wall_seconds = $WallSeconds
    models       = [ordered]@{ strong = $env:STRONG_MODEL; cheap = $env:CHEAP_MODEL }
    price_sheet  = $env:PRICES
    db           = $DB
}

($Document | ConvertTo-Json -Depth 10) | Set-Content -Path $JSON -Encoding UTF8
Write-Host "   wrote $JSON"
Write-Host "   arm=$Arm n=$N dry_run=$($Document.dry_run) tests_passed=$($Document.tests_passed) wall=${WallSeconds}s"

Write-Host '== done'
Cleanup
