# monitor_printer.py
"""On-demand OctoPrint status and snapshot reporting.

This skill answers "how's the print going?" when asked. It does NOT schedule
itself -- the recurring watch lives in the n8n workflow
`infra/n8n-workflows/jarvis-printer-monitor.json`, which alerts once per state
change instead of on a timer (the same rule scripts/watchdog.py follows).

Follows the runtime loader contract (SKILL_NAME / SKILL_DESCRIPTION / TOOLS /
TOOL_MAP / KEYWORDS) used by scripts/plan_runner.py and the ReAct server.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SKILL_NAME = "monitor_printer"
SKILL_DESCRIPTION = (
    "Report OctoPrint printer state, temperatures and job progress on demand, "
    "optionally with a webcam snapshot. For recurring alerts see the n8n "
    "workflow 'JARVIS - Printer Monitor'."
)

# -- Configuration -------------------------------------------------------------
# OctoPrint 1.11.8 on the Pi. Note: no :5000 -- it is served on port 80.
OCTOPRINT_API_URL = os.getenv("OCTOPRINT_API_URL", "http://192.168.0.246/api").rstrip("/")

# The API key lives in KeePass at jarvis/TAZ5/"octoprint api". Resolved lazily
# so the vault is only unlocked when the skill actually runs -- same approach as
# skills/n8n.py uses for N8N_API_KEY.
# NOTE: the sibling entry jarvis/TAZ5/octoprint is the OctoPrint *web login* for
# user sami, not an API key -- it returns 403 on /api/*. Don't reach for it.
OCTOPRINT_API_KEY_KP_PATH = ["jarvis", "TAZ5", "octoprint api"]

# There is no /api/snapshot endpoint (it 404s). The webcam is proxied at /webcam/.
_DEFAULT_SNAPSHOT = urllib.parse.urljoin(OCTOPRINT_API_URL + "/", "../webcam/?action=snapshot")
OCTOPRINT_SNAPSHOT_URL = os.getenv("OCTOPRINT_SNAPSHOT_URL", _DEFAULT_SNAPSHOT)

PROJECT_ROOT = Path(os.getenv("JARVIS_ROOT", "/mnt/e/coding/jarvis-os"))


def _load_dotenv(path: Path) -> None:
    """Load environment variables from .env file if present."""
    try:
        if not path.exists():
            return
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            if key and key not in os.environ:
                os.environ[key] = val.strip().strip('"').strip("'")
    except Exception:
        pass


_load_dotenv(PROJECT_ROOT / ".env")


def _api_key() -> str:
    """Return the OctoPrint API key: env first, else KeePass (cached in env)."""
    key = os.environ.get("OCTOPRINT_API_KEY", "").strip()
    if key:
        return key
    try:
        import sys
        sys.path.insert(0, str(PROJECT_ROOT / "scripts"))
        from keepass_secrets import get_keepass
        entry = get_keepass().find_entries(path=OCTOPRINT_API_KEY_KP_PATH, first=True)
        if entry and entry.password:
            os.environ["OCTOPRINT_API_KEY"] = entry.password  # cache for the process
            return entry.password
    except Exception as e:
        print(f"[monitor_printer] KeePass lookup failed: {e}", flush=True)
    return ""


# -- OctoPrint API helpers -----------------------------------------------------

def _octoprint_request(endpoint: str) -> Tuple[bool, Dict[str, Any]]:
    """GET an OctoPrint API endpoint.

    Returns (ok, payload). OctoPrint answers 409 with a JSON body such as
    {"error": "Printer is not operational"} whenever the serial link is down --
    that is a normal state, not a transport failure, so the body is parsed and
    returned rather than raised.
    """
    url = f"{OCTOPRINT_API_URL}/{endpoint.lstrip('/')}"
    req = urllib.request.Request(url, headers={"X-Api-Key": _api_key()})
    try:
        with urllib.request.urlopen(req, timeout=10) as response:  # noqa: S310
            return True, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = b""
        try:
            body = e.read()
        except Exception:
            pass
        try:
            return False, json.loads(body.decode("utf-8"))
        except Exception:
            return False, {"error": f"HTTP {e.code}: {e.reason}"}
    except urllib.error.URLError as e:
        return False, {"error": f"OctoPrint unreachable: {e.reason}"}


def get_printer_status() -> Tuple[bool, Dict[str, Any]]:
    """Retrieve printer state and temperatures (409 when the printer is off)."""
    return _octoprint_request("printer")


def get_job_status() -> Tuple[bool, Dict[str, Any]]:
    """Retrieve current job status. Answers 200 even when the printer is off."""
    return _octoprint_request("job")


def get_snapshot_image() -> Optional[bytes]:
    """Retrieve a JPEG frame from the OctoPrint webcam proxy."""
    try:
        req = urllib.request.Request(OCTOPRINT_SNAPSHOT_URL,
                                     headers={"X-Api-Key": _api_key()})
        with urllib.request.urlopen(req, timeout=15) as response:  # noqa: S310
            data = response.read()
        return data or None
    except Exception as e:
        print(f"[monitor_printer] snapshot failed ({OCTOPRINT_SNAPSHOT_URL}): {e}", flush=True)
        return None


# -- Telegram helpers ----------------------------------------------------------

def _chat_ids() -> List[str]:
    """Get configured Telegram chat IDs."""
    explicit = os.environ.get("JARVIS_TELEGRAM_NOTIFY_CHAT_ID", "").strip()
    if explicit:
        return [explicit]
    return [c.strip() for c in os.environ.get("JARVIS_TELEGRAM_ALLOWED_CHAT_IDS", "").split(",") if c.strip()]


def _token() -> str:
    return (os.environ.get("JARVIS_TELEGRAM_BOT_TOKEN")
            or os.environ.get("TELEGRAM_BOT_TOKEN", "")).strip()


def _send_message(text: str) -> bool:
    """Send a plain text message to Telegram."""
    token, chat_ids = _token(), _chat_ids()
    if not token or not chat_ids:
        print(f"[monitor_printer] telegram not configured — would have sent: {text}", flush=True)
        return False

    sent = False
    for chat_id in chat_ids:
        try:
            data = urllib.parse.urlencode({"chat_id": chat_id, "text": text[:3900]}).encode()
            req = urllib.request.Request(
                f"https://api.telegram.org/bot{token}/sendMessage",
                data=data,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            with urllib.request.urlopen(req, timeout=10) as response:  # noqa: S310
                if json.loads(response.read().decode("utf-8")).get("ok"):
                    sent = True
        except Exception as e:
            print(f"[monitor_printer] telegram sendMessage failed: {e}", flush=True)
    return sent


def _send_photo(image_data: bytes, caption: str) -> bool:
    """Send a photo with caption to Telegram."""
    token, chat_ids = _token(), _chat_ids()
    if not token or not chat_ids:
        return False

    boundary = "boundary_jarvis_monitor"
    sent = False

    for chat_id in chat_ids:
        body: List[bytes] = []

        def part(name: str, value: str) -> None:
            body.append(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
            )

        part("chat_id", str(chat_id))
        if caption:
            part("caption", caption[:1000])

        body.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; '
            f'filename="snapshot.jpg"\r\nContent-Type: image/jpeg\r\n\r\n'.encode()
        )
        body.append(image_data)
        body.append(f"\r\n--{boundary}--\r\n".encode())

        try:
            req = urllib.request.Request(
                f"https://api.telegram.org/bot{token}/sendPhoto",
                data=b"".join(body),
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            )
            with urllib.request.urlopen(req, timeout=15) as response:  # noqa: S310
                if json.loads(response.read().decode("utf-8")).get("ok"):
                    sent = True
        except Exception as e:
            print(f"[monitor_printer] telegram sendPhoto failed: {e}", flush=True)

    return sent


# -- Status formatting ---------------------------------------------------------

def _fmt_duration(seconds: Any) -> Optional[str]:
    try:
        seconds = int(seconds)
    except (TypeError, ValueError):
        return None
    if seconds <= 0:
        return None
    return f"{seconds // 3600}h {(seconds % 3600) // 60}m"


def format_status_update(printer_ok: bool, printer_data: Dict[str, Any],
                         job_data: Dict[str, Any]) -> str:
    """Format printer and job status into a readable string."""
    lines: List[str] = ["\U0001F5A8️ Printer Status:"]

    if not printer_ok:
        lines.append(f"   State: {printer_data.get('error', 'unavailable')}")
    else:
        # /api/printer returns "temperature" at the TOP level, not under "state".
        state = printer_data.get("state", {}) or {}
        temp = printer_data.get("temperature", {}) or {}
        tool0 = temp.get("tool0", {}) or {}
        bed = temp.get("bed", {}) or {}
        lines.append(f"   State: {state.get('text', 'Unknown')}")
        if tool0:
            lines.append(f"   Nozzle: {tool0.get('actual', '?')}°C / {tool0.get('target', 0)}°C")
        if bed:
            lines.append(f"   Bed:    {bed.get('actual', '?')}°C / {bed.get('target', 0)}°C")

    job = job_data.get("job", {}) or {}
    progress = job_data.get("progress", {}) or {}
    job_file = job.get("file") or {}
    filename = job_file.get("name")

    if filename:
        lines.append(f"\n\U0001F4C4 Current Job: {filename}")

        # Every progress field is null when idle -- .get(k, 0) still returns None.
        completion = progress.get("completion")
        if completion is not None:
            lines.append(f"   Progress: {float(completion):.1f}%")

        elapsed = _fmt_duration(progress.get("printTime"))
        if elapsed:
            lines.append(f"   Elapsed: {elapsed}")

        remaining = _fmt_duration(progress.get("printTimeLeft"))
        if remaining:
            lines.append(f"   Remaining: {remaining}")

        size = job_file.get("size")
        if size:
            lines.append(f"   Size: {size / (1024 * 1024):.1f} MB")
    else:
        lines.append(f"\n\U0001F4C4 No job loaded ({job_data.get('state', 'unknown')})")

    return "\n".join(lines)


# -- State-change detection (the recurring path) -------------------------------
#
# Alert once per transition, never per poll. Same rule as scripts/watchdog.py:
# remember the last state on disk, alert on the edge, debounce the flappy one.
# A 5-minute check that reported unconditionally would be 288 messages a day.

STATE_FILE = Path(os.getenv("JARVIS_PRINTER_STATE",
                            str(PROJECT_ROOT / "data" / "printer_monitor_state.json")))

# How long the printer must stay unreachable before we say so. The serial link
# drops briefly on its own; watchdog.py debounces its soft checks the same way.
OFFLINE_DEBOUNCE_SECONDS = int(os.getenv("JARVIS_PRINTER_OFFLINE_DEBOUNCE", "540"))


def _load_state() -> Dict[str, Any]:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_state(state: Dict[str, Any]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


def _classify(job_state: str) -> str:
    """Reduce OctoPrint's many state strings to one token we can compare."""
    if job_state.startswith("Printing"):
        return "printing"
    if job_state.startswith(("Paused", "Pausing")):
        return "paused"
    if job_state.startswith("Cancel"):
        return "cancelled"
    if any(w in job_state for w in ("Error", "Offline", "Closed")):
        return "offline"
    if job_state.startswith(("Operational", "Finishing")):
        return "idle"
    return "unknown"


