<#
.SYNOPSIS
    Installs previewctl in editable mode (with dev dependencies), runs pytest,
    and verifies the previewctl CLI entrypoint.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\scripts\test-cli.ps1
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\scripts\test-cli.ps1 -SkipInstall
#>

[CmdletBinding()]
param(
    [switch]$SkipInstall,
    [string]$PythonExe = "python"
)

$ErrorActionPreference = "Stop"

$repoRoot = Split-Path -Parent $PSScriptRoot
$cliDir = Join-Path $repoRoot "cli"
$venvDir = Join-Path $cliDir ".venv"
$venvScripts = Join-Path $venvDir "Scripts"
$venvPython = Join-Path $venvScripts "python.exe"
$venvPreviewctl = Join-Path $venvScripts "previewctl.exe"
$testsDir = Join-Path $cliDir "tests"

function Invoke-Step {
    param(
        [string]$Label,
        [scriptblock]$Action
    )
    Write-Host "`n=== $Label ===" -ForegroundColor Cyan
    & $Action
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[FAIL] $Label exited with code $LASTEXITCODE" -ForegroundColor Red
        exit $LASTEXITCODE
    }
}

Push-Location $repoRoot
try {
    # 1. Create venv if missing
    if (-not (Test-Path $venvPython)) {
        Invoke-Step "Creating virtual environment at cli/.venv" {
            & $PythonExe -m venv $venvDir
        }
    }

    # 2. Repair pip inside venv if missing
    & $venvPython -m pip --version *> $null
    if ($LASTEXITCODE -ne 0) {
        Invoke-Step "Bootstrapping pip inside cli/.venv" {
            & $venvPython -m ensurepip --upgrade
        }
    }

    # 3. Install editable package with dev dependencies
    if (-not $SkipInstall) {
        Invoke-Step "Installing previewctl (editable + dev)" {
            & $venvPython -m pip install -e "cli[dev]"
        }
    }

    # 4. Run unit tests
    Invoke-Step "Running pytest on cli/tests" {
        & $venvPython -m pytest -v $testsDir
    }

    # 5. Verify CLI entrypoint
    Invoke-Step "Verifying previewctl --help" {
        & $venvPreviewctl --help
    }

    Write-Host "`n[PASS] previewctl install, tests, and CLI verification succeeded." -ForegroundColor Green
}
finally {
    Pop-Location
}