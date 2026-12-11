<#
.SYNOPSIS
  Windows development wrapper for dev-orchestra 2.0.
.DESCRIPTION
  Locates the repository root relative to this script and runs the Python entry
  point with the first Python 3.11+ interpreter found on PATH. Named apart from
  the 1.x `dev-orchestra.ps1` so both can be on PATH.
#>
[CmdletBinding()]
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$Rest
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$entry = Join-Path $root 'scripts/dev_orchestra2.py'

# `python` before `python3` here, which is the opposite of the POSIX
# wrapper: on Windows a `python3` on PATH is usually the Store's app execution
# alias, which opens the Microsoft Store instead of running anything. `py` is
# the launcher a python.org install ships.
# A name that runs an older Python is passed over rather than run: the next one
# may well be a newer one.
function Test-Python([string]$Path) {
    try {
        & $Path -c 'import sys; sys.exit(sys.version_info < (3, 11))' *> $null
        return $LASTEXITCODE -eq 0
    }
    catch { return $false }
}

$python = $null
foreach ($candidate in @('python', 'py', 'python3')) {
    $found = Get-Command $candidate -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($found -and (Test-Python $found.Source)) { $python = $found.Source; break }
}
if (-not $python) {
    Write-Error 'dev-orchestra2: no Python 3.11+ was found on PATH'
    exit 127
}

& $python $entry @Rest
exit $LASTEXITCODE
