#!/usr/bin/env python3
"""
JARVIS Watchdog — detects dead daemons/services and alerts Telegram once per
state change (not every poll). Fixes a real gap: this session, n8n sat stuck
in "Created" state and calendar_monitor/invite_ingest have silently died
before, discovered only by accident — nothing was watching them.

Checks:
  heartbeats  — jarvis:heartbeat:<name> (written by calendar_monitor.py,
                invite_ingest.py, plan_runner.py via scripts/heartbeat.py).
                Missing/stale/ok=False means the daemon's loop isn't running.
  critical    — react :7900/api/health, plan API :8766/status, redis PING,
                ollama :11434/ — short debounce (these should basically never
                go down and stay down without it mattering immediately).
  soft        — gemma vision :8091/health, n8n container running. LONG
                debounce, because gpu_broker legitimately stops gemma vision
                for several minutes during a skill_builder autobuild — a
                short debounce here would false-alarm on normal operation.

State (data/watchdog_state.json) tracks per-check first-seen-down time so it
alerts exactly once on failure and once on recovery, never every cycle.

Usage:
  python3 watchdog.py --once
  python3 watchdog.py             # daemon loop, default 120s
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))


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

POLL_INTERVAL = int(os.getenv("JARVIS_WATCHDOG_INTERVAL", "120"))
STATE_FILE = Path(os.getenv("JARVIS_WATCHDOG_STATE", str(PROJECT_ROOT / "data" / "watchdog_state.json")))

# name -> (debounce_seconds) — how long a check must be continuously failing
# before we alert. Short for things that should never be down; long for gemma
# vision / n8n, which have legitimate transient outages (VRAM eviction,
# container restarts).
DEBOUNCE = {
    "heartbeat:calendar_monitor": 900,     # 3x its own 300s poll interval
    "heartbeat:invite_guard": 900,
    "heartbeat:plan_runner": 300,
    "react": 180,
    "plan_api": 180,
    "redis": 180,
    "ollama": 180,
    "gemma_vision": 1200,   # 20 min — longer than any plausible autobuild eviction
    "n8n": 600,
}


def _redis():
    import redis
    return redis.from_url(os.getenv("JARVIS_MEMORY_REDIS_URL", "redis://localhost:6379/0"),
                          decode_responses=True)


def _http_ok(url: str, timeout: int = 5) -> tuple[bool, str]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return 200 <= r.status < 400, f"http {r.status}"
    except urllib.error.HTTPError as e:
        return False, f"http {e.code}"
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:80]}"


def check_heartbeat(name: str) -> tuple[bool, str]:
    try:
        raw = _redis().get(f"jarvis:heartbeat:{name}")
    except Exception as e:
        return False, f"redis unreachable: {e}"
    if not raw:
        return False, "no heartbeat (missing/expired key)"
    try:
        d = json.loads(raw)
    except Exception:
        return False, "malformed heartbeat"
    age = time.time() - d.get("ts", 0)
    if not d.get("ok", True):
        return False, f"last poll errored: {d.get('detail','')[:100]}"
    return True, f"last beat {age:.0f}s ago — {d.get('detail','')[:100]}"


def check_react() -> tuple[bool, str]:
    return _http_ok("http://127.0.0.1:7900/api/health")


def check_plan_api() -> tuple[bool, str]:
    return _http_ok("http://127.0.0.1:8766/status")


def check_redis() -> tuple[bool, str]:
    try:
        ok = _redis().ping()
        return bool(ok), "PONG" if ok else "no PONG"
    except Exception as e:
        return False, str(e)[:100]


def check_ollama() -> tuple[bool, str]:
    return _http_ok("http://127.0.0.1:11434/")


def check_gemma_vision() -> tuple[bool, str]:
    return _http_ok("http://127.0.0.1:8091/health")


def check_n8n() -> tuple[bool, str]:
    try:
        out = subprocess.run(
            ["podman", "ps", "--filter", "name=jarvis-n8n", "--format", "{{.Status}}"],
            capture_output=True, text=True, timeout=15).stdout.strip()
        return out.lower().startswith("up"), (out or "not running")
    except Exception as e:
        return False, str(e)[:100]


CHECKS = {
    "heartbeat:calendar_monitor": lambda: check_heartbeat("calendar_monitor"),
    "heartbeat:invite_guard": lambda: check_heartbeat("invite_guard"),
    "heartbeat:plan_runner": lambda: check_heartbeat("plan_runner"),
    "react": check_react,
    "plan_api": check_plan_api,
    "redis": check_redis,
    "ollama": check_ollama,
    "gemma_vision": check_gemma_vision,
    "n8n": check_n8n,
}


def notify_telegram(text: str) -> None:
    token = (os.environ.get("JARVIS_TELEGRAM_BOT_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN", "")).strip()
    chat = os.environ.get("JARVIS_TELEGRAM_NOTIFY_CHAT_ID", "").strip()
    if not chat:
        ids = [c.strip() for c in os.environ.get("JARVIS_TELEGRAM_ALLOWED_CHAT_IDS", "").split(",") if c.strip()]
        chat = ids[0] if ids else ""
    if not token or not chat:
        print(f"[watchdog] telegram not configured — would have sent: {text}", flush=True)
        return
    try:
        data = urllib.parse.urlencode({"chat_id": chat, "text": text[:3900]}).encode()
        urllib.request.urlopen(urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage", data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"}), timeout=10)
    except Exception as e:
        print(f"[watchdog] telegram send failed: {e}", flush=True)


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


def run_once(state: dict) -> dict:
    now = time.time()
    results = {}
    for name, fn in CHECKS.items():
        try:
            ok, detail = fn()
        except Exception as e:
            ok, detail = False, f"check crashed: {e}"
        results[name] = {"ok": ok, "detail": detail}

        entry = state.setdefault(name, {"down_since": None, "alerted": False})
        if ok:
            if entry["alerted"]:
                notify_telegram(f"✅ {name} recovered — {detail}")
            entry["down_since"] = None
            entry["alerted"] = False
        else:
            if entry["down_since"] is None:
                entry["down_since"] = now
            down_for = now - entry["down_since"]
            debounce = DEBOUNCE.get(name, 300)
            if down_for >= debounce and not entry["alerted"]:
                notify_telegram(f"🔴 {name} DOWN for {int(down_for)}s — {detail}")
                entry["alerted"] = True
    return results


def main() -> None:
    once = "--once" in sys.argv
    while True:
        state = load_state()
        results = run_once(state)
        save_state(state)
        summary = ", ".join(f"{k}={'ok' if v['ok'] else 'DOWN'}" for k, v in results.items())
        print(f"[watchdog] {time.strftime('%H:%M:%S')} {summary}", flush=True)
        if once:
            break
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
