# Build only from the pinned Git object or its trusted archive. Never import from a checkout.
param(
    [string]$SourceRepository,
    [string]$SourceArchive,
    [string]$ArchiveSha256,
    [string]$WheelDirectory,
    [switch]$AutoDetect,
    [switch]$PreflightOnly
)
$ErrorActionPreference = "Stop"
$commit = "7f8a83c83fafd3dba9f682fd2e9fccf74c5898ad"
$localRoot = Split-Path $PSScriptRoot -Parent
$runtime = Join-Path $localRoot "data\runtime\parsecore-7f8a83c"
$python = Join-Path $runtime "venv\Scripts\python.exe"
$requirements = Join-Path $PSScriptRoot "parsecore-requirements.txt"
$wheels = Join-Path $runtime "wheels"
if (-not (Test-Path -LiteralPath $requirements -PathType Leaf)) { throw "ParseCore requirements missing: $requirements" }
if ($WheelDirectory) {
    if (-not (Test-Path -LiteralPath $WheelDirectory -PathType Container)) { throw "Wheel directory missing: $WheelDirectory" }
    $wheels = (Resolve-Path -LiteralPath $WheelDirectory).Path
}
if ($SourceArchive -or $ArchiveSha256) {
    if ($SourceRepository -or -not $SourceArchive -or $ArchiveSha256 -notmatch '^[0-9a-f]{64}$') {
        throw 'Supply either -SourceRepository or both -SourceArchive and a trusted -ArchiveSha256.'
    }
    if (-not (Test-Path -LiteralPath $SourceArchive -PathType Leaf)) { throw "ParseCore archive missing: $SourceArchive" }
    $buildSource = (Resolve-Path -LiteralPath $SourceArchive).Path
    if ((Get-FileHash -LiteralPath $buildSource).Hash -ne $ArchiveSha256) { throw 'ParseCore archive SHA-256 mismatch.' }
} else {
    if (-not $SourceRepository) {
        $SourceRepository = Join-Path (Split-Path (Split-Path $localRoot -Parent) -Parent) 'JXZTtool'
    }
    $available = (Test-Path -LiteralPath $SourceRepository -PathType Container) -and (Get-Command git -ErrorAction SilentlyContinue)
    if ($AutoDetect -and -not (Test-Path -LiteralPath (Join-Path $SourceRepository '.git'))) { $available = $false }
    if ($available) {
        try {
            git --no-replace-objects -C $SourceRepository cat-file -e "${commit}^{commit}" 2>$null
            $available = $LASTEXITCODE -eq 0
        } catch { $available = $false }
    }
    if (-not $available) {
        $reason = "ParseCore requires Git and a local -SourceRepository containing $commit (checked '$SourceRepository'), or -SourceArchive with -ArchiveSha256."
        if ($AutoDetect) { Write-Warning "$reason Keeping the current parser configuration."; return }
        throw $reason
    }
    $buildSource = (Resolve-Path -LiteralPath $SourceRepository).Path
    $ArchiveSha256 = 'git'
}
$launcher = $python
$launcherArgs = @()
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    if (Get-Command py.exe -ErrorAction SilentlyContinue) {
        $launcher = 'py.exe'
        $launcherArgs = @('-3.13')
    } else {
        $launcher = 'python.exe'
    }
}
$usable = Get-Command $launcher -ErrorAction SilentlyContinue
if ($usable) {
    & $launcher @launcherArgs -I -c "import sys, venv; sys.exit(sys.version_info[:2] != (3,13) or sys.maxsize <= 2**32)"
    $usable = $LASTEXITCODE -eq 0
}
if (-not $usable) {
    $reason = 'ParseCore requires 64-bit Python 3.13 with venv. Install it and rerun install_parsecore.ps1.'
    if ($AutoDetect) { Write-Warning $reason; return }
    throw $reason
}
if ($PreflightOnly) { return }
$oldTmp, $oldTemp = $env:TMP, $env:TEMP
try {
    $null = New-Item -ItemType Directory -Force -Path $runtime
    $status = Join-Path $runtime 'install.status'
    Set-Content -LiteralPath $status -Encoding ascii -Value 'installing'
    $env:TMP = $runtime
    $env:TEMP = $runtime
    if (-not (Test-Path -LiteralPath $python)) {
        & $launcher @launcherArgs -I -m venv (Join-Path $runtime "venv")
        if ($LASTEXITCODE -ne 0) { throw "ParseCore requires 64-bit Python 3.13" }
    }
    $sources = @()
    if (Test-Path -LiteralPath $wheels) { $sources = @("--no-index", "--find-links", $wheels) }
    & $python -I -m pip install --disable-pip-version-check --no-cache-dir --only-binary=:all: --require-hashes @sources -r $requirements
    if ($LASTEXITCODE -ne 0) { throw "ParseCore dependency installation failed. Check the pinned Windows x64 wheels and hashes in $requirements and the pip error above." }

    # Use a temporary build tree so neither local edits nor build outputs reach the source repository.
    @'
import hashlib, io, subprocess, sys, tempfile, zipfile
from pathlib import Path
location, commit, digest = sys.argv[1:]
if digest == 'git':
    source = subprocess.check_output([
        "git", "--no-replace-objects", "-C", location, "archive", "--format=zip", commit,
        "pyproject.toml", "README.md", "src/parsecore",
    ])
else:
    source = Path(location).read_bytes()
    if hashlib.sha256(source).hexdigest() != digest.lower():
        raise RuntimeError("ParseCore archive SHA-256 mismatch")
with tempfile.TemporaryDirectory() as build, zipfile.ZipFile(io.BytesIO(source)) as archive:
    if archive.comment.decode("ascii") != commit:
        raise RuntimeError("Unexpected ParseCore Git revision")
    for name in archive.namelist():
        if ('..' in name.split('/') or '\\' in name or ':' in name or
                not (name in ('pyproject.toml', 'README.md', 'src/') or name.startswith('src/parsecore/'))):
            raise RuntimeError("Unexpected ParseCore archive path")
    archive.extractall(build)
    subprocess.run([sys.executable, "-I", "-m", "pip", "install", "--no-index",
                    "--no-build-isolation", "--no-deps", "--force-reinstall", build], check=True)
'@ | & $python -I - $buildSource $commit $ArchiveSha256
    if ($LASTEXITCODE -ne 0) { throw "Could not build ParseCore from $buildSource at $commit" }
    & $python -I -m pip check
    if ($LASTEXITCODE -ne 0) { throw "ParseCore dependency check failed" }
    & $python -I -c "from parsecore.parsers import ImageOcrParser, PdfTextParser, DocxParser, ExcelParser; import rapidocr_onnxruntime, openpyxl, xlrd, pdfplumber, pypdf"
    if ($LASTEXITCODE -ne 0) { throw "ParseCore import check failed" }
    Set-Content -LiteralPath $status -Encoding ascii -Value 'ready'
    Write-Host "MailHub ParseCore $commit ready at $python"
} finally {
    $env:TMP = $oldTmp
    $env:TEMP = $oldTemp
}
