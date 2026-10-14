# Convenience launcher for Windows.
#
# Run tamias from the repo root without remembering the venv path or the .\
# prefix PowerShell needs for local executables:
#
#   .\run.ps1 doctor
#   .\run.ps1 serve --provider openrouter --prices prices.simulated.toml --db requests.db
#   .\run.ps1 report --db demo/runs/routed-1.db --prices prices.openrouter-sim.toml
#   .\run.ps1 dashboard --db demo/runs/routed-1.db --prices prices.openrouter-sim.toml
#
# `serve` needs a destination: pass --upstream URL or --provider NAME (or set
# $TAMIAS_UPSTREAM / a config file). Only `run` has a built-in default.
#
# Any argument is forwarded verbatim to `python -m tamias.cli`.

param(
    [Parameter(ValueFromRemainingArguments = $true)][string[]]$TamiasArgs
)

$Python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path $Python)) {
    [Console]::Error.WriteLine("run.ps1: no venv python at $Python")
    [Console]::Error.WriteLine('run.ps1: create it first with:  py -3.11 -m venv .venv; .\.venv\Scripts\pip install -e ".[dev]"')
    exit 1
}

& $Python -m tamias.cli @TamiasArgs
exit $LASTEXITCODE
