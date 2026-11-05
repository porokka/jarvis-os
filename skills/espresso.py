# espresso.py
"""On-demand and scheduled control of the espresso machine (Arduino UNO Q, hostname
Espressomaker, 192.168.0.214).

This skill does NOT schedule itself for the morning auto-brew -- that recurring trigger
lives in an n8n workflow (POST :7900/api/tool {tool: "espresso", args: {action:
"preheat"|"brew", recipe_id: ...}}), same pattern as monitor_printer.py's
jarvis-printer-monitor.json. This module is the on-demand path plus the HTTP call the
n8n trigger hits.

Follows the runtime loader contract (SKILL_NAME / SKILL_DESCRIPTION / TOOLS /
TOOL_MAP / KEYWORDS) used by scripts/plan_runner.py and the ReAct server.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Tuple

SKILL_NAME = "espresso"
SKILL_DESCRIPTION = (
    "Check or trigger the espresso machine (status, pre-heat, brew a recipe, set/clear "
    "the morning auto-brew schedule, read recent brew history). Talks to the machine's "
    "own local HTTP API on the Arduino UNO Q, not the machine's control logic directly."
)

# -- Configuration ---------------------------------------------------------------
ESPRESSO_API_URL = os.getenv("ESPRESSO_API_URL", "http://192.168.0.214:8090").rstrip("/")

# The bearer token lives in KeePass at jarvis/Espressomaker/api. Resolved lazily so
# the vault is only unlocked when the skill actually runs -- same approach
# monitor_printer.py uses for OCTOPRINT_API_KEY.
ESPRESSO_API_TOKEN_KP_PATH = ["jarvis", "Espressomaker", "api"]

PROJECT_ROOT = Path(os.getenv("JARVIS_ROOT", "/mnt/e/coding/jarvis-os"))


def _load_dotenv(path: Path) -> None:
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


def _api_token() -> str:
    """Return the espresso API bearer token: env first, else KeePass (cached in env)."""
    token = os.environ.get("ESPRESSO_API_TOKEN", "").strip()
    if token:
        return token
    try:
        import sys
        sys.path.insert(0, str(PROJECT_ROOT / "scripts"))
        from keepass_secrets import get_keepass
        entry = get_keepass().find_entries(path=ESPRESSO_API_TOKEN_KP_PATH, first=True)
        if entry and entry.password:
            os.environ["ESPRESSO_API_TOKEN"] = entry.password  # cache for the process
            return entry.password
    except Exception as e:
        print(f"[espresso] KeePass lookup failed: {e}", flush=True)
    return ""


# -- Espresso machine API helpers -------------------------------------------------

def _request(method: str, endpoint: str, body: Dict[str, Any] | None = None) -> Tuple[bool, Dict[str, Any]]:
    url = f"{ESPRESSO_API_URL}/{endpoint.lstrip('/')}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={
            "Authorization": f"Bearer {_api_token()}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as response:  # noqa: S310
            return True, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            body_data = json.loads(e.read().decode("utf-8"))
        except Exception:
            body_data = {"error": str(e)}
        return False, body_data
    except urllib.error.URLError as e:
        return False, {"error": f"unreachable: {e}"}


# -- Entrypoint --------------------------------------------------------------------

def exec_espresso(action: str = "status", recipe_id: str | None = None,
                   hour: int | None = None, minute: int | None = None, **_ignored) -> str:
    """Talk to the espresso machine. Returns the text so the agent can speak it."""
    action = (action or "status").lower().strip()

    if not _api_token():
        return ("Espresso machine API token not available. Expected it in KeePass at "
                f"{'/'.join(ESPRESSO_API_TOKEN_KP_PATH)}, or as ESPRESSO_API_TOKEN in "
                f"{PROJECT_ROOT / '.env'}.")

    if action == "status":
        ok, data = _request("GET", "/status")
        if not ok:
            return f"Could not reach the espresso machine at {ESPRESSO_API_URL}: {data.get('error', data)}"
        state = data.get("state")
        fault = data.get("fault")
        if fault:
            return f"Espresso machine is in FAULT: {fault}"
        return f"Espresso machine state: {state}"

    if action == "preheat":
        if not recipe_id:
            return "preheat needs a recipe_id."
        ok, data = _request("POST", "/preheat", {"recipe_id": recipe_id})
        if not ok:
            return f"Pre-heat failed: {data.get('detail', data)}"
        return f"Pre-heating for {recipe_id}."

    if action == "brew":
        if not recipe_id:
            return "brew needs a recipe_id."
        ok, data = _request("POST", "/brew", {"recipe_id": recipe_id})
        if not ok:
            return f"Brew failed to start: {data.get('detail', data)}"
        return f"Brewing {recipe_id}."

    if action == "schedule":
        if recipe_id is None or hour is None or minute is None:
            return "schedule needs recipe_id, hour and minute."
        ok, data = _request("POST", "/schedule", {"hour": hour, "minute": minute, "recipe_id": recipe_id})
        if not ok:
            return f"Could not set the schedule: {data.get('detail', data)}"
        return f"Morning auto-brew set: {recipe_id} at {hour:02d}:{minute:02d}."

    if action == "brew_log":
        ok, data = _request("GET", "/brew-log")
        if not ok:
            return f"Could not read brew history: {data.get('error', data)}"
        if not data:
            return "No brews logged yet."
        last = data[-1]
        return f"{len(data)} brews logged. Most recent: {last.get('recipe_id')} ({last.get('source')})."

    return f"Unknown action: {action}"


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "espresso",
            "description": (
                "Check or control the espresso machine: status, pre-heat, start a brew, "
                "set/clear the morning auto-brew schedule, or read recent brew history. "
                "'JARVIS analyzes and learns preferences' is not implemented by this tool "
                "yet -- it only logs data via brew_log, it doesn't analyze it."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["status", "preheat", "brew", "schedule", "brew_log"],
                        "description": "What to do.",
                    },
                    "recipe_id": {
                        "type": "string",
                        "description": "Recipe id, required for preheat/brew/schedule (e.g. 'espresso', 'flat_white').",
                    },
                    "hour": {"type": "integer", "description": "24h hour, required for action=schedule."},
                    "minute": {"type": "integer", "description": "Minute, required for action=schedule."},
                },
                "required": [],
                "additionalProperties": False,
            },
        },
    },
]

TOOL_MAP = {
    "espresso": exec_espresso,
}

KEYWORDS = {
    "espresso": [
        "espresso machine",
        "coffee machine status",
        "start the coffee",
        "brew coffee",
        "preheat the espresso machine",
        "morning coffee schedule",
        "coffee history",
    ],
}

SKILL_META = {
    "name": SKILL_NAME,
    "description": SKILL_DESCRIPTION,
    "category": "hardware",
    "tags": ["espresso", "coffee", "uno-q", "arduino", "monitoring"],
    "route": "reason",
    "entrypoint": "exec_espresso",
}


if __name__ == "__main__":
    import sys
    print(exec_espresso(sys.argv[1] if len(sys.argv) > 1 else "status"))
