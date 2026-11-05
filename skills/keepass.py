"""
JARVIS Skill — KeePass password vault access.

Wraps scripts/keepass_secrets.py (env-driven: KEEPASS_DB + KEEPASS_MASTER_PASSWORD
from .env, with keyring / secret.json fallbacks).

Security policy:
- keepass_list returns entry titles only.
- keepass_get returns username/url/notes by default.
- The password field is ONLY returned when include_password=true is explicitly
  set — everything a tool returns enters model context and chat logs
  (including Telegram), so passwords stay out unless deliberately requested.
- Every access is written to the vault security log by keepass_secrets.
"""

import sys
from pathlib import Path
from typing import Any, Dict

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

SKILL_NAME = "keepass"
SKILL_DESCRIPTION = "KeePass password vault — list entries, fetch usernames/urls (passwords only on explicit request)"
SKILL_VERSION = "1.0.0"
SKILL_AUTHOR = "Sami Porokka"
SKILL_CATEGORY = "security"
SKILL_TAGS = ["keepass", "passwords", "secrets", "vault", "credentials"]
SKILL_REQUIREMENTS = ["pykeepass", "keyring"]

SKILL_META = {
    "name": SKILL_NAME,
    "description": SKILL_DESCRIPTION,
    "version": SKILL_VERSION,
    "author": SKILL_AUTHOR,
    "category": SKILL_CATEGORY,
    "tags": SKILL_TAGS,
    "requirements": SKILL_REQUIREMENTS,
    "writes_files": False,
    "reads_files": True,
    "network_access": False,
    "entrypoint": "exec_keepass_get",
    "route": "tools",
}


def _kp():
    import keepass_secrets
    return keepass_secrets


def exec_keepass_list(query: str = "") -> str:
    """List entry titles, optionally filtered by a substring."""
    try:
        ks = _kp()
        kp = ks.get_keepass()
        titles = sorted({e.title for e in kp.entries if e.title})
        if query:
            q = query.lower()
            titles = [t for t in titles if q in t.lower()]
        if not titles:
            return f"No KeePass entries found{' matching ' + repr(query) if query else ''}."
        ks.log_event("secret_access", f"caller=jarvis-skill action=list query={query!r} results={len(titles)}")
        return f"{len(titles)} entries:\n" + "\n".join(f"- {t}" for t in titles[:50]) + (
            "\n… (truncated)" if len(titles) > 50 else ""
        )
    except Exception as e:
        return f"KeePass error: {e}"


def exec_keepass_get(title: str, include_password: bool = False) -> str:
    """Fetch an entry. Password only when include_password is explicitly true."""
    if not title or not title.strip():
        return "Error: title is required."
    try:
        ks = _kp()
        fields = ["username", "url", "notes"]
        if include_password:
            fields.append("password")
        result: Dict[str, Any] = ks.get_secret(title.strip(), caller="jarvis-skill", fields=fields)

        lines = [f"KeePass entry: {title.strip()}"]
        if result.get("username"):
            lines.append(f"- username: {result['username']}")
        if result.get("url"):
            lines.append(f"- url: {result['url']}")
        if result.get("notes"):
            lines.append(f"- notes: {str(result['notes'])[:300]}")
        if include_password:
            lines.append(f"- password: {result.get('password', '')}")
        else:
            lines.append("- password: (hidden — ask with include_password=true to reveal)")
        return "\n".join(lines)
    except Exception as e:
        return f"KeePass error: {e}"


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "keepass_list",
            "description": "List KeePass password vault entry titles, optionally filtered by a search term. Titles only — no secrets.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Optional substring to filter entry titles.",
                    },
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "keepass_get",
            "description": (
                "Fetch a KeePass entry by title — returns username, url, and notes. "
                "The password is only included when include_password=true is explicitly set "
                "(only do this when the user clearly asked for the password itself)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "Exact entry title (use keepass_list to find it).",
                    },
                    "include_password": {
                        "type": "boolean",
                        "description": "Set true ONLY when the user explicitly asked for the password value.",
                    },
                },
                "required": ["title"],
                "additionalProperties": False,
            },
        },
    },
]

TOOL_MAP = {
    "keepass_list": exec_keepass_list,
    "keepass_get": exec_keepass_get,
}

KEYWORDS = {
    "keepass_list": [
        "keepass", "password vault", "list passwords", "password entries",
        "what passwords", "credentials list", "secrets list",
    ],
    "keepass_get": [
        "keepass", "password for", "credentials for", "username for",
        "login for", "get password", "get secret",
    ],
}

SKILL_EXAMPLES = [
    {"command": "list keepass entries", "tool": "keepass_list", "args": {}},
    {"command": "search keepass for github", "tool": "keepass_list", "args": {"query": "github"}},
    {"command": "what is the username for stadium", "tool": "keepass_get", "args": {"title": "stadium"}},
]
