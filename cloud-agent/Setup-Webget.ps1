# Offline only. Use the same Python 3.9+ interpreter as the browser worker.
param(
    [switch]$Check,
    [string]$Python = 'python.exe'
)

$ErrorActionPreference = 'Stop'
$installer = Join-Path $PSScriptRoot 'setup_webget.py'
$arguments = @('-I', '-B', $installer)
if ($Check) { $arguments += '--check' }
& $Python @arguments
if ($LASTEXITCODE -ne 0) { throw "webget setup failed (exit $LASTEXITCODE)" }