def check_and_notify() -> Dict[str, Any]:
    """Poll once and alert only if the printer changed state."""
    _, job_data = get_job_status()
    job_state = str(job_data.get("state") or "Unknown")
    state = _classify(job_state)
    job_file = (job_data.get("job") or {}).get("file") or {}
    filename = job_file.get("name")
    completion = (job_data.get("progress") or {}).get("completion")

    key = f"{state}:{filename}" if state in ("printing", "paused") else state

    st = _load_state()
    prev_key, prev_state = st.get("last_key"), st.get("last_state")
    prev_file, prev_pct = st.get("last_file"), st.get("last_pct")
    now = time.time()

    if state in ("printing", "paused") and completion is not None:
        st["last_pct"] = completion

    # Debounce 'offline' before it is allowed to become the current state.
    if state == "offline":
        # setdefault is not enough: the key exists and holds None once we have
        # been online, and None is not a timestamp.
        if st.get("offline_since") is None:
            st["offline_since"] = now
        if now - st["offline_since"] < OFFLINE_DEBOUNCE_SECONDS:
            _save_state(st)
            return {"changed": False, "state": state, "reason": "offline debounce"}
    else:
        st["offline_since"] = None

    if key == prev_key:
        _save_state(st)
        return {"changed": False, "state": state}

    pct = lambda v: "?" if v is None else f"{float(v):.1f}"  # noqa: E731
    message = None

    if state == "printing" and prev_state != "printing":
        message = f"\U0001F5A8️ Print started: {filename}"
    elif state == "printing":
        message = f"\U0001F5A8️ New print started: {filename} (previous: {prev_file})"
    elif state == "paused":
        message = f"⏸️ Print paused at {pct(completion)}%: {filename}"
    elif state == "idle" and prev_state == "printing":
        message = f"✅ Print finished: {prev_file}"
    elif state == "cancelled":
        message = f"\U0001F6AB Print cancelled at {pct(prev_pct)}%: {prev_file or filename}"
    elif state == "offline" and prev_state == "printing":
        message = (f"\U0001F534 Printer went offline MID-PRINT at {pct(prev_pct)}% "
                   f"— {prev_file}\n{job_state}")
    elif state == "offline":
        message = f"\U0001F534 Printer offline — {job_state}"
    elif prev_state == "offline":
        message = f"\U0001F7E2 Printer back online — {job_state}"

    st["last_key"] = key
    st["last_state"] = state
    st["last_file"] = filename or prev_file
    if state == "idle":
        st["last_pct"] = None
    _save_state(st)

    if not message:
        return {"changed": True, "state": state, "notified": False}

    return {"changed": True, "state": state, "notified": _send_message(message),
            "message": message}


