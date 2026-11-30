$ErrorActionPreference = 'Stop'

$repoRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $repoRoot
$venvPath = Join-Path $repoRoot '.venv-dev'
$projectPython = Join-Path $venvPath 'Scripts\python.exe'
$basePython = $null

# Prefer the Python launcher because it resolves registered installations without
# relying on a stale PATH entry. Fall back to a direct Python executable.
$launcher = Get-Command py.exe -ErrorAction SilentlyContinue
if ($launcher) {
    $candidate = (& $launcher.Source -3.11 -c 'import sys; print(sys.executable)' 2>$null | Select-Object -Last 1)
    if ($LASTEXITCODE -eq 0 -and $candidate -and (Test-Path -LiteralPath $candidate)) {
        $basePython = $candidate.Trim()
    }
}

if (-not $basePython) {
    $pythonCommand = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($pythonCommand) {
        $candidate = $pythonCommand.Source
        $version = (& $candidate --version 2>&1 | Out-String).Trim()
        if ($LASTEXITCODE -eq 0 -and $version -match '^Python 3\.11\.') {
            $basePython = $candidate
        }
    }
}

if (-not $basePython) {
    $knownPython = 'C:\Users\katka\AppData\Local\Programs\Python\Python311\python.exe'
    if (Test-Path -LiteralPath $knownPython) {
        $basePython = $knownPython
    }
}

if (-not $basePython) {
    throw 'Python 3.11 was not found. Install Python 3.11 (or restore it to PATH), then rerun scripts\repair_venv.ps1. No environment was changed.'
}

$baseVersion = (& $basePython --version 2>&1 | Out-String).Trim()
if ($LASTEXITCODE -ne 0 -or $baseVersion -notmatch '^Python 3\.11\.') {
    throw "Expected Python 3.11, found '$baseVersion'. No environment was changed."
}
Write-Host "Using $baseVersion at $basePython"

$venvWorks = $false
if (Test-Path -LiteralPath $projectPython) {
    & $projectPython --version
    $venvWorks = $LASTEXITCODE -eq 0
}

if (-not $venvWorks) {
    if (Test-Path -LiteralPath $venvPath) {
        Write-Warning 'The .venv-dev interpreter is stale. Close processes using .venv-dev before repairing it.'
        & $basePython -m venv --upgrade $venvPath
    } else {
        & $basePython -m venv $venvPath
    }
    if ($LASTEXITCODE -ne 0) {
        throw 'Could not create or repair .venv-dev with Python 3.11. Confirm no process is using .venv-dev.'
    }
}

& $projectPython -m pip install -r requirements-dev.txt
if ($LASTEXITCODE -ne 0) {
    throw 'Development dependency installation failed. Check network access, then rerun this script.'
}

& $projectPython --version
if ($LASTEXITCODE -ne 0) {
    throw 'The .venv-dev interpreter did not start successfully.'
}
Write-Host '.venv-dev is ready. The existing .venv was not changed.'
