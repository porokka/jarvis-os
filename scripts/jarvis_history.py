from __future__ import annotations

import json
from pathlib import Path
from datetime import datetime
from typing import Any, Dict, Optional

VAULT = Path("/mnt/d/Jarvis_vault")
HISTORY_DIR = VAULT / ".jarvis" / "history" / "plans"


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def make_plan_id() -> str:
    date = datetime.now().strftime("%Y%m%d")
    day_dir = HISTORY_DIR
    day_dir.mkdir(parents=True, exist_ok=True)

    existing = list(day_dir.glob(f"PLAN-{date}-*"))
    number = len(existing) + 1
    return f"PLAN-{date}-{number:03d}"


def plan_dir(plan_id: str) -> Path:
    d = HISTORY_DIR / plan_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "patches").mkdir(exist_ok=True)
    (d / "reviews").mkdir(exist_ok=True)
    return d


def save_json(plan_id: str, filename: str, data: Dict[str, Any]) -> None:
    path = plan_dir(plan_id) / filename
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def append_event(
    event_type: str,
    message: str,
    *,
    plan_id: Optional[str] = None,
    task_id: Optional[str] = None,
    route: Optional[str] = None,
    model: Optional[str] = None,
    payload: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    event = {
        "ts": now_iso(),
        "event_type": event_type,
        "message": message,
        "plan_id": plan_id,
        "task_id": task_id,
        "route": route,
        "model": model,
        "payload": payload or {},
    }

    if plan_id:
        path = plan_dir(plan_id) / "events.jsonl"
    else:
        path = VAULT / ".jarvis" / "history" / "events.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)

    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\n")

    # Also mirror latest live events for HUD
    live_path = Path("/tmp/jarvis/react_events.jsonl")
    live_path.parent.mkdir(parents=True, exist_ok=True)
    with live_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\n")

    return event


def mark_plan_status(
    plan_id: str,
    status: str,
    *,
    message: Optional[str] = None,
    payload: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Update plan.json's status field on disk and log the transition.

    plan.json is written ONCE at creation (status="waiting_for_approval") by
    react_server.py's create_coding_plan, then never touched again by whatever
    actually executes the plan — the chat-driven step loop calls save_active_plan
    + save_json(status.json) but not this, and the Redis plan_runner path never
    calls into jarvis_history at all. Both leave plan.json permanently stale, so
    a plan that finished two days ago still reads "waiting_for_approval" and is
    invisible to anything that trusts that field (the daily briefing included).

    Call this from wherever a plan actually reaches a terminal state:
    plan_runner.py's `if all_done:` block, and (if the inline chat-step path
    ever needs it) the current_step >= len(steps) branch in react_server.py.
    """
    path = plan_dir(plan_id) / "plan.json"
    if not path.exists():
        return None
    try:
        plan = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    prev_status = plan.get("status")
    plan["status"] = status
    plan["status_updated_at"] = now_iso()
    path.write_text(json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8")

    # If this plan is still sitting in the planner's "active" slot, that file
    # is what a fresh session reads first — update it too, or it keeps
    # claiming the plan is waiting_for_approval after it has actually finished.
    active_path = VAULT / ".jarvis" / "planner" / "active_plan.json"
    try:
        if active_path.exists():
            active = json.loads(active_path.read_text(encoding="utf-8"))
            if active.get("plan_id") == plan_id:
                active["status"] = status
                active["status_updated_at"] = now_iso()
                active_path.write_text(json.dumps(active, indent=2, ensure_ascii=False),
                                       encoding="utf-8")
    except Exception:
        pass

    return append_event(
        f"plan.{status}",
        message or f"Plan {plan_id}: {prev_status} -> {status}",
        plan_id=plan_id,
        payload=payload or {},
    )