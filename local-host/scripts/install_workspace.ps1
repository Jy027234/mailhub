# Install or update the Windows desktop workspace without starting a service.
param(
    [Alias('ReleaseDirectory')][string]$AgentctlReleaseDirectory,
    [string]$SourceRepository,
    [string]$SourceArchive,
    [string]$ArchiveSha256,
    [string]$WheelDirectory,
    [string]$NpmCache,
    [string]$PrebuiltWebSha256,
    [switch]$SkipParseCore
)
$ErrorActionPreference = 'Stop'
$localRoot = Split-Path $PSScriptRoot -Parent
$projectRoot = Split-Path $localRoot -Parent
$uiRoot = Join-Path $projectRoot 'packages\mailhub\ui'
$dataDir = Join-Path $localRoot 'data'
$workspace = Join-Path $dataDir 'runtime\workspace'
$venv = Join-Path $workspace 'venv'
$python = Join-Path $venv 'Scripts\python.exe'
$envFile = Join-Path $localRoot '.env'
$frontdesk = Join-Path $PSScriptRoot 'install_frontdesk.ps1'

function Assert-MailHubNewConfigurationSafe {
    if (Test-Path -LiteralPath $envFile -PathType Leaf) {
        & (Join-Path $PSScriptRoot 'load_env.ps1') -EnvFile $envFile -ValidateHostSecrets -CheckOnly
        return
    }
    $oldDb = $null
    if (Test-Path -LiteralPath $dataDir) {
        $oldDb = Get-ChildItem -LiteralPath $dataDir -File -Force |
            Where-Object { $_.Name -match '\.(db|sqlite|sqlite3)($|[-.])' } | Select-Object -First 1
    }
    if ($oldDb -or $env:HOST_DATABASE_PATH -or $env:HOST_ENCRYPTION_SECRET) {
        throw 'Existing database or host settings detected without local-host\.env. Restore the original configuration and encryption secret before installing.'
    }
}

