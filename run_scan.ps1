$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONUTF8 = '1'

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$ReportsDir = Join-Path $Root 'reports'
if (-not (Test-Path $ReportsDir)) {
    New-Item -ItemType Directory -Path $ReportsDir | Out-Null
}
$LogFile = Join-Path $ReportsDir 'last_run.log'
$Stamp = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'

Set-Location $Root
$Output = & python (Join-Path $Root 'scanner.py') --top 15 2>&1
$ExitCode = $LASTEXITCODE

@(
    "=== Bounty Scan @ $Stamp (exit=$ExitCode) ==="
    $Output
    ""
) | Out-File -FilePath $LogFile -Encoding utf8

$Output
if ($ExitCode -ne 0) {
    exit $ExitCode
}
