<#
.SYNOPSIS
Run isolated camera distribution tests and save JSON evidence.
.EXAMPLE
.\run_camera_tests.ps1
.EXAMPLE
.\run_camera_tests.ps1 -Suite cluster
.NOTES
Uses simulated workers and an accelerated clock. No production service is stopped.
Reports: artifacts/camera-tests/<UTC timestamp>/report.json
#>
[CmdletBinding()]
param(
    [ValidateSet('all', 'cluster', 'ai')]
    [string]$Suite = 'all',
    [string]$PythonPath,
    [string]$OutputDirectory
)

$ErrorActionPreference = 'Stop'
if (-not $PythonPath) {
    $PythonPath = Join-Path $PSScriptRoot '.venv/Scripts/python.exe'
}
if (-not (Test-Path -LiteralPath $PythonPath -PathType Leaf)) {
    throw 'Python was not found. Pass -PythonPath with the interpreter containing the service dependencies.'
}
$runnerPath = Join-Path $PSScriptRoot 'tools/run_camera_tests.py'
$runnerArguments = @($runnerPath, '--suite', $Suite)
if ($OutputDirectory) {
    $runnerArguments += @('--output-dir', $OutputDirectory)
}
& $PythonPath @runnerArguments
exit $LASTEXITCODE
