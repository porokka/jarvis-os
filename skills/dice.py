# skills/dice.py
"""Dice roller — 1-3 dice, d6 with real Telegram throw animation, RPG dice as text.

d6 rolls use Telegram's native sendDice API: an animated 3D dice lands on the
rolled value in the chat (the value comes from Telegram's own RNG, read from the
API response). Other dice (d4/d8/d10/d12/d20/d100) have no Telegram animation,
so they roll locally and return text. Result text format: "4-5-6 (total 15)".
"""
from __future__ import annotations

import json
import os
import random
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path

SKILL_NAME = "dice"
SKILL_DESCRIPTION = "Roll 1-3 dice (d6 with Telegram throw animation; d4/d8/d10/d12/d20/d100 as text)."

VALID_SIDES = (2, 4, 6, 8, 10, 12, 20, 100)
MAX_DICE = 3


# ── .env self-load (telegram creds when launched outside jarvis.sh) ─────────────
def _load_dotenv(path: Path) -> None:
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                if k.strip() and k.strip() not in os.environ:
                    os.environ[k.strip()] = v.strip().strip('"').strip("'")
    except Exception:
        pass


_load_dotenv(Path(__file__).resolve().parent.parent / ".env")


def _tg() -> tuple[str, str]:
    token = (os.environ.get("JARVIS_TELEGRAM_BOT_TOKEN")
             or os.environ.get("TELEGRAM_BOT_TOKEN", "")).strip()
    chat = os.environ.get("JARVIS_TELEGRAM_NOTIFY_CHAT_ID", "").strip()
    if not chat:
        ids = [c.strip() for c in os.environ.get("JARVIS_TELEGRAM_ALLOWED_CHAT_IDS", "").split(",")
               if c.strip()]
        chat = ids[0] if ids else ""
    return token, chat


def _tg_post(token: str, method: str, params: dict) -> dict:
    data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", data=data,
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())


def _animated_d6(count: int) -> list[int] | None:
    """Throw `count` animated dice in Telegram; return the landed values."""
    token, chat = _tg()
    if not token or not chat:
        return None
    values = []
    try:
        for i in range(count):
            resp = _tg_post(token, "sendDice", {"chat_id": chat, "emoji": "🎲"})
            if not resp.get("ok"):
                return None
            values.append(resp["result"]["dice"]["value"])
            if i < count - 1:
                time.sleep(0.4)   # let the animations start staggered, not stacked
        return values
    except Exception:
        return None


def exec_roll(count: int = 1, sides: int = 6, notation: str = "",
              animate: bool = True, **_ignored) -> str:
    """Roll dice. notation like '3d6' / 'd20' overrides count/sides."""
    m = re.fullmatch(r"\s*(\d*)\s*[dD]\s*(\d+)\s*", notation or "")
    if m:
        count = int(m.group(1) or 1)
        sides = int(m.group(2))

    try:
        count = max(1, min(MAX_DICE, int(count)))
        sides = int(sides)
    except (TypeError, ValueError):
        return "Give me dice like: 3 dice, or notation '2d20'."
    if sides not in VALID_SIDES:
        return f"Unsupported die d{sides}. I have: " + ", ".join(f"d{s}" for s in VALID_SIDES)

    # d6 → real animated throw in Telegram (values from Telegram's own RNG)
    if sides == 6 and animate:
        values = _animated_d6(count)
        if values:
            text = "-".join(str(v) for v in values)
            total = f" (total {sum(values)})" if count > 1 else ""
            # summary under the animations, after they settle (~4 s)
            token, chat = _tg()
            try:
                time.sleep(4)
                _tg_post(token, "sendMessage", {"chat_id": chat, "text": f"🎲 {text}{total}"})
            except Exception:
                pass
            return f"Rolled {count}d6 (animated in Telegram): {text}{total}"

    # RPG dice / no telegram → local roll, text result
    rolls = [random.randint(1, sides) for _ in range(count)]
    text = "-".join(str(v) for v in rolls)
    total = f" (total {sum(rolls)})" if count > 1 else ""
    return f"🎲 {count}d{sides}: {text}{total}"


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "roll_dice",
            "description": (
                "Roll 1-3 dice. Regular d6 rolls are thrown as real animated dice in the "
                "user's Telegram chat. RPG dice (d4, d8, d10, d12, d20, d100) return text like "
                "'4-5-6 (total 15)'. Use when the user asks to roll/throw dice or any dN."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "count": {"type": "integer", "description": "How many dice, 1-3. Default 1."},
                    "sides": {"type": "integer", "enum": list(VALID_SIDES),
                              "description": "Die type: 6 (default), or 2/4/8/10/12/20/100."},
                    "notation": {"type": "string",
                                 "description": "Optional dice notation like '3d6' or 'd20' (overrides count/sides)."},
                    "animate": {"type": "boolean",
                                "description": "Throw animated dice in Telegram for d6 (default true)."},
                },
                "required": [],
                "additionalProperties": False,
            },
        },
    },
]

TOOL_MAP = {"roll_dice": exec_roll}

KEYWORDS = {
    "roll_dice": [
        "roll dice", "throw dice", "roll a die", "roll the dice", "dice",
        "roll d20", "roll d6", "d20", "2d6", "3d6", "heitä noppaa", "noppa",
    ],
}

SKILL_META = {
    "name": SKILL_NAME,
    "description": SKILL_DESCRIPTION,
    "category": "fun",
    "tags": ["dice", "random", "games", "telegram"],
    "route": "tools",
    "entrypoint": "exec_roll",
    "direct_match": ["roll dice", "throw dice", "heitä noppaa"],
}
