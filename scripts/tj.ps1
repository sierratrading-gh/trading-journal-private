<#
.SYNOPSIS
    Starts, stops, or checks both Trading Journal (core) and Sierra Chart provider containers in one command.

.EXAMPLE
    tj              # Start Core + Private (docker compose up -d)
    tj -Build       # Rebuild & start both (docker compose up -d --build)
    tj down         # Stop both stacks
    tj restart      # Restart both stacks
    tj status       # Show container status for both stacks
#>
[CmdletBinding()]
param(
    [ValidateSet('up', 'down', 'restart', 'status')]
    [string]$Action = 'up',

    [switch]$Build
)

$ErrorActionPreference = 'Stop'

# Auto-detect sibling repos when run from `<repo>\scripts\tj.ps1`;
# fall back to `~\dev\...` when copied to `$HOME\tj.ps1`.
$RepoParent = Split-Path -Parent $PSScriptRoot
if (Test-Path (Join-Path $RepoParent 'docker-compose.yml')) {
    $PrivateDir = $RepoParent
    $CoreDir    = Join-Path (Split-Path -Parent $PrivateDir) 'trading-journal'
}
else {
    $CoreDir    = Join-Path $HOME 'dev\trading-journal'
    $PrivateDir = Join-Path $HOME 'dev\trading-journal-private'
}

if (-not (Test-Path (Join-Path $CoreDir 'docker-compose.yml'))) {
    throw "Could not find Core repo at '$CoreDir'."
}
if (-not (Test-Path (Join-Path $PrivateDir 'docker-compose.yml'))) {
    throw "Could not find Private repo at '$PrivateDir'."
}

function Invoke-Compose {
    param(
        [string]$Label,
        [string]$Dir,
        [string[]]$ComposeArgs
    )

    Write-Host "`n==> $Label ($Dir)" -ForegroundColor Cyan
    Write-Host "    docker compose $($ComposeArgs -join ' ')" -ForegroundColor DarkGray
    Push-Location $Dir
    try {
        & docker compose @ComposeArgs
        if ($LASTEXITCODE -ne 0) {
            throw "docker compose failed in '$Dir' with exit code $LASTEXITCODE."
        }
    }
    finally {
        Pop-Location
    }
}

switch ($Action) {
    'up' {
        $composeArgs = if ($Build) { @('up', '-d', '--build') } else { @('up', '-d') }

        Invoke-Compose -Label 'Starting Core (trading-journal)' -Dir $CoreDir -ComposeArgs $composeArgs
        Invoke-Compose -Label 'Starting Sierra Chart Providers (trading-journal-private)' -Dir $PrivateDir -ComposeArgs $composeArgs
    }
    'down' {
        Invoke-Compose -Label 'Stopping Sierra Chart Providers (trading-journal-private)' -Dir $PrivateDir -ComposeArgs @('down')
        Invoke-Compose -Label 'Stopping Core (trading-journal)' -Dir $CoreDir -ComposeArgs @('down')
    }
    'restart' {
        Invoke-Compose -Label 'Restarting Core (trading-journal)' -Dir $CoreDir -ComposeArgs @('restart')
        Invoke-Compose -Label 'Restarting Sierra Chart Providers (trading-journal-private)' -Dir $PrivateDir -ComposeArgs @('restart')
    }
    'status' {
        Invoke-Compose -Label 'Core status (trading-journal)' -Dir $CoreDir -ComposeArgs @('ps')
        Invoke-Compose -Label 'Sierra Chart Providers status (trading-journal-private)' -Dir $PrivateDir -ComposeArgs @('ps')
    }
}
