# Install only MailHub's private Agentctl runtime. Keep other products' CLI intact.
param(
    [string]$ReleaseDirectory,
    [string]$PythonExe = 'python',
    [switch]$VerifyOnly,
    [switch]$OfflineOnly
)
$ErrorActionPreference = "Stop"
$runtime = Join-Path (Split-Path $PSScriptRoot -Parent) "data\runtime"
$release = Join-Path $runtime "release-0.3.0b8"
$target = Join-Path $runtime "agentctl-0.3.0b8"
$wheel = "agentctl_core-0.3.0b8-py3-none-any.whl"
$files = @($wheel,"SHA256SUMS","release-manifest.json")
$source = if ($ReleaseDirectory) { $ReleaseDirectory } else { $release }
$missing = @($files | Where-Object { -not (Test-Path -LiteralPath (Join-Path $source $_) -PathType Leaf) })
if ($missing.Count) {
    $message = "Agentctl 0.3.0b8 missing in '$source': $($missing -join ', ')."
    if ($ReleaseDirectory -or $OfflineOnly) { throw "$message Supply the complete offline release directory." }
    if (-not (Get-Command gh -ErrorAction SilentlyContinue)) {
        throw "$message Provide -ReleaseDirectory or install GitHub CLI (gh) with read access to Jy027234/Agent."
    }
    $null = New-Item -ItemType Directory -Force -Path $release
    foreach ($file in $missing) {
        gh release download v0.3.0b8 --repo Jy027234/Agent --pattern $file --dir $release
        if ($LASTEXITCODE -ne 0) {throw "Could not obtain $file. Check gh auth status and read access to Jy027234/Agent or supply -ReleaseDirectory."}
    }
}
$hashes = Get-Content -LiteralPath (Join-Path $source "SHA256SUMS")
foreach ($file in @($wheel,"release-manifest.json")) {
    $digest = (Get-FileHash -LiteralPath (Join-Path $source $file) -Algorithm SHA256).Hash
    if ($hashes -notcontains "$digest  $file") {throw "Checksum mismatch: $file"}
}
$manifest = Get-Content -Raw -LiteralPath (Join-Path $source "release-manifest.json") | ConvertFrom-Json
if ($manifest.source.git_commit -ne 'f630267439961c6b689d82c75ace6bd0a6948820' -or $manifest.version -ne '0.3.0b8' -or $manifest.source.dirty -or
    ($manifest.artifacts | Where-Object file -eq $wheel).sha256 -ne '0bf6b03041bd3856dd93a235c1af890eb89f1d3eb5e1a5cdbb4e3eb9baa29680' -or
    (Get-FileHash -LiteralPath (Join-Path $source $wheel)).Hash -ne ($manifest.artifacts | Where-Object file -eq $wheel).sha256) {throw "Unexpected Agentctl release"}
if ($ReleaseDirectory) {
    # Keep launch independent of the installation media and of gh.
    $null = New-Item -ItemType Directory -Force -Path $release
    foreach ($file in $files) {
        $inputFile = Join-Path $source $file
        $cachedFile = Join-Path $release $file
        if (-not (Test-Path -LiteralPath $cachedFile)) {
            Copy-Item -LiteralPath $inputFile -Destination $cachedFile
        }
        if ((Get-FileHash -LiteralPath $cachedFile).Hash -ne (Get-FileHash -LiteralPath $inputFile).Hash) {
            throw "Agentctl cache conflicts with the verified release: $cachedFile. Preserve and move the conflicting file, then retry."
        }
    }
}
if ($VerifyOnly) { return }
if (-not (Test-Path -LiteralPath $target)) {
    & $PythonExe -I -m pip install --no-index --no-compile --no-deps --target $target (Join-Path $release $wheel)
    if ($LASTEXITCODE -ne 0) {throw "Agentctl installation failed"}
}
$env:PYTHONPATH = "$target;$env:PYTHONPATH"
& $PythonExe -c "import agentctl; from agentctl.frontdesk.coordinator import FrontdeskCoordinator; assert agentctl.__version__ == '0.3.0b8'; print('MailHub Frontdesk',agentctl.__version__)"
if ($LASTEXITCODE -ne 0) {throw "Agentctl runtime not usable"}
