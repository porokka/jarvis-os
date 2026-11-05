"""
JARVIS Skill — deliver plan-built apps to the phone.

Zips a plan's output (staging/tested preferred, dev fallback) and sends it
through Telegram with the JARVIS_APP caption. The Termux receiver on the
phone (scripts/termux_app_runner.py) unzips it and serves it at a local
link so the developed app can be tested on the phone from anywhere.
"""

import os
import sys
from pathlib import Path
from typing import Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

SKILL_NAME = "app_delivery"
SKILL_DESCRIPTION = "Send a plan-built app to the phone as a zip over Telegram (Termux serves it locally)"
SKILL_VERSION = "1.0.0"
SKILL_AUTHOR = "Sami Porokka"
SKILL_CATEGORY = "developer"
SKILL_TAGS = ["app", "deploy", "phone", "telegram", "zip", "termux", "mobile"]
SKILL_REQUIREMENTS = []

SKILL_META = {
    "name": SKILL_NAME,
    "description": SKILL_DESCRIPTION,
    "version": SKILL_VERSION,
    "author": SKILL_AUTHOR,
    "category": SKILL_CATEGORY,
    "tags": SKILL_TAGS,
    "requirements": SKILL_REQUIREMENTS,
    "writes_files": True,
    "reads_files": True,
    "network_access": True,
    "entrypoint": "exec_send_app_zip",
    "route": "tools",
}


def _active_plan_id() -> Optional[str]:
    try:
        import redis
        r = redis.Redis(host=os.getenv("JARVIS_REDIS_HOST", "localhost"),
                        port=int(os.getenv("JARVIS_REDIS_PORT", 6379)),
                        decode_responses=True)
        return r.get("jarvis:active_plan_id")
    except Exception:
        return None


def exec_send_app_zip(plan_id: str = "") -> str:
    """Zip a plan's staged output and send to the phone via Telegram."""
    pid = (plan_id or "").strip() or _active_plan_id()
    if not pid:
        return "Error: no plan_id given and no active plan found."
    try:
        from plan_runner import send_app_zip_telegram
        result = send_app_zip_telegram(pid)
    except Exception as e:
        return f"App delivery failed: {e}"

    if result.get("ok"):
        return (
            f"App {pid} zipped ({result.get('size_kb', '?')} KB) and sent to Telegram. "
            "The phone's Termux runner will unzip and reply with a local link."
        )
    return f"App delivery failed: {result.get('error', 'unknown error')}"


def exec_phone_app_control(action: str, plan_id: str = "") -> str:
    """Control the phone's Termux app server by sending a JARVIS_APPCTL
    command into the shared Telegram channel (the runner listens for it)."""
    import urllib.parse
    import urllib.request

    action = (action or "status").strip().lower()
    if action not in ("stop", "start", "status", "list", "serve", "on", "off"):
        return "Valid actions: stop, start, status, list, serve <plan_id>"
    if action == "off":
        action = "stop"
    if action == "on":
        action = "start"

    cmd = f"JARVIS_APPCTL {action}"
    if action == "serve" and plan_id:
        cmd += f" {plan_id.strip()}"

    token = os.environ.get("JARVIS_TELEGRAM_BOT_TOKEN", "").strip()
    chat_ids = [
        c.strip()
        for c in os.environ.get("JARVIS_TELEGRAM_ALLOWED_CHAT_IDS", "").split(",")
        if c.strip()
    ]
    if not token or not chat_ids:
        return "Telegram credentials not configured."

    sent = 0
    for chat_id in chat_ids:
        try:
            payload = urllib.parse.urlencode({"chat_id": chat_id, "text": cmd}).encode()
            urllib.request.urlopen(
                urllib.request.Request(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    data=payload,
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                ),
                timeout=10,
            )
            sent += 1
        except Exception:
            pass
    if sent:
        return f"Sent '{cmd}' to the phone app runner — it will reply in Telegram."
    return "Failed to send the control command."


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "send_app_zip",
            "description": (
                "Send a plan-built app to the user's phone: zips the plan's staged files "
                "and delivers them via Telegram; the phone unzips and serves the app at a "
                "local link. Use when the user asks to test/run/see a built app on their phone."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "plan_id": {
                        "type": "string",
                        "description": "Plan ID (e.g. PLAN-20260706-001-2). Defaults to the active plan.",
                    },
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "phone_app_control",
            "description": (
                "Control the app server running on the user's phone (Termux): "
                "stop/start the served app, check status, list received apps, "
                "or serve a specific plan's app."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["stop", "start", "status", "list", "serve"],
                        "description": "What to do with the phone app server.",
                    },
                    "plan_id": {
                        "type": "string",
                        "description": "Plan ID, only for action=serve.",
                    },
                },
                "required": ["action"],
                "additionalProperties": False,
            },
        },
    },
]

TOOL_MAP = {
    "send_app_zip": exec_send_app_zip,
    "phone_app_control": exec_phone_app_control,
}

KEYWORDS = {
    "send_app_zip": [
        "send app", "app to phone", "test on phone", "run on phone",
        "send to mobile", "app zip", "try the app", "open app on phone",
    ],
    "phone_app_control": [
        "stop app on phone", "start app on phone", "phone app status",
        "app server", "stop the app", "turn off app", "list phone apps",
    ],
}

SKILL_EXAMPLES = [
    {"command": "send the app to my phone", "tool": "send_app_zip", "args": {}},
    {"command": "send PLAN-20260706-001-2 to mobile", "tool": "send_app_zip", "args": {"plan_id": "PLAN-20260706-001-2"}},
]
