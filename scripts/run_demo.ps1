<#
.SYNOPSIS
  Presenter automation for docs/DEMO_VIDEO.md - runs the safe, no-download
  demo commands with pauses between steps. Nothing here downloads data.
.EXAMPLE
  .\scripts\run_demo.ps1
  .\scripts\run_demo.ps1 -NoPause
  .\scripts\run_demo.ps1 -Step tests,silver
#>
param(
    [switch]$NoPause,
    [string]$Step = "config,gfs-plan,silver-help,gold-help,tests"
)
$Selected = @(($Step -split ",") | ForEach-Object { $_.Trim() } | Where-Object { $_ })

$ErrorActionPreference = "Continue"
Set-Location (Join-Path $PSScriptRoot "..")

# Pick the venv python if present, else PATH python.
$py = if (Test-Path ".venv\Scripts\python.exe") { ".\.venv\Scripts\python.exe" } else { "python" }
$env:PYTHONPATH = "$PWD\src"

function Pause-Step([string]$label) {
    if (-not $NoPause) { Read-Host "[$label] press Enter to continue (Ctrl+C to stop)" | Out-Null }
}
function Invoke-DemoStep([string]$name, [string]$title, [scriptblock]$cmd) {
    if ($Selected -notcontains $name) { return }
    Write-Host "`n=== $name - $title ===" -ForegroundColor Cyan
    & $cmd
    Pause-Step $name
}

Write-Host "India Weather Intelligence Platform - demo steps (safe, no downloads)" -ForegroundColor Green
Write-Host "Python: $py   PYTHONPATH: $env:PYTHONPATH"

Invoke-DemoStep "config" "Configuration is the contract (states + 168h window)" {
    & $py -c "from india_weather.config import load_settings; s = load_settings(); print('States:', s.state_codes); print('Window:', s.start_utc, '->', s.end_utc); print('Expected hours:', s.expected_hours)"
}

Invoke-DemoStep "gfs-plan" "Bronze plan without downloading (NOAA GFS)" {
    & $py -m india_weather.ingestion.gfs_ingestor --dry-run --states MH --max-lead 6
}

Invoke-DemoStep "silver-help" "Silver CLI (ERA5/GFS -> standardized hourly Parquet)" {
    & $py -m india_weather.processing.silver --help
    & $py -m india_weather.processing.silver --dry-run
}

Invoke-DemoStep "gold-help" "Geospatial Gold CLI (grid -> district/state Parquet)" {
    & $py -m india_weather.geospatial.pipeline --help
}

Invoke-DemoStep "tests" "Full offline test suite" {
    & $py -m pytest -q
}

Write-Host "`nDemo steps done. For live data, run the commands in docs/DEMO_VIDEO.md Scene 4-6." -ForegroundColor Green
