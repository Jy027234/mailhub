# Install only MailHub's private Agentctl runtime. Keep other products' CLI intact.
$ErrorActionPreference = "Stop"
$runtime = Join-Path $PSScriptRoot "..\data\runtime"
$release = Join-Path $runtime "release-0.3.0b8"
$target = Join-Path $runtime "agentctl-0.3.0b8"
$wheel = "agentctl_core-0.3.0b8-py3-none-any.whl"
foreach ($file in @($wheel,"SHA256SUMS","release-manifest.json")) {
    if (-not (Test-Path -LiteralPath (Join-Path $release $file))) {
        gh release download v0.3.0b8 --repo Jy027234/Agent --pattern $file --dir $release
        if ($LASTEXITCODE -ne 0) {throw "Could not obtain $file from the private Agentctl release"}
    }
}
$hashes = Get-Content -LiteralPath (Join-Path $release "SHA256SUMS")
foreach ($file in @($wheel,"release-manifest.json")) {
    $digest = (Get-FileHash -LiteralPath (Join-Path $release $file) -Algorithm SHA256).Hash
    if ($hashes -notcontains "$digest  $file") {throw "Checksum mismatch: $file"}
}
$manifest = Get-Content -Raw -LiteralPath (Join-Path $release "release-manifest.json") | ConvertFrom-Json
if ($manifest.source.git_commit -ne 'f630267439961c6b689d82c75ace6bd0a6948820' -or $manifest.version -ne '0.3.0b8' -or $manifest.source.dirty -or
    ($manifest.artifacts | Where-Object file -eq $wheel).sha256 -ne '0bf6b03041bd3856dd93a235c1af890eb89f1d3eb5e1a5cdbb4e3eb9baa29680' -or
    (Get-FileHash -LiteralPath (Join-Path $release $wheel)).Hash -ne ($manifest.artifacts | Where-Object file -eq $wheel).sha256) {throw "Unexpected Agentctl release"}
if (-not (Test-Path -LiteralPath $target)) {
    python -m pip install --no-index --no-compile --no-deps --target $target (Join-Path $release $wheel)
    if ($LASTEXITCODE -ne 0) {throw "Agentctl installation failed"}
}
$env:PYTHONPATH = "$target;$env:PYTHONPATH"
python -c "import agentctl; from agentctl.frontdesk.coordinator import FrontdeskCoordinator; assert agentctl.__version__ == '0.3.0b8'; print('MailHub Frontdesk',agentctl.__version__)"
if ($LASTEXITCODE -ne 0) {throw "Agentctl runtime not usable"}
