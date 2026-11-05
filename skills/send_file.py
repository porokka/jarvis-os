# skills/send_file.py
"""Send a file to the user's phone via Telegram (sendDocument).

Examples the router should map here:
  "send me the jarvis-os readme to telegram"
  "send the plan readme to my phone"
  "send /mnt/e/coding/jarvis-os/CHANGELOG.md to mobile"

Accepts a real path or a friendly reference and resolves it before sending.
Reuses the same Telegram credentials as the plan-runner notifier.
"""
from __future__ import annotations

import json
import mimetypes
import os
import urllib.request
from pathlib import Path
from typing import List, Optional

SKILL_NAME = "send_file"
SKILL_DESCRIPTION = (
    "Send a file to the user's phone via Telegram. Accepts an absolute path or a "
    "friendly reference like 'jarvis readme', 'changelog', or a plan id."
)

PROJECT_ROOT = Path(os.getenv("JARVIS_ROOT", "/mnt/e/coding/jarvis-os"))
VAULT_ROOT = Path(os.getenv("VAULT_DIR", "/mnt/d/Jarvis_vault"))
STAGING_ROOT = Path(os.getenv("JARVIS_STAGING_ROOT", "/mnt/e/coding/staging"))
MAX_BYTES = 45 * 1024 * 1024  # Telegram bot sendDocument limit is 50 MB


# ── .env self-load (nohup launches don't get systemd EnvironmentFile) ────────────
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


# ── Path resolution ──────────────────────────────────────────────────────────────
def _active_plan_id() -> Optional[str]:
    try:
        import sys as _sys
        _sys.path.insert(0, str(PROJECT_ROOT / "scripts"))
        from plan_runner import _redis  # type: ignore
        return _redis().get("jarvis:active_plan_id") or None
    except Exception:
        return None


def _plan_output_file(plan_id: Optional[str]) -> Optional[Path]:
    """Return a representative doc from a plan's staging output (README > *.md > index.html)."""
    pid = plan_id or _active_plan_id()
    if not pid:
        return None
    for base in (STAGING_ROOT / "tested" / pid, STAGING_ROOT / "dev" / pid,
                 PROJECT_ROOT / "staging" / "tested" / pid, PROJECT_ROOT / "staging" / "dev" / pid):
        if not base.exists():
            continue
        for pat in ("README*", "readme*", "*.md", "index.html", "*"):
            hits = sorted(base.glob(pat))
            hits = [h for h in hits if h.is_file()]
            if hits:
                return hits[0]
    return None


def _resolve(ref: str) -> Optional[Path]:
    ref = (ref or "").strip()
    if not ref:
        return None

    # 1) direct path
    p = Path(ref)
    if p.is_file():
        return p
    if (PROJECT_ROOT / ref).is_file():
        return PROJECT_ROOT / ref

    low = ref.lower()

    # 2) plan references — "plan readme", "plan PLAN-20260709-002", a bare plan id
    if "plan" in low or low.startswith("plan-") or low.startswith("adhoc-"):
        tokens = [t for t in ref.replace(",", " ").split() if t.upper().startswith(("PLAN-", "ADHOC-"))]
        return _plan_output_file(tokens[0] if tokens else None)

    # 3) well-known docs
    known = {
        "readme": PROJECT_ROOT / "README.md",
        "changelog": PROJECT_ROOT / "CHANGELOG.md",
        "architecture": PROJECT_ROOT / "docs" / "ARCHITECTURE.md",
        "skills": PROJECT_ROOT / "docs" / "SKILLS.md",
        "jarvis.md": PROJECT_ROOT / "JARVIS.md",
        "personality": PROJECT_ROOT / "JARVIS.md",
        "runbook": VAULT_ROOT / "Projects" / "OperationJarvis" / "runbook.md",
    }
    for key, path in known.items():
        if key in low and path.is_file():
            return path

    # 4) filename search under project root then vault (shallow-ish, capped)
    name = Path(ref).name
    for root in (PROJECT_ROOT, VAULT_ROOT):
        for hit in root.rglob(name):
            if hit.is_file() and "node_modules" not in hit.parts:
                return hit
    return None


