#requires -Version 5.1
# Save and review this file, then run .\install.ps1 in a terminal.
# -Doctor runs diagnostics instead of the wizard. No activation required.
[CmdletBinding()]
param([switch]$Doctor, [switch]$Minimal, [switch]$AcceptLegacySubset, [switch]$SideBySide)
# Profile-aware sources: default installs palimpsest-memory[all]; -Minimal opts out explicitly ([minimal], base package only).
# Legacy sources (pin predates profiles): -Minimal is refused, and the default is refused unless -AcceptLegacySubset,
# which installs only the legacy subset and records 'legacy-subset', never 'full'.

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$revision = '7dbec4b57056df4579cb3381a210b377cfdb2113'
$digest = 'ec92503a40ba5104d7a4a9ff6f61d21bc0aee7f4191f3b5522a731b530547548'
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
$dest = Join-Path $parent $(if ($SideBySide) { 'cli-next' } else { 'cli' })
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
$extras = if ($Minimal) { '[minimal]' } else { '[all]' }
$profile = if ($Minimal) { 'minimal' } else { 'full' }
try {
    $archive = Join-Path $dest 'source.tar.gz'
    Invoke-WebRequest -UseBasicParsing -MaximumRedirection 0 -TimeoutSec 180 -OutFile $archive `
        -Uri "https://codeload.github.com/starhound/palimpsest-memory/tar.gz/$revision"
    if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne $digest) {
        throw 'Palimpsest source checksum mismatch; refusing installation.'
    }
    # Profile guard (after the digest check, before any environment exists).
    # Profile-aware archives declare the explicit empty "minimal" extra in pyproject.toml.
    $probe = @'
import re, sys, tarfile
with tarfile.open(sys.argv[1]) as t:
    m = [i for i in t.getmembers() if i.isfile() and i.name.count('/') == 1 and i.name.endswith('/pyproject.toml')]
    ok = len(m) == 1 and re.search(r'(?m)^minimal\s*=', t.extractfile(m[0]).read().decode('utf-8', 'replace'))
sys.exit(0 if ok else 1)
'@
    & $launcher @options -I -c $probe $archive
    if ($LASTEXITCODE -ne 0) {
        if ($Minimal) { throw 'Refusing install: the pinned source predates the minimal profile and would ignore -Minimal. Nothing was installed.' }
        if (-not $AcceptLegacySubset) { throw 'Refusing install: the pinned source predates the full profile and installs only [mcp,code,audit], not every supported extra. Nothing was installed. To accept that subset, rerun with -AcceptLegacySubset.' }
        Write-Warning 'Legacy source: installing the [mcp,code,audit] subset. This is NOT the full profile.'
        $extras = '[mcp,code,audit]'
        $profile = 'legacy-subset'
    }
    & $launcher @options -I -m venv $dest
    if ($LASTEXITCODE -ne 0) { throw 'Could not create the Python environment.' }
    & $python -I -m pip --isolated --disable-pip-version-check --no-input --no-cache-dir install --only-binary=cryptography,pymongo,numpy,onnxruntime,tokenizers,tree-sitter,tree-sitter-javascript,tree-sitter-typescript,tree-sitter-go,tree-sitter-rust,tree-sitter-java "${archive}$extras"
    if ($LASTEXITCODE -ne 0) { throw 'Palimpsest package installation failed. Full install needs prebuilt wheels for every dependency; rerun with -Minimal for the base package only.' }
    Set-Content -LiteralPath (Join-Path $dest 'palimpsest-install-profile') -Value $profile -Encoding ascii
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
