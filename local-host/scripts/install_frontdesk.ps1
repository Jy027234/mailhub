# Install only MailHub's private Agentctl runtime. Keep other products' CLI intact.
param(
    [string]$ReleaseDirectory,
    [string]$PythonExe = 'python',
    [switch]$VerifyOnly,
    [switch]$OfflineOnly,
    [switch]$PassThru
)
$ErrorActionPreference = 'Stop'
$localRoot = Split-Path $PSScriptRoot -Parent
$runtime = Join-Path $localRoot 'data\runtime'
$lock = Get-Content -Raw -LiteralPath (Join-Path $localRoot 'agentctl.lock.json') | ConvertFrom-Json
$version = $lock.version
$wheel = $lock.wheel
if ($version -isnot [string] -or $version -cnotmatch '\A[0-9][a-z0-9.]*([+][a-z0-9.]+)?\z' -or
    $wheel -isnot [string] -or $wheel -cne "agentctl_core-$version-py3-none-any.whl" -or
    $lock.sha256 -isnot [string] -or $lock.sha256 -cnotmatch '\A[a-f0-9]{64}\z') {
    throw 'Invalid agentctl.lock.json. Check the pinned version, wheel name and SHA-256.'
}
$release = Join-Path $runtime "release-$version"
$target = Join-Path $runtime "agentctl-$version"
$cachedFile = Join-Path $release $wheel

# Private builds are distributed offline. Keep -OfflineOnly for existing launchers.
if ($ReleaseDirectory) {
    $inputFile = Join-Path $ReleaseDirectory $wheel
    if (-not (Test-Path -LiteralPath $inputFile -PathType Leaf)) { throw "Missing Agentctl wheel: $inputFile" }
    if ((Get-FileHash -LiteralPath $inputFile -Algorithm SHA256).Hash -ne $lock.sha256) {
        throw "Checksum mismatch: $inputFile"
    }
    if (-not (Test-Path -LiteralPath $cachedFile)) {
        $null = New-Item -ItemType Directory -Force -Path $release
        Copy-Item -LiteralPath $inputFile -Destination $cachedFile
    }
}
if (-not (Test-Path -LiteralPath $cachedFile -PathType Leaf)) {
    throw "Missing Agentctl $version. Supply -ReleaseDirectory containing $wheel or cache it in '$release'."
}
if ((Get-FileHash -LiteralPath $cachedFile -Algorithm SHA256).Hash -ne $lock.sha256) {
    throw "Checksum mismatch in Agentctl cache: $cachedFile. Preserve and move the conflicting file, then retry."
}
if ($PassThru) { [pscustomobject]@{ Version = $version; Target = $target } }
if ($VerifyOnly) { return }
if (-not (Test-Path -LiteralPath $target)) {
    & $PythonExe -I -m pip install --disable-pip-version-check --no-index --no-compile --no-deps --target $target $cachedFile
    if ($LASTEXITCODE -ne 0) {throw "Agentctl installation failed"}
}
& $PythonExe -I -B -c "import sys,pathlib; sys.path.insert(0,sys.argv[1]); import agentctl; from agentctl.frontdesk.coordinator import FrontdeskCoordinator; print('MailHub Frontdesk',agentctl.__version__); sys.exit(agentctl.__version__ != sys.argv[2] or not pathlib.Path(agentctl.__file__).resolve().is_relative_to(pathlib.Path(sys.argv[1]).resolve()))" $target $version
if ($LASTEXITCODE -ne 0) {throw "Agentctl runtime not usable: expected $version in $target"}
$env:PYTHONPATH = "$target;$env:PYTHONPATH"
