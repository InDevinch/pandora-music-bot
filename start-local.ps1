$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$env:PYTHONUTF8 = '1'
Set-Location -LiteralPath $PSScriptRoot
$pandoraPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $pandoraPython)) {
    Write-Host 'Missing .venv. Follow the installation steps in README.md.'
    exit 1
}

Write-Host 'Pandora: local test. No hosting or startup task is being created.'
Write-Host 'Secrets are entered with hidden input, never as command arguments.'
Write-Host ''
& $pandoraPython -c "from pandora.paths import config_path; import sys; sys.exit(0 if config_path().is_file() else 10)"
if ($LASTEXITCODE -eq 10) {
    & $pandoraPython -m pandora.setup
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
} elseif ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
}

& $pandoraPython -c "from pandora.config import Config; Config.load(); print('Private settings loaded.')"
if ($LASTEXITCODE -ne 0) {
    Write-Host 'Setup is incomplete. Run this script again when ready.'
    exit 1
}
Write-Host ''
Write-Host 'Starting Pandora. Keep this window open. Ctrl+C stops the bot.'
& $pandoraPython -m pandora
exit $LASTEXITCODE
