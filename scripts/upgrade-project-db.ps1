# Upgrade the project database to the schema the current code expects.
# Run from the backend folder, with the API and worker stopped:
#   powershell -ExecutionPolicy Bypass -File scripts\upgrade-project-db.ps1
# The owner connection string is read hidden, used only in this process and then removed.

$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)

Write-Host ""
Write-Host "Before continuing: stop the API and worker, and back up the Neon database." -ForegroundColor Yellow
Write-Host "Use the DIRECT (non-pooled) connection string of the database OWNER role (usually neondb_owner)."
Write-Host ""

$secure = Read-Host "Paste the Neon owner connection string (input is hidden)" -AsSecureString
$pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
try {
    $url = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer)
} finally {
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer)
}
$url = $url.Trim().Trim('"').Trim("'")
$url = $url -replace '^postgres(ql)?://', 'postgresql+psycopg://'
if (-not $url.StartsWith("postgresql+psycopg://")) {
    Write-Host "That does not look like a PostgreSQL connection string. Nothing was changed." -ForegroundColor Red
    exit 1
}

$env:RECRUITMENT_MIGRATION_DATABASE_URL = $url
try {
    Write-Host ""
    Write-Host "Step 1/3: read-only preflight" -ForegroundColor Cyan
    uv run --frozen python scripts/upgrade_company_workspace.py
    if ($LASTEXITCODE -ne 0) {
        Write-Host "Preflight did not pass. Nothing was changed." -ForegroundColor Red
        Write-Host "If the code is STOP_WORKERS_BEFORE_SCHEMA_UPGRADE, wait 5 minutes after stopping the worker and run this again."
        exit 1
    }

    Write-Host ""
    $answer = Read-Host "Step 2/3: apply migrations to this database now? Type YES to continue"
    if ($answer -cne "YES") {
        Write-Host "Not applied. Nothing was changed."
        exit 0
    }
    uv run --frozen python scripts/upgrade_company_workspace.py --apply
    if ($LASTEXITCODE -ne 0) {
        Write-Host "The upgrade did not complete. Send the printed code to your developer." -ForegroundColor Red
        exit 1
    }

    Write-Host ""
    Write-Host "Step 3/3: verifying tables" -ForegroundColor Cyan
    uv run --frozen python scripts/schema_status.py
    Write-Host ""
    Write-Host "Done. Start the API and worker again:" -ForegroundColor Green
    Write-Host "  uv run --frozen recruitment-api"
    Write-Host "  uv run --frozen recruitment-worker"
} finally {
    Remove-Item Env:RECRUITMENT_MIGRATION_DATABASE_URL -ErrorAction SilentlyContinue
    $url = $null
}
