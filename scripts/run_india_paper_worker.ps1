param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('validate', 'start', 'restart-after-close')]
    [string]$Mode,
    [ValidateSet(8002, 8004)]
    [int]$Port,
    [string]$Session
)

$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath (Split-Path -Parent $PSScriptRoot)
$env:PYTHONPATH = 'src;.'
$env:PYTHONIOENCODING = 'utf-8'
$arguments = @('-m', 'scripts.india_paper_worker_profiles', $Mode)
if ($Port) { $arguments += @('--port', [string]$Port) }
if ($Session) { $arguments += @('--session', $Session) }
& .\.venv-dev\Scripts\python.exe @arguments
exit $LASTEXITCODE
