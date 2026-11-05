"""
JARVIS Skill — n8n workflow control.

Allows Jarvis to:
- check n8n health
- list workflows
- get workflow details
- call webhook-based workflows
- list executions
- get execution details
"""

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Optional
from pathlib import Path

SKILL_NAME = "n8n"
SKILL_DESCRIPTION = "Control n8n workflows and trigger automations"
SKILL_VERSION = "1.0.0"
SKILL_AUTHOR = "Sami Porokka"
SKILL_CATEGORY = "automation"
SKILL_TAGS = ["n8n", "workflow", "automation", "webhook", "integration"]
SKILL_REQUIREMENTS = []
SKILL_CAPABILITIES = [
    "health",
    "list_workflows",
    "get_workflow",
    "run_webhook",
    "list_executions",
    "get_execution",
    "add_task",
    "create_task",
    "send_event",
]

SKILL_META = {
    "name": SKILL_NAME,
    "description": SKILL_DESCRIPTION,
    "version": SKILL_VERSION,
    "author": SKILL_AUTHOR,
    "category": SKILL_CATEGORY,
    "tags": SKILL_TAGS,
    "requirements": SKILL_REQUIREMENTS,
    "capabilities": SKILL_CAPABILITIES,
    "writes_files": False,
    "reads_files": False,
    "network_access": True,
    "entrypoint": "exec_n8n",
    "route": "tools",
    "intent_aliases": ["n8n", "workflow", "automation", "run workflow", "add task", "create task", "send task to n8n"],
    "keywords": ["n8n", "workflow", "automation", "webhook", "trigger workflow", "add task", "create task", "n8n task"],
    "direct_match": ["n8n", "run workflow", "trigger workflow", "add task to n8n", "create n8n task"],
    "response_style": {
        "default": "structured_status_ui",
        "avoid_raw_dump": True,
        "followup_hint": True,
    },
}

N8N_BASE_URL = (
    os.environ.get("N8N_EDITOR_URL")
    or os.environ.get("N8N_WEBHOOK_URL")
    or os.environ.get("N8N_BASE_URL")
    or "http://127.0.0.1:5678"
).rstrip("/")

# Jarvis events API — n8n calls this to push tasks/events back into Jarvis
JARVIS_EVENTS_URL = os.environ.get("JARVIS_API_URL", "http://127.0.0.1:7900")

# Default webhook paths for common task flows (override in .env.n8n.local)
N8N_TASK_WEBHOOK   = os.environ.get("N8N_TASK_WEBHOOK",   "/webhook/jarvis-task")
N8N_EVENT_WEBHOOK  = os.environ.get("N8N_EVENT_WEBHOOK",  "/webhook/jarvis-event")

N8N_WEBHOOK_URL = (
    os.environ.get("N8N_WEBHOOK_URL")
    or N8N_BASE_URL
).rstrip("/")

N8N_API_KEY = os.environ.get("N8N_API_KEY", "")
N8N_USER = os.environ.get("N8N_USER", "")
N8N_PASSWORD = os.environ.get("N8N_PASSWORD", "")

# KeePass entry holding the n8n REST API key (group jarvis/n8n, title api_key).
N8N_API_KEY_KP_PATH = ["jarvis", "n8n", "api_key"]


def _load_n8n_api_key() -> str:
    """Return the n8n API key: env first, else from KeePass (cached in env).

    Only touches KeePass when an API-key-requiring action actually runs, so the
    vault isn't unlocked on every skill load.
    """
    key = os.environ.get("N8N_API_KEY", "").strip()
    if key:
        return key
    try:
        import sys as _sys
        _sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
        from keepass_secrets import get_keepass
        entry = get_keepass().find_entries(path=N8N_API_KEY_KP_PATH, first=True)
        if entry and entry.password:
            os.environ["N8N_API_KEY"] = entry.password  # cache for the process
            return entry.password
    except Exception:
        pass
    return ""

from pathlib import Path


def _load_env_file(path: str) -> None:
    env_path = Path(__file__).resolve().parent / path
    if not env_path.exists():
        return

    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")

        if key and key not in os.environ:
            os.environ[key] = value


_load_env_file("../infra/.env.n8n.local")
_load_env_file("../infra/.env.local")

def _headers() -> Dict[str, str]:
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "Jarvis-n8n-skill/1.0",
    }
    key = _load_n8n_api_key()
    if key:
        headers["X-N8N-API-KEY"] = key
    return headers


