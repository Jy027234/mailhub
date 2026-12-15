param([switch]$NoOpen, [string]$CredentialFile = '', [string]$CoverageEvidence = '')
$ErrorActionPreference = 'Stop'
$localRoot = Split-Path -Parent $PSScriptRoot
$projectRoot = Split-Path -Parent $localRoot
$workspace = Join-Path $localRoot 'data\runtime\workspace'
$pythonExe = 'python'
$marker = 'ready'
if (Test-Path -LiteralPath (Join-Path $workspace 'ready') -PathType Leaf) {
    $marker = (Get-Content -Raw -LiteralPath (Join-Path $workspace 'ready')).Trim()
    if ($marker -ne 'ready' -and $marker -notmatch '^web:[a-f0-9]{64}$') { throw 'Invalid workspace installation marker.' }
    $pythonExe = Join-Path $workspace 'venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $pythonExe -PathType Leaf)) {
        throw 'Workspace Python is missing. Rerun local-host\scripts\install_workspace.ps1.'
    }
}
if (-not (Test-Path -LiteralPath (Join-Path $localRoot '.env') -PathType Leaf)) {
    throw 'Missing local-host\.env. Restore the original file for existing data. For first use run local-host\scripts\install_workspace.ps1.'
}
& (Join-Path $PSScriptRoot 'load_env.ps1') -ValidateHostSecrets
$env:PYTHONPATH = ($localRoot, (Join-Path $projectRoot 'packages\mailhub\src'), (Join-Path $projectRoot 'apps\bff\src')) -join ';'
& (Join-Path $PSScriptRoot 'install_frontdesk.ps1') -PythonExe $pythonExe -OfflineOnly:($marker -ne 'ready')
$parserPython = Join-Path $localRoot 'data\runtime\parsecore-7f8a83c\venv\Scripts\python.exe'
$parserStatus = Join-Path $localRoot 'data\runtime\parsecore-7f8a83c\install.status'
if (-not $env:MAILHUB_PARSECORE_URL -and -not $env:MAILHUB_PARSECORE_PYTHON -and (Test-Path -LiteralPath $parserPython) -and $env:MAILHUB_PARSECORE_DISABLED -ne '1') {
    if ((Test-Path -LiteralPath $parserStatus) -and (Get-Content -LiteralPath $parserStatus) -ne 'ready') {
        Write-Warning 'ParseCore installation is incomplete. Using the basic parser. Rerun install_parsecore.ps1.'
    } else {
        $env:MAILHUB_PARSECORE_PYTHON = $parserPython
    }
}
if ($marker -ne 'ready') {
    & $pythonExe -I -B (Join-Path $PSScriptRoot 'verify_web.py') $marker.Substring(4)
    if ($LASTEXITCODE -ne 0) { throw 'Prebuilt workspace UI check failed.' }
} else {
    $uiRoot = Join-Path $projectRoot 'packages\mailhub\ui'
    Push-Location $uiRoot
    try {
        if (-not (Test-Path -LiteralPath (Join-Path $uiRoot 'node_modules'))) {
            npm.cmd ci
            if ($LASTEXITCODE -ne 0) { throw 'UI dependency installation failed.' }
        }
        npm.cmd run build:app
        if ($LASTEXITCODE -ne 0) { throw 'Workspace build failed.' }
    } finally { Pop-Location }
}
$running = $false
try {
    $schema = Invoke-RestMethod -Uri 'http://127.0.0.1:8090/openapi.json' -TimeoutSec 2
    if ($schema.info.title -ne 'MailHub Local Host (B4)') { throw 'Port 8090 belongs to another service.' }
    $running = $true
} catch {
    if ($_.Exception.Message -like '*another service*') { throw }
}
$dataDir = Join-Path $localRoot 'data'
New-Item -ItemType Directory -Path $dataDir -Force | Out-Null
if (-not $running) {
    $process = Start-Process -FilePath $pythonExe -ArgumentList @('-m','uvicorn','local_host.serve:app','--host','127.0.0.1','--port','8090','--no-access-log') -WorkingDirectory $localRoot -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $dataDir 'product.stdout.log') -RedirectStandardError (Join-Path $dataDir 'product.stderr.log')
    $process.Id | Set-Content -LiteralPath (Join-Path $dataDir 'product.pid')
    $ready = $false
    for ($attempt=0; $attempt -lt 30; $attempt++) {
        Start-Sleep -Milliseconds 500
        try {
            $schema = Invoke-RestMethod -Uri 'http://127.0.0.1:8090/openapi.json' -TimeoutSec 1
            if ($schema.info.title -eq 'MailHub Local Host (B4)') { $ready=$true; break }
        } catch { }
    }
    if (-not $ready) { throw 'MailHub did not start; see local-host/data/product.stderr.log.' }
} else {
    Write-Warning 'Reusing the running MailHub service on port 8090. Restart it to apply Python, parser, dependency or configuration changes.'
}
$arguments = @((Join-Path $PSScriptRoot 'open_workspace.py'))
if ($CredentialFile) { $arguments += @('--credential-file',$CredentialFile) }
if ($CoverageEvidence) { $arguments += @('--coverage-evidence',$CoverageEvidence) }
& $pythonExe @arguments
if ($LASTEXITCODE -ne 0) { throw 'Workspace setup failed.' }
if (-not $NoOpen) {
    Start-Process -FilePath (Join-Path $dataDir 'MailHub.url')
}