# -- Entrypoint ----------------------------------------------------------------

def exec_monitor_printer(action: str = "status", **_ignored) -> str:
    """Report printer status now. Returns the text so the agent can speak it."""
    action = (action or "status").lower().strip()

    if not _api_key():
        return ("OctoPrint API key not available. Expected it in KeePass at "
                f"{'/'.join(OCTOPRINT_API_KEY_KP_PATH)}, or as OCTOPRINT_API_KEY "
                f"in {PROJECT_ROOT / '.env'}.")

    if action == "check":
        # The recurring path, called by the n8n Schedule trigger via
        # POST /api/tool. Silent unless the printer actually changed state.
        result = check_and_notify()
        if not result.get("changed"):
            return f"No change ({result['state']})."
        return result.get("message") or f"State is now {result['state']}."

    if action == "snapshot":
        image_data = get_snapshot_image()
        if not image_data:
            return f"Could not fetch a snapshot from {OCTOPRINT_SNAPSHOT_URL}."
        caption = f"\U0001F4F8 Print Snapshot - {time.strftime('%Y-%m-%d %H:%M:%S')}"
        if _send_photo(image_data, caption):
            return "Snapshot sent to Telegram."
        return (f"Fetched a {len(image_data) // 1024} KB snapshot but could not "
                "deliver it to Telegram (check JARVIS_TELEGRAM_BOT_TOKEN and the "
                "chat IDs).")

    if action != "status":
        return f"Unknown action: {action}"

    printer_ok, printer_data = get_printer_status()
    job_ok, job_data = get_job_status()
    if not job_ok and not printer_ok:
        return (f"Could not reach OctoPrint at {OCTOPRINT_API_URL}: "
                f"{printer_data.get('error', 'unknown error')}")

    status_msg = format_status_update(printer_ok, printer_data, job_data)

    # Only bother with a photo when something is actually on the bed.
    if (job_data.get("state") or "").startswith(("Printing", "Paused")):
        image_data = get_snapshot_image()
        if image_data:
            _send_photo(image_data, f"\U0001F4F8 {time.strftime('%H:%M')} - {status_msg[:900]}")

    return status_msg


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "monitor_printer",
            "description": (
                "Report the 3D printer's current state, temperatures and job progress "
                "from OctoPrint. Use when asked how the print is going. "
                "action='snapshot' sends a webcam photo to Telegram instead."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["status", "snapshot", "check"],
                        "description": (
                            "status = state + progress text; snapshot = webcam photo; "
                            "check = scheduled state-change check (used by n8n, not by chat)."
                        ),
                    },
                },
                "required": [],
                "additionalProperties": False,
            },
        },
    },
]

TOOL_MAP = {
    "monitor_printer": exec_monitor_printer,
}

KEYWORDS = {
    "monitor_printer": [
        "printer status",
        "octoprint status",
        "print progress",
        "3d printer update",
        "print snapshot",
        "how is the print",
        "check printer",
        "printing status",
    ],
}

SKILL_META = {
    "name": SKILL_NAME,
    "description": SKILL_DESCRIPTION,
    "category": "hardware",
    "tags": ["octoprint", "3d-printer", "monitoring", "status"],
    "route": "reason",
    "entrypoint": "exec_monitor_printer",
}


if __name__ == "__main__":
    import sys
    print(exec_monitor_printer(sys.argv[1] if len(sys.argv) > 1 else "status"))
