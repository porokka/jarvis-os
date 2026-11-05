# skills/services.py
"""
Unified service control: status/start/stop/restart/logs across everything
JARVIS runs, plus vault-guided instructions for anything unregistered.

Three tiers, resolved in order from a loose name like "stockwatch" or "vision":
  1. JARVIS native services   — systemd --user units (react, redis, kokoro, ...)
  2. Bare processes           — ollama, calendar_monitor, invite_ingest (no unit)
  3. Podman-only containers   — n8n (not systemd-wrapped)
  4. Windows dev servers      — e:/coding/* projects registered in the vault's
                                dev-ports.md, launched via launch_dev.ps1
If nothing resolves, `how`/`start` fall back to searching the vault (Projects/*)
for start/deploy instructions and return them as text — never executed blindly.
Cloud-only services (e.g. Railway auto-deploy) are reported as such, not "started".

Safety: only the whitelisted jarvis-* units / bare processes / dev-ports.md
projects can be touched. Windows kills go through launch_dev.ps1's PID-on-port
logic (never a blanket pkill). Vault-derived text is guidance only, never exec'd.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Optional

SKILL_NAME = "services"
SKILL_DESCRIPTION = (
    "Check status of, start, stop, restart, and view logs for JARVIS's own services, "
    "podman containers, and Windows dev servers (e:/coding projects). Falls back to "
    "searching the vault for how-to instructions when a service isn't registered."
)

PROJECT_ROOT = Path(os.getenv("JARVIS_ROOT", "/mnt/e/coding/jarvis-os"))
VAULT_DIR = Path(os.getenv("VAULT_DIR", "/mnt/d/Jarvis_vault"))
DEV_PORTS_MD = VAULT_DIR / "References" / "dev-ports.md"
LAUNCH_DEV_PS1 = "d:/Jarvis_vault/scripts/launch_dev.ps1"
POWERSHELL = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"


def _load_dotenv(path: Path) -> None:
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                if k.strip() and k.strip() not in os.environ:
                    os.environ[k.strip()] = v.strip().strip('"').strip("'")
    except Exception:
        pass


_load_dotenv(PROJECT_ROOT / ".env")


# ── Tier 1: JARVIS systemd --user units (whitelist) ──────────────────────────────
JARVIS_UNITS: dict[str, dict[str, str]] = {
    "react":       {"unit": "jarvis-react",       "desc": "ReAct tool server / main brain", "health": "http://127.0.0.1:7900/api/health"},
    "bridge":      {"unit": "jarvis-bridge",       "desc": "Browser bridge", "health": "http://127.0.0.1:4000/api/state"},
    "pty":         {"unit": "jarvis-pty",          "desc": "PTY terminal server", "health": ""},
    "plan_runner": {"unit": "jarvis-plan-runner",  "desc": "Plan task worker", "health": ""},
    "plan_api":    {"unit": "jarvis-plan-api",     "desc": "Plan status HTTP API", "health": "http://127.0.0.1:8766/status"},
    "redis":       {"unit": "jarvis-redis",        "desc": "Redis (podman, via systemd)", "health": ""},
    "qdrant":      {"unit": "jarvis-qdrant",       "desc": "Qdrant vector DB (podman, via systemd)", "health": "http://127.0.0.1:6333"},
    "vision":      {"unit": "jarvis-llama",        "desc": "gemma4 vision (llama.cpp)", "health": "http://127.0.0.1:8091/health"},
    "kokoro":      {"unit": "jarvis-kokoro",       "desc": "Kokoro TTS", "health": "http://127.0.0.1:5100/health"},
    "chatterbox":  {"unit": "jarvis-chatterbox",   "desc": "Chatterbox multilingual TTS", "health": ""},
    "telegram":    {"unit": "jarvis-telegram",     "desc": "Telegram watcher", "health": ""},
    "dictation":   {"unit": "jarvis-dictation",    "desc": "Dictation daemon", "health": ""},
    "task_loop":   {"unit": "jarvis-task-loop",    "desc": "Background task loop", "health": ""},
}

# ── Tier 2: bare processes (no systemd unit) ─────────────────────────────────────
BARE_PROCESSES: dict[str, dict[str, Any]] = {
    "ollama": {
        "desc": "Ollama LLM server", "pattern": "ollama serve",
        "health": "http://127.0.0.1:11434/",
        "start": "OLLAMA_KEEP_ALIVE=${OLLAMA_KEEP_ALIVE:-30m} nohup ollama serve > /tmp/ollama.log 2>&1 &",
        "cwd": str(PROJECT_ROOT),
    },
    "calendar": {
        "desc": "Calendar monitor (Titan CalDAV -> events + Google mirror)",
        "pattern": "calendar_monitor.py", "health": "",
        "start": "nohup python3 -u scripts/calendar_monitor.py > /tmp/jarvis-calendar.log 2>&1 &",
        "cwd": str(PROJECT_ROOT),
    },
    "invite_guard": {
        "desc": "Invite guard (flags/removes untrusted calendar invites)",
        "pattern": "invite_ingest.py", "health": "",
        "start": "nohup python3 -u scripts/invite_ingest.py > /tmp/jarvis-invite-guard.log 2>&1 &",
        "cwd": str(PROJECT_ROOT),
    },
}

# ── Tier 3: podman-only (not wrapped by systemd) ──────────────────────────────────
PODMAN_ONLY: dict[str, dict[str, str]] = {
    "n8n": {"container": "jarvis-n8n", "desc": "n8n automation hub", "health": "http://127.0.0.1:5678/healthz"},
}

# Loose phrasing -> canonical key
ALIASES: dict[str, str] = {
    "gemma": "vision", "gemma4": "vision", "llama": "vision", "vision server": "vision",
    "brain": "react", "reactor": "react", "tool server": "react",
    "planner": "plan_runner", "plan runner": "plan_runner", "plans": "plan_runner",
    "plan status": "plan_api", "plan api": "plan_api",
    "browser bridge": "bridge", "hud": "bridge",
    "tts": "kokoro", "voice": "kokoro",
    "invite": "invite_guard", "invites": "invite_guard", "invite ingest": "invite_guard",
    "cal": "calendar", "calendar monitor": "calendar",
    "vectordb": "qdrant", "vector db": "qdrant",
    "n8n workflows": "n8n", "automation": "n8n", "workflow": "n8n",
    "llm": "ollama",
}

_MGMT_ACTIONS = {"status", "start", "stop", "restart", "logs", "how", "prod", "workflows"}


# ── systemctl / process helpers ───────────────────────────────────────────────────
def _env_user() -> dict:
    env = os.environ.copy()
    env.setdefault("XDG_RUNTIME_DIR", "/run/user/%d" % os.getuid())
    return env


def _run(args: list[str], timeout: int = 30) -> tuple[int, str]:
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=_env_user())
        return p.returncode, ((p.stdout or "") + (p.stderr or "")).strip()
    except Exception as e:
        return 1, str(e)


def _systemctl(action: str, unit: str) -> tuple[int, str]:
    return _run(["systemctl", "--user", action, unit], timeout=30)


def _pgrep(pattern: str) -> list[int]:
    rc, out = _run(["pgrep", "-f", pattern], timeout=10)
    return [int(x) for x in out.split()] if rc == 0 and out else []


def _health(url: str) -> Optional[bool]:
    if not url:
        return None
    try:
        with urllib.request.urlopen(url, timeout=4) as r:
            return 200 <= r.status < 400
    except Exception:
        return False


def _run_shell(cmd: str, cwd: str) -> tuple[int, str]:
    """Launch a bare-process start command (has its own nohup/&) via bash -c,
    sourcing .env first so the process gets Telegram/API creds etc."""
    full = f"set -a; [ -f .env ] && . .env; set +a; {cmd}"
    try:
        p = subprocess.run(["bash", "-c", full], capture_output=True, text=True,
                           timeout=15, cwd=cwd, env=_env_user())
        return p.returncode, ((p.stdout or "") + (p.stderr or "")).strip()
    except Exception as e:
        return 1, str(e)


# ── Windows dev-ports.md registry ────────────────────────────────────────────────
def _parse_dev_ports() -> list[dict[str, str]]:
    rows = []
    try:
        for line in DEV_PORTS_MD.read_text(encoding="utf-8").splitlines():
            if not re.match(r"^\s*\|\s*\d+\s*\|", line):
                continue
            cells = [c.strip() for c in line.split("|") if c.strip()]
            if len(cells) < 3:
                continue
            rows.append({"port": cells[0], "project": cells[1], "path": cells[2].strip("`")})
    except Exception:
        pass
    return rows


def _powershell(args: list[str], timeout: int = 30) -> tuple[int, str]:
    if not Path(POWERSHELL).exists():
        return 1, "powershell.exe not reachable from WSL"
    rc, out = _run([POWERSHELL, "-NoProfile", "-Command"] + args, timeout=timeout)
    return rc, out


def _launch_dev(*ps_args: str, timeout: int = 30) -> tuple[int, str]:
    return _powershell([LAUNCH_DEV_PS1] + list(ps_args), timeout=timeout)


def _win_to_wsl(win_path: str) -> Path:
    m = re.match(r"^([A-Za-z]):[\\/](.*)$", win_path)
    return Path(f"/mnt/{m.group(1).lower()}/{m.group(2).replace(chr(92), '/')}") if m else Path(win_path)


# Logs live under the vault's .jarvis/ area (Windows path form, for
# -RedirectStandardOutput), not inside the project repo — avoids leaving
# untracked files that could get committed in whatever project was started.
DEV_LOG_DIR_WIN = "d:\\Jarvis_vault\\.jarvis\\devlogs"


def _dev_log_paths(project_key: str) -> tuple[str, str]:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", project_key)
    return (f"{DEV_LOG_DIR_WIN}\\{safe}.out.log", f"{DEV_LOG_DIR_WIN}\\{safe}.err.log")


def _launch_windev_headless(res: dict[str, str]) -> None:
    """Start a Windows dev server directly (bypassing launch_dev.ps1's own
    Start-Process, which opens a new console window — that silently no-ops
    when invoked through WSL's non-interactive powershell.exe: no window
    station to attach to, no error surfaced, process just never appears).
    -NoNewWindow + redirected output needs no window station and actually runs.
    Separate out/err files: .NET's Process can't redirect both to one file.

    Fire-and-forget: the spawned dev server is long-running and (empirically)
    keeps the outer powershell.exe's stdout pipe open via an inherited handle,
    so waiting for that process to exit hangs even though Start-Process itself
    returns immediately. Caller verifies success via a status poll instead."""
    _win_to_wsl(DEV_LOG_DIR_WIN.replace("\\", "/")).mkdir(parents=True, exist_ok=True)
    win_dir = res["path"].replace("/", "\\")
    out_log, err_log = _dev_log_paths(res["key"])
    ps = (
        f'Start-Process -FilePath "cmd.exe" -ArgumentList "/c","npm run dev -- -p {res["port"]}" '
        f'-WorkingDirectory "{win_dir}" -NoNewWindow '
        f'-RedirectStandardOutput "{out_log}" -RedirectStandardError "{err_log}"'
    )
    proc = subprocess.Popen([POWERSHELL, "-NoProfile", "-Command", ps],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=_env_user())
    # Reap in the background so it doesn't become a zombie in this long-lived
    # process, without blocking the caller on the hang described above.
    import threading
    threading.Thread(target=proc.wait, daemon=True).start()


# ── Name resolution ──────────────────────────────────────────────────────────────
def resolve(name: str) -> Optional[dict[str, Any]]:
    key = (name or "").strip().lower()
    if not key:
        return None
    key = ALIASES.get(key, key)

    if key in JARVIS_UNITS:
        return {"tier": "unit", "key": key, **JARVIS_UNITS[key]}
    if key in BARE_PROCESSES:
        return {"tier": "bare", "key": key, **BARE_PROCESSES[key]}
    if key in PODMAN_ONLY:
        return {"tier": "podman", "key": key, **PODMAN_ONLY[key]}

    for row in _parse_dev_ports():
        proj = row["project"].lower()
        folder = row["path"].rstrip("/").rsplit("/", 1)[-1].lower()
        if key == proj or key == folder or key in proj or proj.startswith(key):
            return {"tier": "windev", "key": row["project"], **row}
    return None


# ── Vault fallback ("how do I start X") ──────────────────────────────────────────
_INSTRUCTION_HINTS = re.compile(
    r"\b(start|launch|deploy|run|restart|npm run|railway|vercel|pm2|systemctl|"
    r"docker|podman|auto-deploy|git push)\b", re.I)


def _vault_project_dirs(term: str) -> list[Path]:
    projects = VAULT_DIR / "Projects"
    if not projects.exists():
        return []
    term = term.lower()
    hits = []
    for d in projects.iterdir():
        if d.is_dir() and (term in d.name.lower() or d.name.lower() in term):
            hits.append(d)
    return hits


def vault_how(term: str, max_chars: int = 1400) -> str:
    dirs = _vault_project_dirs(term)
    if not dirs:
        return f"No vault project matches '{term}' under Projects/."

    # Prefer files whose name suggests deploy/start instructions.
    name_priority = ("deploy", "launch", "start", "readme", "overview")
    candidates: list[Path] = []
    for d in dirs:
        files = [f for f in d.rglob("*.md") if f.is_file()]
        files.sort(key=lambda f: (not any(p in f.name.lower() for p in name_priority), f.name))
        candidates.extend(files)

    out_parts = []
    used = 0
    for f in candidates:
        try:
            text = f.read_text(encoding="utf-8")
        except Exception:
            continue
        lines = text.splitlines()
        matched = [ln for ln in lines if _INSTRUCTION_HINTS.search(ln)]
        if not matched:
            continue
        rel = f.relative_to(VAULT_DIR)
        block = f"### {rel}\n" + "\n".join(matched[:12])
        if used + len(block) > max_chars:
            block = block[: max_chars - used]
        out_parts.append(block)
        used += len(block)
        if used >= max_chars:
            break

    if not out_parts:
        return f"Found {', '.join(d.name for d in dirs)} in the vault but no start/deploy instructions in it."
    return "\n\n".join(out_parts)


# ── Production health (cloud deployments referenced in the vault) ───────────────
# Never scrape+hit ANY url found in prose blindly — several vault docs contain
# real curl examples against action endpoints (train/launch/sync/deploy/webhook).
# We extract only the origin (scheme://host), never the literal path from a doc
# example, and only ever issue a safe GET/HEAD against that origin.
_URL_RE = re.compile(r"https?://[a-zA-Z0-9.\-]+(?:/[^\s`)\"'>]*)?")
_PLACEHOLDER_HOST = re.compile(
    r"your-|yourdomain|yourusername|your-api|your-backend|^example\.|^localhost$|"
    r"^hooks\.slack\.com$|"
    r"^(vercel|railway|github|modal|posthog|anthropic|groq|finnhub|polygon|slack)\.(com|io|app)$",
    re.I)
_LABELED_DOMAIN = re.compile(
    r"(?im)\b(?:api |backend |frontend |custom )?domain\**:?\**\s*[`']?"
    r"([a-z0-9][a-z0-9.\-]*\.[a-z]{2,})[`']?")


def _vault_prod_origins(term: str, max_candidates: int = 4) -> list[str]:
    """Rank candidate production origins for a project from its vault docs.
    Score: +3 explicitly labeled ('API domain: x'), +2 per distinct file it
    appears in, +1 if seen inside a fenced code block (real usage, not just a
    template link). Placeholder/marketing hosts are dropped."""
    dirs = _vault_project_dirs(term)
    if not dirs:
        return []
    scores: dict[str, int] = {}
    for d in dirs:
        for f in d.rglob("*.md"):
            try:
                text = f.read_text(encoding="utf-8")
            except Exception:
                continue
            in_fence = False
            file_hosts: set[str] = set()
            for line in text.splitlines():
                if line.strip().startswith("```"):
                    in_fence = not in_fence
                    continue
                for m in _URL_RE.finditer(line):
                    host = re.sub(r"^https?://", "", m.group(0)).split("/")[0]
                    if _PLACEHOLDER_HOST.search(host):
                        continue
                    scores[host] = scores.get(host, 0) + (1 if in_fence else 0)
                    file_hosts.add(host)
                for m in _LABELED_DOMAIN.finditer(line):
                    host = m.group(1)
                    if not _PLACEHOLDER_HOST.search(host):
                        scores[host] = scores.get(host, 0) + 3
                        file_hosts.add(host)
            for host in file_hosts:
                scores[host] = scores.get(host, 0) + 2
    ranked = sorted(scores.items(), key=lambda kv: -kv[1])
    return [f"https://{h}" for h, _ in ranked[:max_candidates]]


def check_prod(term: str, timeout: int = 8) -> str:
    origins = _vault_prod_origins(term)
    if not origins:
        return f"No production URL found in the vault for '{term}'."
    lines = [f"Production health for '{term}' (from vault docs — origin only, no doc-example paths hit):"]
    for origin in origins:
        t0 = time.time()
        try:
            req = urllib.request.Request(origin, method="GET",
                                         headers={"User-Agent": "jarvis-services-healthcheck"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                ms = int((time.time() - t0) * 1000)
                lines.append(f"  {origin} -> {r.status} in {ms}ms [UP]")
        except urllib.error.HTTPError as e:
            # A 4xx/5xx still proves the origin is reachable and serving.
            ms = int((time.time() - t0) * 1000)
            lines.append(f"  {origin} -> HTTP {e.code} in {ms}ms [reachable]")
        except Exception as e:
            ms = int((time.time() - t0) * 1000)
            lines.append(f"  {origin} -> FAILED after {ms}ms — {type(e).__name__}: {str(e)[:100]} [DOWN?]")
    return "\n".join(lines)


# ── Status rendering ───────────────────────────────────────────────────────────
def _status_one(res: dict[str, Any]) -> str:
    tier = res["tier"]
    if tier == "unit":
        st = _run(["systemctl", "--user", "is-active", res["unit"]], timeout=10)[1]
        h = _health(res.get("health", ""))
        hs = "" if h is None else (" [health OK]" if h else " [health FAIL]")
        return f"{res['key']:12} [{res['unit']}] {st}{hs} — {res['desc']}"
    if tier == "bare":
        pids = _pgrep(res["pattern"])
        h = _health(res.get("health", ""))
        hs = "" if h is None else (" [health OK]" if h else " [health FAIL]")
        st = f"running (pid {pids[0]})" if pids else "not running"
        return f"{res['key']:12} [{res['pattern']}] {st}{hs} — {res['desc']}"
    if tier == "podman":
        rc, out = _run(["podman", "ps", "-a", "--filter", f"name=^{res['container']}$",
                        "--format", "{{.Status}}"], timeout=15)
        h = _health(res.get("health", ""))
        hs = "" if h is None else (" [health OK]" if h else " [health FAIL]")
        return f"{res['key']:12} [{res['container']}] {out or 'not created'}{hs} — {res['desc']}"
    if tier == "windev":
        rc, out = _launch_dev("-Status")
        for line in out.splitlines():
            if re.match(rf"^{re.escape(res['port'])}\s", line):
                return line
        return f"{res['key']} (port {res.get('port','?')}) — status unavailable ({out[:150]})"
    return f"unknown tier for {res}"


def full_status() -> str:
    lines = ["JARVIS services:"]
    for key in JARVIS_UNITS:
        lines.append("  " + _status_one({"tier": "unit", "key": key, **JARVIS_UNITS[key]}))
    for key in BARE_PROCESSES:
        lines.append("  " + _status_one({"tier": "bare", "key": key, **BARE_PROCESSES[key]}))
    for key in PODMAN_ONLY:
        lines.append("  " + _status_one({"tier": "podman", "key": key, **PODMAN_ONLY[key]}))
    lines.append("\nWindows dev servers (e:/coding):")
    rc, out = _launch_dev("-Status")
    if rc == 0 and out:
        lines.append(out)
    else:
        lines.append(f"  (unavailable: {out[:200]})")
    return "\n".join(lines)


# ── Action handlers ────────────────────────────────────────────────────────────
def do_start(res: dict[str, Any]) -> str:
    tier = res["tier"]
    if tier == "unit":
        rc, out = _systemctl("start", res["unit"])
        return f"start {res['key']} ({res['unit']}): {'ok' if rc == 0 else 'FAILED — ' + out}"
    if tier == "bare":
        if _pgrep(res["pattern"]):
            return f"{res['key']} already running."
        rc, out = _run_shell(res["start"], res["cwd"])
        time.sleep(2)
        ok = bool(_pgrep(res["pattern"]))
        return f"start {res['key']}: {'ok, running' if ok else 'launched, not yet confirmed'} {out[:150]}"
    if tier == "podman":
        rc, out = _run(["podman", "start", res["container"]], timeout=30)
        return f"start {res['key']} ({res['container']}): {'ok' if rc == 0 else 'FAILED — ' + out}"
    if tier == "windev":
        line = _status_one(res)
        if re.search(r"\bok \(PID", line, re.I):
            return f"{res['key']} already running.\n{line}"
        if "MISMATCH" in line:
            return (f"Port {res.get('port','?')} is held by a different project — free it first "
                    f"with services(action=stop, name=<that project>).\n{line}")
        _launch_windev_headless(res)
        for _ in range(6):   # poll up to ~18s for the port to bind (npm cold start)
            time.sleep(3)
            line = _status_one(res)
            if re.search(r"\bok \(PID", line, re.I):
                return f"Started {res['key']} on http://localhost:{res.get('port','?')}.\n{line}"
        return (f"Issued start for {res['key']} but it hasn't bound port {res.get('port','?')} yet "
                f"— check services(action=status/logs, name=\"{res['key']}\") shortly.")
    return "cannot start: unresolved"


def do_stop(res: dict[str, Any]) -> str:
    tier = res["tier"]
    if tier == "unit":
        rc, out = _systemctl("stop", res["unit"])
        return f"stop {res['key']} ({res['unit']}): {'ok' if rc == 0 else 'FAILED — ' + out}"
    if tier == "bare":
        pids = _pgrep(res["pattern"])
        if not pids:
            return f"{res['key']} not running."
        for pid in pids:
            _run(["kill", str(pid)], timeout=10)
        return f"stop {res['key']}: sent SIGTERM to pid(s) {pids}"
    if tier == "podman":
        rc, out = _run(["podman", "stop", res["container"]], timeout=30)
        return f"stop {res['key']} ({res['container']}): {'ok' if rc == 0 else 'FAILED — ' + out}"
    if tier == "windev":
        rc, out = _launch_dev(res["key"], "-Kill")
        return out or f"launch_dev.ps1 -Kill exit={rc}"
    return "cannot stop: unresolved"


def do_restart(res: dict[str, Any]) -> str:
    tier = res["tier"]
    if tier == "unit":
        rc, out = _systemctl("restart", res["unit"])
        return f"restart {res['key']} ({res['unit']}): {'ok' if rc == 0 else 'FAILED — ' + out}"
    if tier == "podman":
        rc, out = _run(["podman", "restart", res["container"]], timeout=30)
        return f"restart {res['key']} ({res['container']}): {'ok' if rc == 0 else 'FAILED — ' + out}"
    # bare + windev: no atomic restart, stop then start
    stop_msg = do_stop(res)
    time.sleep(2)
    start_msg = do_start(res)
    return f"{stop_msg}\n{start_msg}"


def do_logs(res: dict[str, Any], lines: int) -> str:
    tier = res["tier"]
    if tier == "unit":
        rc, out = _run(["journalctl", "--user", "-u", res["unit"], "-n", str(lines), "--no-pager"], timeout=15)
        return out or f"(no logs, rc={rc})"
    if tier == "bare":
        logfile = {"ollama": "/tmp/ollama.log", "calendar": "/tmp/jarvis-calendar.log",
                  "invite_guard": "/tmp/jarvis-invite-guard.log"}.get(res["key"])
        if logfile and Path(logfile).exists():
            rc, out = _run(["tail", "-n", str(lines), logfile], timeout=10)
            return out
        return "no log file known for this process"
    if tier == "podman":
        rc, out = _run(["podman", "logs", "--tail", str(lines), res["container"]], timeout=20)
        return out
    if tier == "windev":
        out_log, err_log = _dev_log_paths(res["key"])
        parts = []
        for winpath, label in ((out_log, "stdout"), (err_log, "stderr")):
            f = _win_to_wsl(winpath.replace("\\", "/"))
            if f.exists():
                rc, out = _run(["tail", "-n", str(lines), str(f)], timeout=10)
                if out.strip():
                    parts.append(f"--- {label} ---\n{out}")
        return "\n".join(parts) if parts else "no log file yet — was it started via this skill?"
    return "no logs available"


# ── n8n workflow-level status (container-up is not enough — each of the email/
# orders/info/error-monitor workflows can be individually inactive even while
# the n8n container itself is healthy) ───────────────────────────────────────────
def n8n_workflow_status() -> str:
    try:
        import sys as _sys
        _sys.path.insert(0, str(PROJECT_ROOT / "skills"))
        from n8n import _load_n8n_api_key  # reuse existing KeePass-lazy-loaded key, don't duplicate
    except Exception as e:
        return f"Could not load n8n API key helper: {e}"

    key = _load_n8n_api_key()
    if not key:
        return "n8n API key not available (jarvis/n8n/api_key missing from KeePass)."

    base = os.environ.get("N8N_BASE_URL") or os.environ.get("N8N_EDITOR_URL") or "http://127.0.0.1:5678"
    req = urllib.request.Request(f"{base.rstrip('/')}/api/v1/workflows",
                                 headers={"X-N8N-API-KEY": key, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read())
    except Exception as e:
        return f"Could not reach n8n API: {e}"

    rows = data.get("data", data) if isinstance(data, dict) else data
    if not isinstance(rows, list) or not rows:
        return "No n8n workflows found."

    lines_out = [f"n8n workflows ({len(rows)}):"]
    for wf in rows:
        active = wf.get("active")
        mark = "UP  " if active else "DOWN"
        lines_out.append(f"  {mark} {wf.get('name', '?')}  (id={wf.get('id','?')})")
    inactive = [wf.get("name", "?") for wf in rows if not wf.get("active")]
    if inactive:
        lines_out.append(
            f"\n⚠ inactive: {', '.join(inactive)}. For a trigger-based workflow (schedule/webhook/"
            f"email poll) this means it silently stopped running — reactivate it in the n8n UI. "
            f"NOTE: a workflow that exists only as an Error Workflow *target* (assigned via another "
            f"workflow's Settings → Error Workflow) is invoked directly by n8n and can be correctly "
            f"inactive — check the workflow's own trigger node before assuming this is broken.")
    return "\n".join(lines_out)


# ── Executor ────────────────────────────────────────────────────────────────────
def exec_services(action: str = "status", name: str = "", lines: int = 40, **_ignored) -> str:
    action = (action or "status").strip().lower()
    if action not in _MGMT_ACTIONS:
        return f"Unknown action '{action}'. Use: {', '.join(sorted(_MGMT_ACTIONS))}."

    if action == "status" and not name:
        return full_status()

    if action == "how":
        res = resolve(name)
        prefix = ""
        if res and res["tier"] == "windev":
            prefix = f"Registered as a local dev server on port {res.get('port','?')} — `services(action=start, name=\"{res['key']}\")` will launch it.\n\n"
        return prefix + vault_how(name or res["key"] if res else name)

    if action == "prod":
        res = resolve(name)
        return check_prod(res["key"] if res else name)

    if action == "workflows":
        return n8n_workflow_status()

    res = resolve(name)
    if not res:
        guidance = vault_how(name)
        return (f"'{name}' isn't a known JARVIS service or registered dev-ports.md project.\n"
                f"Vault guidance:\n{guidance}")

    if action == "status":
        return _status_one(res)
    if action == "start":
        return do_start(res)
    if action == "stop":
        return do_stop(res)
    if action == "restart":
        return do_restart(res)
    if action == "logs":
        return do_logs(res, max(1, min(500, int(lines))))
    return "unhandled action"


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "services",
            "description": (
                "Check status of, start, stop, restart, or tail logs for any JARVIS service "
                "(react, redis, vision/gemma, kokoro, ollama, n8n, calendar monitor, invite guard, "
                "plan runner...) or a Windows dev server registered in the vault's dev-ports.md "
                "(e.g. 'stockwatch', 'travel', 'wildandfree'). action=status/start/stop/restart/logs "
                "only ever affect the LOCAL dev server or local process — they never touch production. "
                "action=prod actually pings the project's real production URL (extracted from vault "
                "deployment docs, e.g. Railway/Vercel) and reports whether it's up — use this whenever "
                "the user asks about prod/production/live/deployed health, not action=status. "
                "action=how returns vault-sourced start/deploy instructions without running or "
                "pinging anything. action=workflows lists each individual n8n workflow "
                "(email/orders/info/error monitors etc.) and whether it's active — the n8n "
                "container being up does NOT mean every workflow inside it is still active. "
                "Omit name with action=status for a full local board of everything."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": sorted(_MGMT_ACTIONS),
                               "description": "What to do."},
                    "name": {"type": "string",
                             "description": "Service or project name, e.g. 'stockwatch', 'vision', 'redis', 'n8n'. Required except for a full status board."},
                    "lines": {"type": "integer", "description": "logs: how many lines (default 40)."},
                },
                "required": ["action"],
                "additionalProperties": False,
            },
        },
    },
]

TOOL_MAP = {"services": exec_services}

KEYWORDS = {
    "services": [
        "service status", "start service", "stop service", "restart service",
        "is it running", "how do i start", "how to start", "start stockwatch",
        "restart n8n", "restart redis", "launch stockwatch", "service logs",
        "which services", "all services status",
        "n8n workflows", "which n8n workflows are active", "workflow status",
    ],
}

SKILL_META = {
    "name": SKILL_NAME,
    "description": SKILL_DESCRIPTION,
    "category": "ops",
    "tags": ["services", "status", "launch", "restart", "vault", "ops"],
    "route": "reason",
    "entrypoint": "exec_services",
}
