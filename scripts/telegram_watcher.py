from __future__ import annotations

import json
import os
import sys
import urllib.request
from pathlib import Path


PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from services.telegram_gateway import TelegramGateway  # noqa: E402


VAULT_DIR = Path(
    os.environ.get(
        "JARVIS_VAULT_DIR",
        "D:/Jarvis_vault" if os.name == "nt" else "/mnt/d/Jarvis_vault",
    )
)

REACT_SERVER = os.environ.get("JARVIS_REACT_SERVER", "http://127.0.0.1:7900")


def _identity_context(update: dict | None) -> str:
    """System line telling JARVIS who is talking (from telegram_users registry)."""
    try:
        from services import telegram_users
        message = (update or {}).get("message") or (update or {}).get("channel_post") or {}
        frm = message.get("from", {}) or {}
        user_id = frm.get("id")
        if user_id is None:
            return ""
        return telegram_users.identity_context(user_id, frm.get("first_name", ""))
    except Exception:
        return ""


def call_jarvis_chat(text: str, update: dict | None = None) -> str:
    messages = []
    identity = _identity_context(update)
    if identity:
        messages.append({"role": "system", "content": identity})
    messages.append({"role": "user", "content": text})

    payload = {
        "source": "telegram",
        "messages": messages,
        "stream": False,
    }

    req = urllib.request.Request(
        f"{REACT_SERVER}/api/chat",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    # 20 min — deep-agent loops on broad/multi-destination travel queries can
    # legitimately run 8 steps x 1-3 min each. A shorter timeout here doesn't
    # stop react_server from finishing the work, it just disconnects before
    # the result comes back — react then hits BrokenPipeError writing the
    # response and the answer is silently lost. Found live 2026-08-18.
    with urllib.request.urlopen(req, timeout=1200) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    return data.get("message", {}).get("content", "") or ""


def emit_event(event_type: str, message: str, data: dict | None = None) -> None:
    print(json.dumps({"type": event_type, "message": message, "data": data or {}}, ensure_ascii=False), flush=True)


# Prefix that routes a message to the actual Claude Code CLI (see
# claude_bridge.py) instead of Jarvis's own Ollama-backed pipeline — same
# bot, same chat, same allowlist (already enforced upstream in
# TelegramGateway before handle_message is ever called), just a different
# backend for local-machine work Jarvis itself can't do.
CLAUDE_TRIGGER_PREFIXES = ("/claude", "claude:")


def handle_message(text: str, update: dict) -> str:
    stripped = (text or "").strip()
    lowered = stripped.lower()
    for prefix in CLAUDE_TRIGGER_PREFIXES:
        if lowered.startswith(prefix):
            from claude_bridge import ask_claude
            prompt = stripped[len(prefix):].strip()
            if not prompt:
                return "Say what you want Claude Code to do after the prefix, e.g. `/claude check jarvis-react logs`."
            return ask_claude(prompt)

    return call_jarvis_chat(text, update)


if __name__ == "__main__":
    gateway = TelegramGateway(VAULT_DIR)
    emit_event("telegram_start", "Telegram watcher started", {})
    gateway.poll_forever(handle_message=handle_message, emit_event=emit_event)