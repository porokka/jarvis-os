"""
JARVIS OS — Claude Code Telegram bridge.

Lets Sami message the actual Claude Code CLI through the SAME Telegram bot/
feed jarvis-os already uses, for the kind of local-machine work (WSL
services, e:/coding files, Ollama/GPU diagnostics) a chat-only assistant
can't do. Triggered by a prefix in telegram_watcher.py's handle_message —
this module only owns the CLI invocation and session continuity.

Auth: a long-lived OAuth token (`claude setup-token`), sourced from
~/.config/claude-code/token.env (chmod 600, NOT jarvis-os's shared .env —
this is Claude Code's own credential, not an application secret). A regular
interactive login would expire and there'd be nobody at the keyboard to
re-authenticate while this runs unattended.

Permission mode: --permission-mode auto, not --dangerously-skip-permissions
or an interactive mode — matches the "Auto Mode" posture Claude Code itself
already runs under: proceed without stopping for routine confirmations, but
without blanket-bypassing every safety check either. There is no human
watching a prompt to click "allow" here, so anything requiring interactive
confirmation would just hang until the process timeout kills it.

Session continuity: --resume <last_session_id> so a string of Telegram
messages continues one conversation instead of Claude re-discovering
context from scratch every message. Falls back to a fresh session if resume
fails (e.g. the session aged out).
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

TOKEN_ENV_FILE = Path.home() / ".config" / "claude-code" / "token.env"
SESSION_STATE_FILE = Path.home() / ".config" / "claude-code" / "bridge_session.json"
WORKDIR = os.environ.get("CLAUDE_BRIDGE_WORKDIR", "/mnt/e/coding")
TIMEOUT_SEC = int(os.environ.get("CLAUDE_BRIDGE_TIMEOUT_SEC", "1800"))  # 30 min — real coding tasks can run long


def _read_token() -> str | None:
    """Parse CLAUDE_CODE_OAUTH_TOKEN out of the env file without sourcing it
    through a shell (avoids the token ever touching a subprocess argv where
    `ps` could see it — passed via env dict instead)."""
    if not TOKEN_ENV_FILE.exists():
        return None
    for line in TOKEN_ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("export CLAUDE_CODE_OAUTH_TOKEN="):
            value = line.split("=", 1)[1].strip()
            return value.strip("'\"")
    return None


def _load_session_id() -> str | None:
    try:
        return json.loads(SESSION_STATE_FILE.read_text(encoding="utf-8")).get("session_id")
    except Exception:
        return None


def _save_session_id(session_id: str) -> None:
    try:
        SESSION_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        SESSION_STATE_FILE.write_text(json.dumps({"session_id": session_id}), encoding="utf-8")
    except Exception:
        pass


def _run_claude(prompt: str, resume: str | None) -> dict:
    token = _read_token()
    if not token:
        raise RuntimeError(
            f"No Claude Code token at {TOKEN_ENV_FILE} — run `claude setup-token` "
            "in a WSL terminal first."
        )

    env = {**os.environ, "CLAUDE_CODE_OAUTH_TOKEN": token}
    cmd = ["claude", "-p", prompt, "--permission-mode", "auto", "--output-format", "json"]
    if resume:
        cmd += ["--resume", resume]

    proc = subprocess.run(
        cmd, cwd=WORKDIR, env=env,
        capture_output=True, text=True, timeout=TIMEOUT_SEC,
    )
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise RuntimeError(
            f"claude CLI exit {proc.returncode}, non-JSON output: "
            f"{(proc.stdout or proc.stderr or '<empty>')[:500]}"
        )


def ask_claude(prompt: str) -> str:
    """Send one message to the Claude Code bridge session, return the reply
    text. Never raises — errors come back as a readable string so the
    Telegram reply always says something instead of the message just
    vanishing (the exact failure mode fixed elsewhere in jarvis-os
    tonight for silent dead ends)."""
    resume = _load_session_id()
    try:
        data = _run_claude(prompt, resume)
    except subprocess.TimeoutExpired:
        return f"⏱️ Claude Code didn't finish within {TIMEOUT_SEC // 60} min — still might be working, try asking for status."
    except Exception as e:
        return f"❌ Couldn't reach Claude Code: {e}"

    session_id = data.get("session_id")
    if session_id:
        _save_session_id(session_id)

    if data.get("is_error"):
        result = data.get("result", "unknown error")
        # A stale/invalid --resume id is the one error worth auto-retrying
        # fresh rather than surfacing — everything else (auth, real task
        # failures) should be reported, not silently swallowed.
        if resume and ("session" in str(result).lower() or "resume" in str(result).lower()):
            try:
                data = _run_claude(prompt, resume=None)
                session_id = data.get("session_id")
                if session_id:
                    _save_session_id(session_id)
                if not data.get("is_error"):
                    return data.get("result", "") or "(empty reply)"
            except Exception:
                pass
        return f"❌ Claude Code error: {result}"

    return data.get("result", "") or "(empty reply)"
