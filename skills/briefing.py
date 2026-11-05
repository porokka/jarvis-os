# skills/briefing.py
"""On-demand daily briefing — lets the user ask Jarvis "give me my briefing".

Wraps scripts/briefing_agent.gather_briefing() so the same sections used by the
scheduled morning briefing (calendar, caskra orders/pickups, plans, BullishBeat,
fermentation, lessons) can be produced on request and returned as text.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

SKILL_NAME = "briefing"
SKILL_DESCRIPTION = "Generate the daily briefing on demand (schedule, orders, plans, portfolio, brewing)."

_VALID = {"calendar", "caskra", "travelbook", "plans", "bullishbeat", "fermentation", "lessons"}


def exec_briefing(sections: str = "", headline: bool = True, date: str = "", **_ignored) -> str:
    import briefing_agent as b
    # Retrieve a previously saved briefing by date (today/yesterday/YYYY-MM-DD).
    if date.strip():
        saved = b.load_saved_briefing(date)
        return saved or f"No saved briefing found for '{date}'."
    names = [s.strip().lower() for s in sections.split(",") if s.strip() and s.strip().lower() in _VALID] or None
    try:
        return b.gather_briefing(sections=names, with_headline=bool(headline))
    except Exception as e:
        return f"Briefing failed: {e}"


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "daily_briefing",
            "description": (
                "Produce Sami's daily briefing now: today's calendar schedule, new Caskra/Alchemians "
                "orders and pickups, plan-runner outcomes, BullishBeat portfolio, fermentation batches, "
                "and recent lessons. Use when the user asks for their briefing, daily summary, "
                "'what's on today', schedule + orders, or morning update."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "sections": {
                        "type": "string",
                        "description": ("Optional comma list to limit sections: calendar, caskra, plans, "
                                        "bullishbeat, fermentation, lessons. Empty = all."),
                    },
                    "headline": {
                        "type": "boolean",
                        "description": "Include the AI-written 2-3 sentence headline summary. Default true.",
                    },
                    "date": {
                        "type": "string",
                        "description": ("Retrieve a previously saved briefing instead of generating a new "
                                        "one: 'today', 'yesterday', or YYYY-MM-DD. Empty = generate now."),
                    },
                },
                "required": [],
                "additionalProperties": False,
            },
        },
    },
]

TOOL_MAP = {"daily_briefing": exec_briefing}

KEYWORDS = {
    "daily_briefing": [
        "briefing", "daily briefing", "morning briefing", "my briefing",
        "daily summary", "what's on today", "whats on today", "schedule and orders",
        "morning update", "give me my briefing", "today's summary", "brief me",
    ],
}

SKILL_META = {
    "name": SKILL_NAME,
    "description": SKILL_DESCRIPTION,
    "category": "productivity",
    "tags": ["briefing", "schedule", "orders", "summary"],
    "route": "reason",
    "entrypoint": "exec_briefing",
}
