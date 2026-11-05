"""
JARVIS Skill — find skills and capabilities by keyword.

Answers "do you have a X skill?" properly: searches loaded skill names,
descriptions, keywords, AND the source code of skills/, scripts/, and
services/ — so a query like "keepass" reports both dedicated skills and
modules that merely use the capability internally (e.g. email.py).
"""

from pathlib import Path
from typing import List

SKILL_NAME = "skill_search"
SKILL_DESCRIPTION = "Find Jarvis skills and capabilities by keyword — includes partial matches inside skill source code"
SKILL_VERSION = "1.0.0"
SKILL_AUTHOR = "Sami Porokka"
SKILL_CATEGORY = "core"
SKILL_TAGS = ["skills", "capabilities", "discovery", "search"]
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
    "reads_files": True,
    "network_access": False,
    "entrypoint": "exec_find_skill",
    "route": "tools",
}

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SEARCH_DIRS = ["skills", "scripts", "services"]


def _loaded_skill_matches(q: str) -> List[str]:
    """Match against the live registry (names, descriptions, tool names)."""
    out: List[str] = []
    try:
        from skills.loader import get_loaded_skills
        for s in get_loaded_skills():
            hay = " ".join([s.get("name", ""), s.get("description", ""),
                            " ".join(s.get("tools", []))]).lower()
            if q in hay:
                tools = ", ".join(s.get("tools", []))
                out.append(f"[SKILL] {s['name']} — {s.get('description','')[:80]} (tools: {tools})")
    except Exception:
        pass
    return out


def _source_matches(q: str) -> List[str]:
    """Grep skill/script sources for the keyword — catches internal usage."""
    out: List[str] = []
    for d in SEARCH_DIRS:
        root = PROJECT_ROOT / d
        if not root.exists():
            continue
        for f in sorted(root.glob("*.py")):
            if f.stem.startswith("_") or f.stem == "loader":
                continue
            try:
                text = f.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            low = text.lower()
            if q in f.stem.lower():
                first_line = next((l.strip().strip('"#') for l in text.splitlines() if l.strip()), "")
                out.append(f"[FILE] {d}/{f.name} — filename match ({first_line[:70]})")
            elif q in low:
                count = low.count(q)
                # find one representative line
                snippet = next(
                    (l.strip()[:90] for l in text.splitlines() if q in l.lower()), ""
                )
                out.append(f"[USES] {d}/{f.name} — mentions '{q}' {count}x (e.g. `{snippet}`)")
    return out


def exec_find_skill(query: str) -> str:
    """Search skills and their source code for a capability keyword."""
    q = (query or "").strip().lower()
    if not q:
        return "Error: query is required."

    skill_hits = _loaded_skill_matches(q)
    source_hits = _source_matches(q)

    # Drop source hits already represented by a loaded-skill hit
    if not skill_hits and not source_hits:
        return (
            f"No skill or module found for '{query}'. "
            "Nothing in skills/, scripts/, or services/ mentions it."
        )

    lines = [f"Capability search for '{query}':"]
    if skill_hits:
        lines.append("\nRegistered skills:")
        lines += [f"  {h}" for h in skill_hits[:10]]
    if source_hits:
        lines.append("\nSource matches (modules that implement or use it):")
        lines += [f"  {h}" for h in source_hits[:15]]
    if not skill_hits and source_hits:
        lines.append(
            f"\nNote: no dedicated '{query}' skill is registered, but the modules "
            "above use it internally — the capability may be reachable through them."
        )
    return "\n".join(lines)


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "find_skill",
            "description": (
                "Search Jarvis skills and capabilities by keyword. Finds registered skills "
                "AND modules whose source code mentions the term — use whenever the user asks "
                "'do you have a X skill', 'can you do X', or a skill seems missing."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Capability keyword, e.g. 'keepass', 'spotify', 'pdf'.",
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
]

TOOL_MAP = {
    "find_skill": exec_find_skill,
}

KEYWORDS = {
    "find_skill": [
        "do you have a skill", "is there a skill", "can you do",
        "find skill", "search skills", "what skills", "skill for",
        "capability", "do we have",
    ],
}

SKILL_EXAMPLES = [
    {"command": "do you have a keepass skill", "tool": "find_skill", "args": {"query": "keepass"}},
    {"command": "can you control spotify", "tool": "find_skill", "args": {"query": "spotify"}},
]
