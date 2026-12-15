$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath (Split-Path -Parent $PSScriptRoot)
$env:PYTHONPATH = 'src;.'
$env:PYTHONIOENCODING = 'utf-8'
$logDirectory = Join-Path (Get-Location) 'outputs/india-market-audit'
New-Item -ItemType Directory -Path $logDirectory -Force | Out-Null
$logPath = Join-Path $logDirectory ('scheduler-{0}.log' -f (Get-Date -Format 'yyyy-MM-dd'))
$runLog = Join-Path $logDirectory ('run-{0}' -f (Get-Date -Format 'yyyy-MM-dd-HHmmss'))
$job = Start-Process -FilePath '.\.venv-dev\Scripts\python.exe' `
    -ArgumentList '-m', 'scripts.india_market_opportunity_audit' -WindowStyle Hidden -Wait -PassThru `
    -RedirectStandardOutput "$runLog.stdout" -RedirectStandardError "$runLog.stderr"
Add-Content -LiteralPath $logPath -Value ("{0:o} exit={1} logs={2}" -f (Get-Date), $job.ExitCode, (Split-Path -Leaf $runLog))
exit $job.ExitCode
