# skills/recent_emails.py
"""
"Any important emails?" answered from what n8n's IMAP monitors already
captured — NOT a fresh live IMAP fetch. n8n owns monitoring (Email/Orders/Info
Monitor workflows poll Titan every ~1min and POST each new message to
/api/events); this just reads that log. skills/email_skill.py is for actions
n8n can't do — send, full-text search across the whole mailbox, fetching one
specific message's full body — not for "what came in recently" (that path was
previously broken: config/email.json had no username/password at all for the
read-side actions, so any "check my email" request that got routed there came
back "Email not configured" even though n8n had already captured real mail).
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

SKILL_NAME = "recent_emails"
SKILL_DESCRIPTION = "Check what email/order/info messages n8n's IMAP monitors captured recently — for 'any important emails', 'check my email', 'new emails today'."

EVENTS_FILE = Path(os.getenv("JARVIS_BRIDGE_DIR", "/tmp/jarvis")) / "react_events.jsonl"
EMAIL_EVENT_TYPES = {"email", "order_email", "info_email"}

# Crude "looks automated/promotional" heuristic — only affects grouping/order
# in the reply, every captured message is still included.
_PROMO_MARKERS = ("noreply", "no-reply", "no.reply", "newsletter", "notifications@",
                  "mkt.", "marketing@", "@e.crm.", "@newsletter.")


def _looks_promotional(sender: str) -> bool:
    s = (sender or "").lower()
    return any(m in s for m in _PROMO_MARKERS)


def _load_events() -> list[dict]:
    if not EVENTS_FILE.exists():
        return []
    out = []
    for line in EVENTS_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except Exception:
            continue
    return out


def get_recent_email_events(hours: int = 24, mailbox: str = "") -> list[dict]:
    """Importable helper — used by this skill's tool and by email_skill.py's
    'inbox'/'recent' action, so whichever tool the router picks still returns
    real n8n-captured data instead of a broken live-IMAP attempt."""
    cutoff = time.time() - max(1, int(hours)) * 3600
    items = []
    for ev in _load_events():
        if ev.get("type") not in EMAIL_EVENT_TYPES:
            continue
        if ev.get("ts", 0) < cutoff:
            continue
        if mailbox:
            hay = f"{ev.get('type','')} {ev.get('data',{}).get('mailbox','')}".lower()
            if mailbox.lower() not in hay:
                continue
        items.append(ev)
    items.sort(key=lambda e: e.get("ts", 0), reverse=True)
    return items


def format_recent_emails(items: list[dict], hours: int) -> str:
    if not items:
        return (f"No new emails captured by monitoring in the last {hours}h "
                f"(monitored: poro-it inbox, orders@alchemians, info@alchemians). "
                f"Note: this only covers mailboxes n8n actively polls — not Gmail.")

    likely, promo = [], []
    for e in items:
        (promo if _looks_promotional(e.get("data", {}).get("from", "")) else likely).append(e)

    def fmt(e: dict) -> str:
        d = e.get("data", {})
        t = (e.get("time") or "")[11:16]
        tag = {"order_email": "[orders]", "info_email": "[info]"}.get(e.get("type"), "")
        return f"  {t} {tag} {d.get('from','?')[:55]} — {d.get('subject','?')[:75]}"

    lines = [f"{len(items)} email(s) captured in the last {hours}h "
             f"(monitored: poro-it inbox, orders@alchemians, info@alchemians):"]
    if likely:
        lines.append(f"\nLikely worth a look ({len(likely)}):")
        lines.extend(fmt(e) for e in likely)
    if promo:
        lines.append(f"\nLooks promotional/automated ({len(promo)}):")
        lines.extend(fmt(e) for e in promo)
    return "\n".join(lines)


def exec_recent_emails(hours: int = 24, mailbox: str = "", **_ignored) -> str:
    items = get_recent_email_events(hours=hours, mailbox=mailbox)
    return format_recent_emails(items, hours)


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "recent_emails",
            "description": (
                "Check email/order/info messages n8n's IMAP monitors have already captured "
                "(poro-it inbox, orders@alchemians, info@alchemians) — use this for 'any "
                "important emails', 'check my email', 'new emails today/this week', 'anything "
                "from orders'. This reads what's already been monitored, so it's instant and "
                "always available — prefer it over the 'email' tool's inbox/recent/read actions, "
                "which attempt a live mailbox connection and only cover a single account. Does "
                "NOT search full mailbox history or fetch a full message body — for that, use "
                "the 'email' tool's search/read actions instead."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "hours": {"type": "integer", "description": "Look back this many hours (default 24)."},
                    "mailbox": {"type": "string",
                                "description": "Optional filter: 'poro-it', 'orders', or 'info'. Omit for all."},
                },
                "additionalProperties": False,
            },
        },
    },
]

TOOL_MAP = {"recent_emails": exec_recent_emails}

KEYWORDS = {
    "recent_emails": [
        "important emails", "any emails", "check my email", "check email",
        "new emails", "emails today", "emails this week", "recent emails",
        "anything important", "did i get any emails", "inbox check",
    ],
}

SKILL_META = {
    "name": SKILL_NAME,
    "description": SKILL_DESCRIPTION,
    "category": "communication",
    "tags": ["email", "monitoring", "n8n", "inbox"],
    "route": "reason",
    "entrypoint": "exec_recent_emails",
    "intent_aliases": [
        "any important emails", "check my email", "new emails", "recent emails",
        "emails last 24 hours", "did i get any emails today",
    ],
    "direct_match": ["important emails", "check my email", "recent emails"],
}
