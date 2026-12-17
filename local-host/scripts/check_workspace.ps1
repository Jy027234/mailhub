# Offline, read-only verification. No service, database, .env or package downloads.
param([switch]$RequireParseCore, [string]$PendingMarker, [switch]$SourceCheckout)
$ErrorActionPreference = 'Stop'
$localRoot = Split-Path $PSScriptRoot -Parent
$runtime = Join-Path $localRoot 'data\runtime'
$workspace = Join-Path $runtime 'workspace'
$python = Join-Path $workspace 'venv\Scripts\python.exe'
$ready = Join-Path $workspace 'ready'
$extraPaths = @()
if ($SourceCheckout) {
    if ($PendingMarker) { throw 'Source checkout mode cannot validate an installation marker.' }
    $python = 'python'
    $projectRoot = Split-Path $localRoot -Parent
    $extraPaths = @((Join-Path $projectRoot 'packages\mailhub\src'), (Join-Path $projectRoot 'apps\bff\src'))
    $marker = 'ready'
} elseif ((-not $PendingMarker -and -not (Test-Path -LiteralPath $ready -PathType Leaf)) -or -not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Workspace runtime missing. Run install_workspace.ps1.'
} else {
    $marker = if ($PendingMarker) { $PendingMarker } else { (Get-Content -Raw -LiteralPath $ready).Trim() }
}
$webArgs = @()
if ($marker -match '^web:([a-f0-9]{64})$') { $webArgs = @($Matches[1]) }
elseif ($marker -ne 'ready') { throw 'Invalid workspace installation marker.' }
& $python -I -B (Join-Path $PSScriptRoot 'verify_web.py') @webArgs
if ($LASTEXITCODE -ne 0) { throw 'Workspace UI check failed.' }
$agent = & (Join-Path $PSScriptRoot 'install_frontdesk.ps1') -VerifyOnly -OfflineOnly -PassThru
if (-not $SourceCheckout) {
    & $python -I -B -m pip check
    if ($LASTEXITCODE -ne 0) { throw 'Workspace dependency check failed.' }
} else {
    Write-Host 'Source checkout: checking host imports with system Python, not the installed workspace venv.'
}
& $python -I -B -c "import sys,pathlib; sys.path[:0]=sys.argv[2:]; import agentctl,uvicorn,local_host.app,local_host.broker; from agentctl.frontdesk.coordinator import FrontdeskCoordinator; sys.exit(agentctl.__version__ != sys.argv[1] or not pathlib.Path(agentctl.__file__).resolve().is_relative_to(pathlib.Path(sys.argv[2]).resolve()))" $agent.Version $agent.Target $localRoot @extraPaths
if ($LASTEXITCODE -ne 0) { throw 'Workspace or Agentctl runtime check failed.' }
Write-Host "Workspace UI, host and Agentctl $($agent.Version) OK."
if ($PendingMarker) { return }
$parser = Join-Path $runtime 'parsecore-7f8a83c'
$parserPython = Join-Path $parser 'venv\Scripts\python.exe'
$status = Join-Path $parser 'install.status'
if (-not (Test-Path -LiteralPath $parserPython -PathType Leaf) -and -not (Test-Path -LiteralPath $status) -and -not $RequireParseCore) {
    Write-Host 'Optional local ParseCore not installed. Basic parser available.'
    return
}
if (-not (Test-Path -LiteralPath $parserPython -PathType Leaf) -or ((Test-Path -LiteralPath $status) -and (Get-Content -LiteralPath $status) -ne 'ready')) {
    throw 'Local ParseCore missing or incomplete. Run install_parsecore.ps1.'
}
& $parserPython -I -B -m pip check
if ($LASTEXITCODE -ne 0) { throw 'ParseCore dependency check failed.' }
& $parserPython -I -B -c "import sys; from parsecore.parsers import ImageOcrParser, PdfTextParser, DocxParser, ExcelParser; import rapidocr_onnxruntime, openpyxl, xlrd, pdfplumber, pypdf; sys.exit(sys.version_info[:2] != (3,13) or sys.maxsize <= 2**32)"
if ($LASTEXITCODE -ne 0) { throw 'ParseCore import check failed.' }
Write-Host 'Local ParseCore OK.'
