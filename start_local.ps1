<#
.SYNOPSIS
Start AgentKernel-OS on loopback. Press Ctrl+C to stop both listeners.
.EXAMPLE
.\start_local.ps1 -NoBrowser -ApiPort 8000 -WebPort 5173
.EXAMPLE
.\start_local.ps1 -SkipInstall -SmokeTest
#>
[CmdletBinding()]
param(
    [switch] $SkipInstall,
    [switch] $NoBrowser,
    [switch] $SmokeTest,
    [ValidateRange(1, 65535)] [int] $ApiPort = 8000,
    [ValidateRange(1, 65535)] [int] $WebPort = 5173
)

$ErrorActionPreference = 'Stop'
Push-Location -LiteralPath $PSScriptRoot
try {
    $python = $null
    $localPython = if ($env:OS -eq 'Windows_NT') { '.venv\Scripts\python.exe' } else { '.venv/bin/python' }
    foreach ($candidate in @($localPython, 'python', 'py', 'python3')) {
        $command = Get-Command -Name $candidate -CommandType Application -ErrorAction SilentlyContinue |
            Select-Object -First 1
        if ($command) {
            & $command.Source -c 'import sys; sys.exit(sys.version_info < (3, 10))'
            if ($LASTEXITCODE -eq 0) {
                $python = $command.Source
                break
            }
        }
    }
    if (-not $python) { throw 'Install Python 3.10 or later and add it to PATH.' }

    $options = @('--api-port', $ApiPort, '--web-port', $WebPort)
    if ($SkipInstall) { $options += '--skip-install' }
    if ($NoBrowser) { $options += '--no-browser' }
    if ($SmokeTest) { $options += '--smoke-test' }
    & $python -m scripts.serve @options
    $code = $LASTEXITCODE
}
finally {
    Pop-Location
}
exit $code
