# Creates .venv and installs requirements if needed, then launches PyJira (Windows PowerShell or PowerShell 7).
$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

$venvPython = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
$stamp = Join-Path $PSScriptRoot ".venv\.requirements-installed"

if (-not (Test-Path -LiteralPath $venvPython)) {
    $python = Get-Command python -ErrorAction SilentlyContinue
    if (-not $python) { $python = Get-Command py -ErrorAction SilentlyContinue }
    if (-not $python) { throw "Python 3.9 or later is required but was not found." }
    Write-Host "Creating virtual environment in .venv ..."
    & $python.Source -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw "Could not create the virtual environment." }
    Remove-Item -LiteralPath $stamp -ErrorAction SilentlyContinue
}

$requirements = Get-Item -LiteralPath (Join-Path $PSScriptRoot "requirements.txt")
if (-not (Test-Path -LiteralPath $stamp) -or $requirements.LastWriteTime -gt (Get-Item -LiteralPath $stamp).LastWriteTime) {
    Write-Host "Installing requirements ..."
    & $venvPython -m pip install -r requirements.txt
    if ($LASTEXITCODE -ne 0) { throw "Could not install requirements." }
    New-Item -ItemType File -Path $stamp -Force | Out-Null
}

& $venvPython main.py @args
exit $LASTEXITCODE
