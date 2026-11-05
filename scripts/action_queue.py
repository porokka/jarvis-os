#!/usr/bin/env python3
"""
action_queue.py — JARVIS propose-and-approve action queue.

Safe path to autonomy: instead of executing consequential actions directly,
JARVIS queues a proposal; Sami approves or denies from Telegram inline
buttons. Approved actions execute through the plan_runner task queue, which
brings retries, diagnosis and crash recovery for free.

Action classes (config/action_classes.json):
  safe      auto-execute, notify only
  notify    Approve / Deny buttons             (default)
  critical  Approve → second Confirm step → execute

Flow:
  propose() → jarvis:proposal:<id> (TTL) → Telegram buttons
  callback "apq:approve <id>" / "apq:confirm <id>" / "apq:deny <id>"
  → resolve() → rpush to jarvis:tasks as plan ADHOC-<date>-<id>
  → decision logged to jarvis:log:<date> for the reflection daemon
    (approval history is the training signal for future auto-promotion —
     but promotion to `safe` is NEVER automatic, only ever suggested)

Idempotency: proposals are keyed by a hash of (skill, tool, args); an
identical pending proposal is returned instead of duplicated, and resolve()
is a no-op on anything already decided (double-taps can't double-execute).
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CLASSES_FILE = PROJECT_ROOT / "config" / "action_classes.json"

REDIS_HOST = os.environ.get("JARVIS_REDIS_HOST", "localhost")
PROPOSAL_KEY_FMT = "jarvis:proposal:{pid}"
IDEM_KEY_FMT = "jarvis:proposal:idem:{key}"
DEFAULT_TTL = int(os.environ.get("JARVIS_PROPOSAL_TTL", "3600"))
TASKS_KEY = "jarvis:tasks"


def _redis():
    import redis
    return redis.Redis(host=REDIS_HOST, port=6379, decode_responses=True)


def _telegram(method: str, **params) -> dict:
    token = os.environ.get("JARVIS_TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        return {}
    payload = urllib.parse.urlencode(params).encode()
    try:
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/{method}", data=payload,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read())
    except Exception as e:
        print(f"[APQ] telegram {method} failed: {e}")
        return {}


def _chat_ids() -> list[str]:
    """Human-notification target: the USER chat only — the first allowed ID
    (or JARVIS_TELEGRAM_NOTIFY_CHAT_ID override). The second allowed ID is
    the internal mobile↔main bridge channel and must not get these."""
    explicit = os.environ.get("JARVIS_TELEGRAM_NOTIFY_CHAT_ID", "").strip()
    if explicit:
        return [explicit]
    allowed = [c.strip() for c in
               os.environ.get("JARVIS_TELEGRAM_ALLOWED_CHAT_IDS", "").split(",") if c.strip()]
    return allowed[:1]


def _log_decision(action: str, proposal: dict, outcome: str, detail: str = "") -> None:
    """Feed the reflection daemon — approval history is training signal."""
    try:
        r = _redis()
        key = f"jarvis:log:{time.strftime('%Y-%m-%d')}"
        r.rpush(key, json.dumps({
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "kind": "proposal",
            "user": proposal.get("description", "")[:200],
            "action": f"{action} {proposal.get('skill')}.{proposal.get('tool')} class={proposal.get('cls')}",
            "outcome": outcome,
            "detail": detail[:200],
        }))
        r.expire(key, 7 * 86400)
    except Exception:
        pass


# ── classification ───────────────────────────────────────────────────────────

def load_classes() -> dict:
    try:
        return json.loads(CLASSES_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"safe": [], "critical": []}


def classify(skill: str, tool: str) -> str:
    """Class for a skill.tool pair: safe | notify | critical."""
    classes = load_classes()
    full = f"{skill}.{tool}"
    for cls in ("critical", "safe"):
        entries = classes.get(cls, [])
        if full in entries or tool in entries or skill in entries:
            return cls
    return "notify"


# ── propose ──────────────────────────────────────────────────────────────────

def propose(
    description: str,
    skill: str,
    tool: str,
    args: Optional[Dict[str, Any]] = None,
    cls: Optional[str] = None,
    ttl: int = DEFAULT_TTL,
) -> dict:
    """Queue an action proposal. Returns proposal info (or the pending
    duplicate when an identical action is already awaiting a decision)."""
    args = args or {}
    cls = (cls or classify(skill, tool)).lower()
    if cls not in ("safe", "notify", "critical"):
        cls = "notify"

    r = _redis()

    idem = hashlib.sha256(
        json.dumps([skill, tool, args], sort_keys=True).encode()
    ).hexdigest()[:16]
    idem_key = IDEM_KEY_FMT.format(key=idem)
    existing_pid = r.get(idem_key)
    if existing_pid and r.exists(PROPOSAL_KEY_FMT.format(pid=existing_pid)):
        return {"ok": True, "proposal_id": existing_pid, "status": "already_pending",
                "cls": cls, "duplicate": True}

    pid = uuid.uuid4().hex[:10]
    proposal = {
        "id": pid,
        "description": description[:300],
        "skill": skill,
        "tool": tool,
        "args": args,
        "cls": cls,
        "status": "pending",
        "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "idem": idem,
    }

    # safe class: execute immediately, notify only
    if cls == "safe":
        _execute(r, proposal)
        _log_decision("auto_executed", proposal, "success")
        for chat_id in _chat_ids():
            _telegram("sendMessage", chat_id=chat_id,
                      text=f"⚙️ Auto-executed (safe): {description[:200]}")
        return {"ok": True, "proposal_id": pid, "status": "auto_executed", "cls": cls}

    r.set(PROPOSAL_KEY_FMT.format(pid=pid), json.dumps(proposal), ex=ttl)
    r.set(idem_key, pid, ex=ttl)

    icon = "🔴" if cls == "critical" else "🟡"
    buttons = json.dumps({"inline_keyboard": [[
        {"text": "✅ Approve", "callback_data": f"apq:approve {pid}"},
        {"text": "❌ Deny", "callback_data": f"apq:deny {pid}"},
    ]]})
    text = (
        f"{icon} Proposal [{cls}] {pid}\n\n{description[:400]}\n\n"
        f"Action: {skill}.{tool}\n"
        f"Args: {json.dumps(args)[:200]}\n"
        f"Expires in {ttl // 60} min."
    )
    for chat_id in _chat_ids():
        _telegram("sendMessage", chat_id=chat_id, text=text, reply_markup=buttons)

    _log_decision("proposed", proposal, "success")
    return {"ok": True, "proposal_id": pid, "status": "pending", "cls": cls}


# ── resolve (called from the Telegram callback path) ─────────────────────────

def resolve(pid: str, verdict: str) -> str:
    """Handle apq:approve / apq:confirm / apq:deny. Returns user-facing text.
    Idempotent: an already-decided or expired proposal is never re-executed."""
    r = _redis()
    key = PROPOSAL_KEY_FMT.format(pid=pid)
    raw = r.get(key)
    if not raw:
        return f"Proposal {pid} expired or already handled."

    proposal = json.loads(raw)
    cls = proposal.get("cls", "notify")

    if verdict == "deny":
        r.delete(key)
        _log_decision("denied", proposal, "corrected")
        return f"❌ Denied: {proposal.get('description', '')[:120]}"

    if verdict == "approve" and cls == "critical":
        # second gate for critical actions
        proposal["status"] = "awaiting_confirmation"
        r.set(key, json.dumps(proposal), keepttl=True)
        buttons = json.dumps({"inline_keyboard": [[
            {"text": "⚠️ CONFIRM execute", "callback_data": f"apq:confirm {pid}"},
            {"text": "❌ Cancel", "callback_data": f"apq:deny {pid}"},
        ]]})
        for chat_id in _chat_ids():
            _telegram("sendMessage", chat_id=chat_id,
                      text=f"🔴 CRITICAL action — confirm to execute:\n{proposal.get('description','')[:200]}",
                      reply_markup=buttons)
        return "Critical action — confirmation requested."

    if verdict == "confirm" and cls == "critical" and proposal.get("status") != "awaiting_confirmation":
        return "Confirm pressed but approval step was skipped — start over."

    # approve (notify) or confirm (critical): execute
    r.delete(key)
    _execute(r, proposal)
    _log_decision("approved", proposal, "success")
    return f"✅ Approved — executing: {proposal.get('description', '')[:120]}"


def _execute(r, proposal: dict) -> None:
    """Push the approved action into the plan_runner queue (ADHOC plan) —
    inherits retries, failure diagnosis, and completion notification."""
    plan_id = f"ADHOC-{time.strftime('%Y%m%d')}-{proposal['id']}"
    task = {
        "plan_id": plan_id,
        "task_id": 1,
        "task": proposal.get("description", ""),
        "skill": proposal.get("skill", ""),
        "tool": proposal.get("tool", ""),
        "args": proposal.get("args", {}),
        "depends_on": [],
    }
    plan = {
        "plan_id": plan_id,
        "goal": f"[approved proposal] {proposal.get('description', '')[:200]}",
        "tasks": [task],
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "source": "action_queue",
    }
    r.hset("jarvis:plans", plan_id, json.dumps(plan))
    r.rpush(TASKS_KEY, json.dumps(task))


def list_pending() -> list[dict]:
    r = _redis()
    out = []
    for key in r.scan_iter("jarvis:proposal:*"):
        if ":idem:" in key:
            continue
        raw = r.get(key)
        if raw:
            try:
                out.append(json.loads(raw))
            except Exception:
                continue
    return sorted(out, key=lambda p: p.get("created", ""))


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true", help="send a test proposal")
    args = ap.parse_args()
    if args.test:
        print(propose(
            "TEST proposal — approve to run 'echo action queue works' via shell",
            "shell", "shell", {"cmd": "echo action queue works"},
        ))
    else:
        for p in list_pending():
            print(f"{p['id']} [{p['cls']}] {p['status']}: {p['description'][:70]}")
