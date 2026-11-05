# skills/plan_status.py
"""Live runtime status of a Jarvis plan.

Queries the plan-runner HTTP API (:8766, Redis-backed) so it reflects the
*actual* per-task execution state — done / failed / running — with the tool
used, the result string, and the failure reason for any broken task. This is
different from skills/plan.py, which reads the static vault plan JSON.

Follows the runtime loader contract (SKILL_NAME / SKILL_DESCRIPTION / TOOLS /
TOOL_MAP / KEYWORDS) used by scripts/plan_runner.py and the ReAct server.
"""
from __future__ import annotations

import json
import os
import urllib.request
from typing import Any, Dict, List, Optional

SKILL_NAME = "plan_status"
SKILL_DESCRIPTION = (
    "Check the live status of a Jarvis plan: per-task done/failed/running, the "
    "tool used, result, and failure reasons. Defaults to the active plan."
)

PLAN_API = os.getenv("JARVIS_PLAN_API", "http://127.0.0.1:8766")
_MARK = {"done": "x", "failed": "!", "running": "~", "waiting": ".", "queued": "."}


# ── API helpers ─────────────────────────────────────────────────────────────────
def _get(path: str) -> Any:
    with urllib.request.urlopen(f"{PLAN_API}{path}", timeout=6) as r:  # noqa: S310 (localhost)
        return json.loads(r.read().decode("utf-8"))


def _post(path: str) -> Any:
    req = urllib.request.Request(f"{PLAN_API}{path}", method="POST")
    with urllib.request.urlopen(req, timeout=10) as r:  # noqa: S310
        return json.loads(r.read().decode("utf-8"))


def _active_plan_id() -> Optional[str]:
    """Best-effort: read the currently active plan id straight from Redis."""
    try:
        import sys as _sys
        from pathlib import Path
        _sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
        from plan_runner import _redis  # type: ignore
        return _redis().get("jarvis:active_plan_id") or None
    except Exception:
        return None


def _render(st: Dict[str, Any], tk: Dict[str, Any]) -> str:
    pid = st.get("plan_id", "?")
    done, total = st.get("done", 0), st.get("total", 0)
    state = "complete" if st.get("complete") else "running"
    lines = [f"{pid}  —  {done}/{total} done  ({state})"]
    if tk.get("goal"):
        lines.append(f"Goal: {tk['goal']}")
    for t in tk.get("tasks", []):
        mark = _MARK.get(t.get("status", ""), "?")
        tid = t.get("task_id", "?")
        desc = (t.get("task") or "")[:52]
        tool = t.get("tool") or t.get("skill") or ""
        res = (t.get("result") or "").replace("\n", " ")[:60]
        lines.append(f"  [{mark}] {str(tid):<2} {desc:<52} ({tool})  {res}")
    fails = [t for t in tk.get("tasks", []) if t.get("status") == "failed"]
    if fails:
        root = next((t for t in fails if "Dependency task" not in (t.get("result") or "")), fails[0])
        lines.append(f"Root failure: task {root.get('task_id')} — "
                     f"{(root.get('result') or '').splitlines()[0][:120]}")
    return "\n".join(lines)


# ── Executor ────────────────────────────────────────────────────────────────────
def exec_plan_status(action: str = "status", plan_id: Optional[str] = None,
                     fmt: bool = True, **_ignored) -> str:
    action = (action or "status").lower().strip()

    if not plan_id:
        plan_id = _active_plan_id()
        if not plan_id:
            return "No plan_id given and no active plan found."

    try:
        if action == "rerun":
            r = _post(f"/rerun/{plan_id}")
            return json.dumps(r) if not r.get("ok") else (
                f"Re-queued {plan_id} as {r.get('new_plan_id')} "
                f"({r.get('tasks_queued')} tasks)."
            )

        st = _get(f"/plan/{plan_id}")
        tk = _get(f"/plan/{plan_id}/tasks")
    except Exception as e:
        return f"Plan API unreachable ({PLAN_API}): {e}"

    if tk.get("error"):
        return f"Plan {plan_id}: {tk['error']}"
    return _render(st, tk) if fmt else json.dumps({"status": st, "tasks": tk})


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "plan_status",
            "description": (
                "Report the live status of a Jarvis plan (per-task done/failed/"
                "running, tool used, result, failure reason). Use when asked how a "
                "plan is going, whether it finished, or why it failed. Omit plan_id "
                "to use the active plan."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["status", "rerun"],
                        "description": "status = report progress; rerun = re-queue the plan.",
                    },
                    "plan_id": {
                        "type": "string",
                        "description": "Plan id e.g. PLAN-20260709-002. Optional; defaults to active plan.",
                    },
                },
                "required": [],
                "additionalProperties": False,
            },
        },
    },
]

TOOL_MAP = {
    "plan_status": exec_plan_status,
}

KEYWORDS = {
    "plan_status": [
        "plan status",
        "plan progress",
        "how is the plan",
        "is the plan done",
        "why did the plan fail",
        "plan tasks",
        "task status",
        "check plan",
        "last plan status",
    ],
}

SKILL_META = {
    "name": SKILL_NAME,
    "description": SKILL_DESCRIPTION,
    "category": "productivity",
    "tags": ["plan", "planner", "status", "tasks"],
    "route": "reason",
    "entrypoint": "exec_plan_status",
}