def _request(
    method: str,
    path: str,
    payload: Optional[Dict[str, Any]] = None,
    params: Optional[Dict[str, Any]] = None,
    timeout: int = 30,
) -> Dict[str, Any]:
    if not path.startswith("/"):
        path = "/" + path

    url = f"{N8N_BASE_URL}{path}"

    if params:
        query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        if query:
            url += "?" + query

    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")

    req = urllib.request.Request(
        url,
        data=data,
        method=method.upper(),
        headers=_headers(),
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                body = json.loads(raw) if raw else {}
            except Exception:
                body = {"text": raw}

            return {
                "ok": True,
                "status": resp.status,
                "url": url,
                "data": body,
            }

    except urllib.error.HTTPError as e:
        err = f"HTTP {e.code}"
        if e.code in (401, 403):
            err = (f"HTTP {e.code} unauthorized — the n8n REST API needs an API key. "
                   f"Create one in n8n Settings → API and set N8N_API_KEY in infra/.env.n8n.local "
                   f"(reads like workflows/executions also work via the n8n CLI without a key).")
        return {"ok": False, "url": url, "error": err, "status": e.code}

    except Exception as e:
        return {
            "ok": False,
            "url": url,
            "error": str(e),
        }


def _n8n_cli(args, timeout: int = 30):
    """Run the n8n CLI inside the container (no API key needed for reads).

    The public REST API (/api/v1/*) requires an X-N8N-API-KEY; the CLI does not,
    so read operations go through `podman exec jarvis-n8n n8n <args>`.
    """
    import subprocess
    container = os.environ.get("N8N_CONTAINER", "jarvis-n8n")
    try:
        p = subprocess.run(
            ["podman", "exec", container, "n8n", *args],
            capture_output=True, text=True, timeout=timeout,
        )
        return p.returncode, ((p.stdout or "") + (p.stderr or "")).strip()
    except Exception as e:
        return 1, str(e)


def _status_result(title: str, message: str, ok: bool, data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return {
        "ok": ok,
        "speech": {
            "text": message,
            "priority": "normal",
        },
        "ui": {
            "placement": "right-side-hud",
            "format": "status",
            "title": title,
            "summary": message,
            "ttl_seconds": 300,
        },
        "data": data or {
            "plain": f"{title}: {message}",
        },
    }


def exec_n8n(
    action: str,
    workflow_id: str = "",
    execution_id: str = "",
    webhook_path: str = "",
    payload: Optional[Dict[str, Any]] = None,
    active: Optional[bool] = None,
    status: str = "",
    limit: int = 20,
) -> Dict[str, Any]:
    action = (action or "").strip().lower()
    payload = payload or {}

    if action == "health":
        result = _request("GET", "/healthz")
        ok = bool(result.get("ok"))
        msg = ("n8n is up and reachable on :5678."
               if ok else f"n8n health check failed: {str(result.get('error',''))[:120]}")
        return _status_result("n8n health", msg, ok, {"plain": msg})

    if action == "list_workflows":
        # Use the CLI (no API key needed). Output is `id|name` per line.
        rc, out = _n8n_cli(["list:workflow"])
        if rc != 0:
            msg = f"Could not list workflows (n8n CLI rc={rc}): {out[:150]}"
            return _status_result("n8n workflows", msg, False, {"plain": msg})
        wfs = []
        for line in out.splitlines():
            if "|" in line:
                wid, _, name = line.partition("|")
                wfs.append({"id": wid.strip(), "name": name.strip()})
        if active is not None:
            # CLI list has no active filter; note it rather than silently ignoring.
            pass
        names = "; ".join(w["name"] for w in wfs) if wfs else "none"
        msg = f"{len(wfs)} n8n workflow(s): {names}" if wfs else "No n8n workflows found."
        return _status_result("n8n workflows", msg, True,
                              {"plain": msg, "count": len(wfs), "workflows": wfs})

    if action == "get_workflow":
        if not workflow_id:
            return _status_result("n8n workflow", "Missing workflow_id.", False)
        # Export via CLI (no API key). Prints the workflow JSON to stdout.
        rc, out = _n8n_cli(["export:workflow", f"--id={workflow_id}", "--pretty"])
        if rc != 0 or not out:
            msg = f"Could not fetch workflow {workflow_id}: {out[:150]}"
            return _status_result("n8n workflow", msg, False, {"plain": msg})
        name = workflow_id
        nodes = 0
        try:
            wf = json.loads(out)
            wf = wf[0] if isinstance(wf, list) and wf else wf
            name = wf.get("name", workflow_id)
            nodes = len(wf.get("nodes", []))
        except Exception:
            pass
        msg = f"Workflow '{name}' ({workflow_id}) — {nodes} node(s)."
        return _status_result("n8n workflow", msg, True,
                              {"plain": msg, "workflow_id": workflow_id, "name": name, "nodes": nodes})

    if action == "run_webhook":
        if not webhook_path:
            return _status_result("n8n webhook", "Missing webhook_path.", False)

        result = _request("POST", webhook_path, payload=payload)
        return _status_result(
            "n8n webhook",
            "n8n webhook triggered." if result.get("ok") else "n8n webhook trigger failed.",
            bool(result.get("ok")),
            result,
        )

    if action == "list_executions":
        result = _request(
            "GET",
            "/api/v1/executions",
            params={
                "workflowId": workflow_id or None,
                "status": status or None,
                "limit": int(limit or 20),
            },
        )
        return _status_result(
            "n8n executions",
            "Executions fetched." if result.get("ok") else "Could not fetch executions.",
            bool(result.get("ok")),
            result,
        )

    if action == "get_execution":
        if not execution_id:
            return _status_result("n8n execution", "Missing execution_id.", False)
        result = _request("GET", f"/api/v1/executions/{execution_id}")
        return _status_result(
            "n8n execution",
            "Execution fetched." if result.get("ok") else "Could not fetch execution.",
            bool(result.get("ok")),
            result,
        )

    # ── Add task: trigger n8n task workflow, then n8n calls back Jarvis ──────
    if action in ("add_task", "create_task"):
        task_text = (payload or {}).get("task") or (payload or {}).get("goal") or ""
        if not task_text:
            return _status_result("n8n task", "Missing task/goal in payload.", False)

        wh_path = webhook_path or N8N_TASK_WEBHOOK
        task_payload = {
            "task":        task_text,
            "source":      "jarvis",
            "callback_url": f"{JARVIS_EVENTS_URL}/api/events",
            **(payload or {}),
        }
        result = _request("POST", wh_path, payload=task_payload)
        return _status_result(
            "n8n task",
            f"Task sent to n8n: {task_text[:60]}" if result.get("ok") else f"Failed to send task to n8n: {result.get('error', '')}",
            bool(result.get("ok")),
            result,
        )

    # ── Send event to n8n (notify n8n of Jarvis events) ──────────────────────
    if action == "send_event":
        event_type = (payload or {}).get("type", "jarvis_event")
        wh_path    = webhook_path or N8N_EVENT_WEBHOOK
        result = _request("POST", wh_path, payload={
            "type":    event_type,
            "source":  "jarvis",
            **(payload or {}),
        })
        return _status_result(
            "n8n event",
            "Event sent to n8n." if result.get("ok") else f"Failed: {result.get('error', '')}",
            bool(result.get("ok")),
            result,
        )

    return _status_result(
        "n8n",
        "Unknown action. Use health, list_workflows, get_workflow, run_webhook, list_executions, or get_execution.",
        False,
    )


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "n8n",
            "description": "Control n8n workflows. Use webhooks to trigger workflows.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "health",
                            "list_workflows",
                            "get_workflow",
                            "run_webhook",
                            "list_executions",
                            "get_execution",
                            "add_task",
                            "create_task",
                            "send_event",
                        ],
                        "description": "add_task/create_task: send a task to n8n task workflow (n8n calls back /api/events when done). send_event: push a Jarvis event to n8n.",
                    },
                    "workflow_id": {"type": "string"},
                    "execution_id": {"type": "string"},
                    "webhook_path": {
                        "type": "string",
                        "description": "Webhook path, e.g. /webhook/invoice-processing",
                    },
                    "payload": {
                        "type": "object",
                        "description": "JSON payload sent to the n8n webhook",
                    },
                    "active": {"type": "boolean"},
                    "status": {"type": "string"},
                    "limit": {"type": "integer"},
                },
                "required": ["action"],
                "additionalProperties": False,
            },
        },
    },
]

TOOL_MAP = {
    "n8n": exec_n8n,
}

KEYWORDS = {
    "n8n": [
        "n8n",
        "workflow",
        "run workflow",
        "trigger workflow",
        "automation",
        "webhook",
    ],
}

SKILL_EXAMPLES = [
    {
        "command": "check n8n health",
        "tool": "n8n",
        "args": {"action": "health"},
    },
    {
        "command": "list n8n workflows",
        "tool": "n8n",
        "args": {"action": "list_workflows"},
    },
    {
        "command": "run invoice processing workflow",
        "tool": "n8n",
        "args": {
            "action": "run_webhook",
            "webhook_path": "/webhook/invoice-processing",
            "payload": {"company": "Poro-IT OÜ"},
        },
    },
]