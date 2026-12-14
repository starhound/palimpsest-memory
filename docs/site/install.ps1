#requires -Version 5.1
# Save and review this file, then run .\install.ps1 in a terminal.
# -Doctor runs diagnostics instead of the wizard. No activation required.
[CmdletBinding()]
param([switch]$Doctor)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$revision = 'f1d24f62503c12cde576289832e7903a936ad6c4'
$digest = '8b8c0f557b3bb2cebceac465b22f23cc7a1b0bf34dd22ef9ad224046c5283b16'
$windowsHost = [IO.Path]::DirectorySeparatorChar -eq '\'
if (-not $env:LOCALAPPDATA -or -not [IO.Path]::IsPathRooted($env:LOCALAPPDATA) -or
    ($windowsHost -and $env:LOCALAPPDATA -notmatch '^[A-Za-z]:[\\/]')) {
    throw 'An absolute LOCALAPPDATA directory is required.'
}
$parent = Join-Path $env:LOCALAPPDATA 'Palimpsest'
if ((Test-Path -LiteralPath $parent) -and
    ((Get-Item -Force -LiteralPath $parent).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
    throw 'Refusing to install through a Palimpsest symlink or junction.'
}
$dest = Join-Path $parent 'cli'
if ($windowsHost) {
    $python = Join-Path $dest 'Scripts\python.exe'
    $cli = Join-Path $dest 'Scripts\palimpsest.exe'
} else {
    $python = Join-Path $dest 'bin/python'
    $cli = Join-Path $dest 'bin/palimpsest'
}
$resume = "& '" + $cli.Replace("'", "''") + "' setup"
if (Test-Path -LiteralPath $dest) {
    throw "Install directory already exists. Refusing to overwrite. To resume: $resume"
}
if (-not $Doctor -and [Console]::IsInputRedirected) {
    throw 'Run in a terminal for interactive setup, or use -Doctor.'
}

$launcher = $env:PYTHON
$options = @()
if (-not $launcher) {
    if (Get-Command py.exe -CommandType Application -ErrorAction SilentlyContinue) {
        $launcher = 'py.exe'
        $options = @('-3')
    } else {
        $launcher = 'python'
    }
}
$launcher = (Get-Command $launcher -CommandType Application | Select-Object -First 1).Source
& $launcher @options -I -c 'import sys; sys.exit(sys.version_info < (3, 10))'
if ($LASTEXITCODE -ne 0) { throw 'Install Python 3.10+ or set PYTHON to its full path.' }

# Atomic exclusive creation: never clean up an existing directory, even on a race.
& $launcher @options -I -c 'import os, sys; os.makedirs(sys.argv[1])' $dest
if ($LASTEXITCODE -ne 0) { throw 'Could not reserve a new install directory.' }
$installed = $false
try {
    $archive = Join-Path $dest 'source.tar.gz'
    Invoke-WebRequest -UseBasicParsing -MaximumRedirection 0 -TimeoutSec 180 -OutFile $archive `
        -Uri "https://codeload.github.com/starhound/palimpsest-memory/tar.gz/$revision"
    if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne $digest) {
        throw 'Palimpsest source checksum mismatch; refusing installation.'
    }
    & $launcher @options -I -m venv $dest
    if ($LASTEXITCODE -ne 0) { throw 'Could not create the Python environment.' }
    & $python -I -m pip --isolated --disable-pip-version-check --no-input --no-cache-dir install "${archive}[mcp,code,audit]"
    if ($LASTEXITCODE -ne 0) { throw 'Palimpsest package installation failed.' }
    Remove-Item -LiteralPath $archive -Force
    if (-not (Test-Path -LiteralPath $cli -PathType Leaf)) { throw 'Missing CLI after install.' }
    $installed = $true
} finally {
    if (-not $installed) { Remove-Item -LiteralPath $dest -Recurse -Force }
}

# Setup may record paths to this environment. Keep it even if setup is cancelled.
Write-Host "Return to setup: $resume"
Write-Warning 'Managed local MCP launcher installation and repair require a POSIX host (e.g. WSL).'
if ($Doctor) {
    & $cli setup --non-interactive doctor
} else {
    & $cli setup
}
if ($LASTEXITCODE -ne 0) { throw "Setup returned $LASTEXITCODE. The CLI remains installed." }