Assert-MailHubNewConfigurationSafe
$listeners = [Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners()
if ($listeners | Where-Object { $_.Port -eq 8090 -and $_.Address.ToString() -in @('127.0.0.1', '0.0.0.0', '::') }) {
    throw 'Port 8090 is in use. Check the owner. If MailHub is running, stop it before upgrading and restart after installation. No process was stopped.'
}
$autoParser = -not ($SourceRepository -or $SourceArchive -or $ArchiveSha256)
$prebuilt = $PSBoundParameters.ContainsKey('PrebuiltWebSha256')
if ($prebuilt) {
    if ($PrebuiltWebSha256 -notmatch '^[a-f0-9]{64}$' -or -not $AgentctlReleaseDirectory -or -not $WheelDirectory -or $NpmCache) {
        throw 'Offline installation requires -PrebuiltWebSha256 (trusted 64 hex digits), -AgentctlReleaseDirectory and -WheelDirectory. Omit -NpmCache.'
    }
    if ($autoParser) { $SkipParseCore = $true }
}
if ($SkipParseCore -and -not $autoParser) { throw 'Do not combine -SkipParseCore with a ParseCore source.' }
foreach ($file in @((Join-Path $localRoot 'requirements.txt'), (Join-Path $uiRoot 'package-lock.json'), (Join-Path $projectRoot 'packages\mailhub\pyproject.toml'), $frontdesk)) {
    if (-not (Test-Path -LiteralPath $file -PathType Leaf)) { throw "Incomplete MailHub checkout. Missing $file" }
}
$pipArgs = @()
if ($WheelDirectory) {
    if (-not (Test-Path -LiteralPath $WheelDirectory -PathType Container)) { throw "Wheel directory missing: $WheelDirectory" }
    $WheelDirectory = (Resolve-Path -LiteralPath $WheelDirectory).Path
    $pipArgs = @('--no-index', '--find-links', $WheelDirectory)
}
$npmArgs = @()
if ($NpmCache) {
    if (-not (Test-Path -LiteralPath $NpmCache -PathType Container)) { throw "npm cache missing: $NpmCache" }
    $npmArgs = @('--offline', '--cache', (Resolve-Path -LiteralPath $NpmCache).Path)
}
if (-not $prebuilt) {
    if (-not (Get-Command node.exe -ErrorAction SilentlyContinue) -or -not (Get-Command npm.cmd -ErrorAction SilentlyContinue)) {
        throw 'Install Node.js with npm on PATH. Node.js 24 LTS is recommended.'
    }
    node.exe -e "const [major,minor]=process.versions.node.split('.').map(Number); process.exit((major===22 && minor>=13) || major===24 || major>=26 ? 0 : 1)"
    if ($LASTEXITCODE -ne 0) { throw 'UI dependencies require Node.js 22.13+ (22.x), 24.x or >=26.' }
}
$launcher = $python
$launcherArgs = @()
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    if (Get-Command py.exe -ErrorAction SilentlyContinue) {
        $launcher = 'py.exe'
        $launcherArgs = @('-3')
    } elseif (Get-Command python.exe -ErrorAction SilentlyContinue) {
        $launcher = 'python.exe'
    } else {
        throw 'Install Python 3.11+ with venv, ensurepip and the Python launcher or python.exe on PATH.'
    }
}
& $launcher @launcherArgs -I -c "import sys, venv, ensurepip; sys.exit(sys.version_info < (3,11))"
if ($LASTEXITCODE -ne 0) { throw 'Python 3.11+ with venv and ensurepip is required.' }
if ($prebuilt) {
    & $launcher @launcherArgs -I -B (Join-Path $PSScriptRoot 'verify_web.py') $PrebuiltWebSha256
    if ($LASTEXITCODE -ne 0) { throw 'Restore the authorized prebuilt UI and check the trusted digest.' }
}
$parseCore = Join-Path $PSScriptRoot 'install_parsecore.ps1'
$parseArgs = @{
    SourceRepository = $SourceRepository
    SourceArchive = $SourceArchive
    ArchiveSha256 = $ArchiveSha256
    WheelDirectory = $WheelDirectory
    AutoDetect = $autoParser
}
if (-not $autoParser) { & $parseCore @parseArgs -PreflightOnly }
& $frontdesk -ReleaseDirectory $AgentctlReleaseDirectory -VerifyOnly
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    & $launcher @launcherArgs -I -m venv $venv
    if ($LASTEXITCODE -ne 0) { throw "Could not create the MailHub venv at $venv." }
}
Push-Location -LiteralPath $localRoot
try {
    & $python -I -m pip install --disable-pip-version-check @pipArgs -r requirements.txt
    if ($LASTEXITCODE -ne 0) { throw 'MailHub dependencies failed. Check the pip error above, including build requirements (hatchling) for offline installs.' }
    & $python -I -m pip check
    if ($LASTEXITCODE -ne 0) { throw 'MailHub dependency check failed.' }
    $oldPythonPath = $env:PYTHONPATH
    try {
        $env:PYTHONPATH = $localRoot
        & $frontdesk -PythonExe $python
        & $python -c "import uvicorn, local_host.app, local_host.broker"
        if ($LASTEXITCODE -ne 0) { throw 'MailHub host import check failed.' }
    } finally { $env:PYTHONPATH = $oldPythonPath }
} finally { Pop-Location }

$marker = 'ready'
if ($prebuilt) {
    $marker = "web:$PrebuiltWebSha256"
} else {
    Push-Location -LiteralPath $uiRoot
    try {
        npm.cmd ci --include=dev --no-audit --no-fund @npmArgs
        if ($LASTEXITCODE -ne 0) { throw 'UI dependency installation failed. Check npm output and the package cache if using -NpmCache.' }
        npm.cmd run build:app
        if ($LASTEXITCODE -ne 0) { throw 'Workspace build failed.' }
    } finally { Pop-Location }
}

Assert-MailHubNewConfigurationSafe
if (-not (Test-Path -LiteralPath $envFile -PathType Leaf)) {
    # Exclusive creation protects a configuration restored during installation.
    @'
import secrets, sys
with open(sys.argv[1], "x", encoding="ascii") as config:
    config.write("MAILHUB_HOST_SERVICE_TOKEN=" + secrets.token_urlsafe(32) + "\n")
    config.write("HOST_ENCRYPTION_SECRET=" + secrets.token_urlsafe(32) + "\n")
    config.write("HOST_DATABASE_PATH=./data/local_host.db\n")
'@ | & $python -I - $envFile
    if ($LASTEXITCODE -ne 0) { throw 'Could not create local-host\.env. Check the file before retrying.' }
    Write-Host 'Created private local-host\.env. Back it up securely with the database.'
    Assert-MailHubNewConfigurationSafe
}
& (Join-Path $PSScriptRoot 'check_workspace.ps1') -PendingMarker $marker
Set-Content -LiteralPath (Join-Path $workspace 'ready') -Value $marker -Encoding ascii
Write-Host "MailHub base workspace installed with $python"
if (-not $SkipParseCore) { & $parseCore @parseArgs }
Write-Host 'Installation complete. Start or restart MailHub with local-host\scripts\start_product.ps1.'
