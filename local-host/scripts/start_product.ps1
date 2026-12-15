param([switch]$NoOpen, [string]$CredentialFile = '', [string]$CoverageEvidence = '')
$ErrorActionPreference = 'Stop'
$localRoot = Split-Path -Parent $PSScriptRoot
$projectRoot = Split-Path -Parent $localRoot
. (Join-Path $PSScriptRoot 'load_env.ps1')
$env:PYTHONPATH = ($localRoot, (Join-Path $projectRoot 'packages\mailhub\src'), (Join-Path $projectRoot 'apps\bff\src')) -join ';'
. (Join-Path $PSScriptRoot 'install_frontdesk.ps1')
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
    $process = Start-Process -FilePath 'python' -ArgumentList @('-m','uvicorn','local_host.serve:app','--host','127.0.0.1','--port','8090','--no-access-log') -WorkingDirectory $localRoot -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $dataDir 'product.stdout.log') -RedirectStandardError (Join-Path $dataDir 'product.stderr.log')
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
}
$arguments = @((Join-Path $PSScriptRoot 'open_workspace.py'))
if ($CredentialFile) { $arguments += @('--credential-file',$CredentialFile) }
if ($CoverageEvidence) { $arguments += @('--coverage-evidence',$CoverageEvidence) }
& python @arguments
if ($LASTEXITCODE -ne 0) { throw 'Workspace setup failed.' }
if (-not $NoOpen) {
    Start-Process -FilePath (Join-Path $dataDir 'MailHub.url')
}
