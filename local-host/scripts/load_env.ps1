# Load the local-host/.env file into the current process environment.
# Skips comments and blank lines; existing environment wins.
param(
    [string]$EnvFile = (Join-Path (Join-Path $PSScriptRoot '..') '.env'),
    [switch]$ValidateHostSecrets,
    [switch]$CheckOnly
)

$ErrorActionPreference = 'Stop'

if (-not (Test-Path -LiteralPath $EnvFile -PathType Leaf)) {
    throw ".env not found at $EnvFile. Copy .env.example to .env and fill in secrets."
}

$values = @{}
Get-Content -LiteralPath $EnvFile | ForEach-Object {
    $line = $_.Trim()
    if (-not $line -or $line.StartsWith('#')) { return }
    $separator = $line.IndexOf('=')
    if ($separator -le 0) { return }
    $name = $line.Substring(0, $separator).Trim()
    $value = $line.Substring($separator + 1).Trim()
    if (-not [string]::IsNullOrEmpty($value)) {
        $values[$name] = $value
    }
}
foreach ($name in @($values.Keys)) {
    if ([Environment]::GetEnvironmentVariable($name, 'Process')) { $values.Remove($name) }
}
if ($ValidateHostSecrets) {
    $examples = @(
        'replace-with-secrets.token_urlsafe(32)',
        'replace-with-another-32+char-secret',
        'replace-with-a-third-32+char-secret'
    )
    foreach ($name in 'MAILHUB_HOST_SERVICE_TOKEN', 'HOST_ENCRYPTION_SECRET') {
        $value = [Environment]::GetEnvironmentVariable($name, 'Process')
        if (-not $value) { $value = [string]$values[$name] }
        if ($value.Length -lt 32 -or $value.Trim().Trim([char]34, [char]39).Trim() -cin $examples -or
            ($name -eq 'MAILHUB_HOST_SERVICE_TOKEN' -and $value -match '[\x00-\x20\x7f]')) {
            throw "$name is missing, invalid or a public example. Check process variables first, then local-host\.env. Restore the original private configuration for existing data. For first use generate separate private secrets (32+ characters). See local-host\INSTALL.md."
        }
    }
}
if ($CheckOnly) { return }
foreach ($name in $values.Keys) {
    [Environment]::SetEnvironmentVariable($name, $values[$name], 'Process')
}
Write-Host "Loaded environment from $EnvFile"