# ── Telegram send ────────────────────────────────────────────────────────────────
def _chat_ids() -> List[str]:
    explicit = os.environ.get("JARVIS_TELEGRAM_NOTIFY_CHAT_ID", "").strip()
    if explicit:
        return [explicit]
    return [c.strip() for c in os.environ.get("JARVIS_TELEGRAM_ALLOWED_CHAT_IDS", "").split(",") if c.strip()][:1]


def _send_document(path: Path, caption: str) -> dict:
    token = (os.environ.get("JARVIS_TELEGRAM_BOT_TOKEN")
             or os.environ.get("TELEGRAM_BOT_TOKEN", "")).strip()
    chat_ids = _chat_ids()
    if not token or not chat_ids:
        return {"ok": False, "error": "Telegram credentials not configured"}

    content = path.read_bytes()
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    boundary = "boundary_jarvis_sendfile"
    sent = 0
    last_err = ""
    for chat_id in chat_ids:
        body: list[bytes] = []

        def part(name: str, value: str) -> None:
            body.append(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
            )

        part("chat_id", str(chat_id))
        if caption:
            part("caption", caption[:1000])
        body.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="document"; '
            f'filename="{path.name}"\r\nContent-Type: {mime}\r\n\r\n'.encode()
        )
        body.append(content)
        body.append(f"\r\n--{boundary}--\r\n".encode())
        try:
            req = urllib.request.Request(
                f"https://api.telegram.org/bot{token}/sendDocument",
                data=b"".join(body),
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            )
            with urllib.request.urlopen(req, timeout=60) as resp:
                if json.loads(resp.read()).get("ok"):
                    sent += 1
                else:
                    last_err = "Telegram API returned ok=false"
        except Exception as e:
            last_err = str(e)

    if sent:
        return {"ok": True, "sent": sent, "file": str(path), "size_kb": round(len(content) / 1024, 1)}
    return {"ok": False, "error": last_err or "send failed"}


# ── Executor ────────────────────────────────────────────────────────────────────
def exec_send_file(path: str = "", caption: str = "", **_ignored) -> str:
    ref = path or _ignored.get("file") or _ignored.get("query") or ""
    target = _resolve(ref)
    if target is None:
        return (f"Could not find a file for '{ref}'. Give an absolute path, a plan id, "
                f"or a known doc (readme, changelog, architecture, skills, runbook).")
    if not target.is_file():
        return f"Not a file: {target}"
    if target.stat().st_size > MAX_BYTES:
        return f"File too large for Telegram ({round(target.stat().st_size/1024/1024, 1)} MB > 45 MB): {target}"

    cap = caption or target.name
    result = _send_document(target, cap)
    if result.get("ok"):
        return f"Sent {target.name} ({result['size_kb']} KB) to your phone via Telegram."
    return f"Failed to send {target.name}: {result.get('error')}"


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "send_file",
            "description": (
                "Send a file to the user's phone via Telegram. Use when the user asks to "
                "'send X to my phone / telegram / mobile'. The path may be an absolute path, "
                "a plan id (sends that plan's readme/main doc), or a known doc name "
                "(readme, changelog, architecture, skills, runbook)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "File path or friendly reference, e.g. 'readme', 'plan readme', "
                                       "'PLAN-20260709-002', '/mnt/e/coding/jarvis-os/CHANGELOG.md'.",
                    },
                    "caption": {
                        "type": "string",
                        "description": "Optional caption to attach. Defaults to the filename.",
                    },
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        },
    },
]

TOOL_MAP = {
    "send_file": exec_send_file,
}

KEYWORDS = {
    "send_file": [
        "send file",
        "send to phone",
        "send to telegram",
        "send to mobile",
        "send me the readme",
        "send readme",
        "send the plan",
        "send document",
        "telegram file",
        "to my phone",
    ],
}

SKILL_META = {
    "name": SKILL_NAME,
    "description": SKILL_DESCRIPTION,
    "category": "communication",
    "tags": ["telegram", "mobile", "file", "send"],
    "route": "reason",
    "entrypoint": "exec_send_file",
}
