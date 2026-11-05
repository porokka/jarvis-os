"""
JARVIS Skill — propose-and-approve action queue.

Lets the model QUEUE a consequential action for Sami's approval instead of
executing it directly. Proposals appear in Telegram with Approve/Deny
buttons (critical actions get a second Confirm step); approved actions run
through plan_runner with its retry/diagnosis machinery.

Use propose_action whenever an action is consequential (sends something,
modifies systems, spends money) and the user has not JUST explicitly asked
for that exact action in this exchange.
"""

import sys
from pathlib import Path
from typing import Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

SKILL_NAME = "proposals"
SKILL_DESCRIPTION = "Queue consequential actions for user approval (Telegram Approve/Deny buttons)"
SKILL_VERSION = "1.0.0"
SKILL_AUTHOR = "Sami Porokka"
SKILL_CATEGORY = "core"
SKILL_TAGS = ["proposal", "approval", "autonomy", "safety", "queue"]
SKILL_REQUIREMENTS = []

SKILL_META = {
    "name": SKILL_NAME,
    "description": SKILL_DESCRIPTION,
    "version": SKILL_VERSION,
    "author": SKILL_AUTHOR,
    "category": SKILL_CATEGORY,
    "tags": SKILL_TAGS,
    "requirements": SKILL_REQUIREMENTS,
    "writes_files": False,
    "reads_files": False,
    "network_access": True,
    "entrypoint": "exec_propose_action",
    "route": "tools",
}


def exec_propose_action(
    description: str,
    skill: str,
    tool: str,
    args: Optional[dict] = None,
    danger_class: str = "",
) -> str:
    """Queue an action proposal for approval."""
    try:
        from action_queue import propose
        result = propose(description, skill, tool, args or {}, cls=danger_class or None)
    except Exception as e:
        return f"Proposal failed: {e}"

    status = result.get("status")
    pid = result.get("proposal_id")
    if status == "auto_executed":
        return f"Action classified safe — executed immediately ({pid})."
    if status == "already_pending":
        return f"An identical proposal is already awaiting approval ({pid})."
    return (
        f"Proposal {pid} sent to Telegram for approval "
        f"[class: {result.get('cls')}]. It executes only if approved."
    )


def exec_list_proposals() -> str:
    """List proposals awaiting a decision."""
    try:
        from action_queue import list_pending
        pending = list_pending()
    except Exception as e:
        return f"Listing failed: {e}"
    if not pending:
        return "No proposals pending."
    lines = ["Pending proposals:"]
    for p in pending:
        lines.append(f"- {p['id']} [{p['cls']}] {p['status']}: {p['description'][:80]}")
    return "\n".join(lines)


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "propose_action",
            "description": (
                "Queue a consequential action for the user's approval instead of executing it. "
                "The user gets Telegram Approve/Deny buttons; on approve the action runs via the "
                "plan runner. Use for actions that send/modify/spend when the user hasn't just "
                "explicitly commanded that exact action."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "description": {
                        "type": "string",
                        "description": "Human-readable summary of what will happen if approved.",
                    },
                    "skill": {
                        "type": "string",
                        "description": "Skill name that owns the tool (e.g. 'shell', 'email').",
                    },
                    "tool": {
                        "type": "string",
                        "description": "Tool to execute on approval (e.g. 'shell', 'email').",
                    },
                    "args": {
                        "type": "object",
                        "description": "Arguments for the tool.",
                    },
                    "danger_class": {
                        "type": "string",
                        "enum": ["safe", "notify", "critical"],
                        "description": "Override the configured class. Omit to use config/action_classes.json.",
                    },
                },
                "required": ["description", "skill", "tool"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_proposals",
            "description": "List action proposals currently awaiting the user's approval.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
]

TOOL_MAP = {
    "propose_action": exec_propose_action,
    "list_proposals": exec_list_proposals,
}

KEYWORDS = {
    "propose_action": [
        "propose", "queue action", "ask approval", "needs approval",
        "with my approval", "suggest action",
    ],
    "list_proposals": [
        "pending proposals", "list proposals", "waiting approval",
        "what needs approval",
    ],
}

SKILL_EXAMPLES = [
    {
        "command": "propose restarting the react server",
        "tool": "propose_action",
        "args": {"description": "Restart jarvis-react service", "skill": "shell", "tool": "shell",
                 "args": {"cmd": "systemctl --user restart jarvis-react"}},
    },
    {"command": "anything waiting for my approval?", "tool": "list_proposals", "args": {}},
]
