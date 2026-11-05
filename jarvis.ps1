# jarvis.ps1 — Windows-side control script for JARVIS OS's WSL2 systemd
# --user services. Wraps `wsl.exe -d Ubuntu` calls so start/stop/restart/
# status don't need to be typed out by hand every time.
#
# Usage (from PowerShell):
#   .\jarvis.ps1 start      start all core services
#   .\jarvis.ps1 stop       stop jarvis.target (stops everything, snapshots memory)
#   .\jarvis.ps1 restart    stop then start
#   .\jarvis.ps1 status     show all jarvis-* units
#
# "start" explicitly starts each core unit rather than only starting
# jarvis.target — after a WSL restart (crash recovery, `wsl --shutdown`,
# disk cleanup, etc.) systemd's own dependency chain doesn't always bring
# every unit back up cleanly, and services are left "dead" until nudged
# individually. This mirrors what's been done by hand repeatedly.

param(
    [Parameter(Mandatory = $true, Position = 0)]
    [ValidateSet("start", "stop", "restart", "status")]
    [string]$Action,

    [string]$Distro = "Ubuntu"
)

$CoreUnits = @(
    "jarvis-redis", "jarvis-qdrant", "jarvis-llama", "jarvis-init", "jarvis-snapshot",
    "jarvis-react", "jarvis-telegram", "jarvis-plan-runner", "jarvis-plan-api",
    "jarvis-bridge", "jarvis-pty", "jarvis-kokoro", "jarvis-dictation", "jarvis-task-loop"
)

# Full path, not bare "wsl.exe" — not reliably on PATH in every PowerShell
# context (seen repeatedly: works from a normal user terminal, fails from
# some automated/tool-invoked sessions).
$WslExe = "$env:SystemRoot\System32\wsl.exe"

function Test-WslUp {
    & $WslExe -d $Distro -e echo "ping" *> $null
    return ($LASTEXITCODE -eq 0)
}

function Show-Status {
    & $WslExe -d $Distro -e bash -c "systemctl --user list-units 'jarvis-*' --no-pager --plain 2>&1 | grep -v '^UNIT\|^`$\|units listed\|Pass --all\|show all installed'"
}

function Start-Jarvis {
    $units = ($CoreUnits | ForEach-Object { "$_.service" }) -join " "
    Write-Host "[jarvis.ps1] Starting core units..."
    & $WslExe -d $Distro -e bash -c "systemctl --user start $units"
    Start-Sleep -Seconds 3
    Show-Status
}

function Stop-Jarvis {
    Write-Host "[jarvis.ps1] Stopping jarvis.target (snapshots memory)..."
    & $WslExe -d $Distro -e bash -c "systemctl --user stop jarvis.target"
}

if (-not (Test-WslUp)) {
    Write-Host "[jarvis.ps1] WSL distro '$Distro' isn't responding. Try 'wsl --shutdown' then retry, or check for a boot failure." -ForegroundColor Red
    exit 1
}

switch ($Action) {
    "status"  { Show-Status }
    "stop"    { Stop-Jarvis }
    "start"   { Start-Jarvis }
    "restart" {
        Stop-Jarvis
        Start-Sleep -Seconds 2
        Start-Jarvis
    }
}
