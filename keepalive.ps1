# Keeps a persistent client connection into the Ubuntu WSL distro.
#
# Root cause (found 2026-08-17): WSL tears down a distro's instance
# (its whole systemd/logind session, killing every jarvis-* service)
# roughly 30-45s after the last attached client process exits — this
# is separate from and NOT controlled by vmIdleTimeout in .wslconfig,
# which only governs the shared utility VM. One-shot `wsl.exe -e ...`
# calls (from this script or from Task Scheduler) don't hold a client
# open once they return, so with nothing else attached the distro
# cycles continuously, which is why services kept going "dead" and
# Telegram kept going unresponsive even after the vmIdleTimeout fix.
#
# `sleep infinity` inside WSL holds an attached client indefinitely.
# The outer loop reconnects if that process, WSL, or the whole distro
# ever restarts for any other reason (crash, `wsl --shutdown`, etc).

$WslExe = "$env:SystemRoot\System32\wsl.exe"

while ($true) {
    & $WslExe -d Ubuntu -e sleep infinity
    Start-Sleep -Seconds 2
}
