"""
JARVIS Skill — RuuviTag environmental sensors.

Reads what the Windows-side BLE listener (scripts/ruuvi_ingest_windows.py)
publishes to Redis. Makes "how's the seabuckthorn batch" answerable in chat
with real temperature data.
"""

import json
import os
from typing import Optional

SKILL_NAME = "sensors"
SKILL_DESCRIPTION = "RuuviTag sensor readings — batch temperatures, humidity, trends"
SKILL_VERSION = "1.0.0"
SKILL_AUTHOR = "Sami Porokka"
SKILL_CATEGORY = "home"
SKILL_TAGS = ["sensors", "ruuvitag", "temperature", "fermentation", "kombucha", "batch"]
SKILL_REQUIREMENTS = ["redis"]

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
    "network_access": False,
    "entrypoint": "exec_sensor_status",
    "route": "tools",
}


def _redis():
    import redis
    return redis.Redis(host=os.getenv("JARVIS_REDIS_HOST", "localhost"),
                       port=6379, decode_responses=True)


def _fmt_reading(data: dict) -> str:
    label = data.get("name") or data.get("mac", "?")
    batch = f" [{data['batch']}]" if data.get("batch") else ""
    parts = [f"{label}{batch}:"]
    if data.get("temperature"):
        parts.append(f"{data['temperature']}°C")
    if data.get("humidity"):
        parts.append(f"{data['humidity']}% RH")
    if data.get("pressure"):
        parts.append(f"{data['pressure']} hPa")
    if data.get("battery_mv"):
        try:
            mv = int(data["battery_mv"])
            if mv < 2200:
                parts.append(f"⚠️ battery low ({mv} mV)")
        except ValueError:
            pass
    ts = data.get("ts", "")
    return " ".join(parts) + (f"  (at {ts})" if ts else "")


def exec_sensor_status(query: str = "") -> str:
    """Latest reading from all tags, or tags matching a name/batch query."""
    try:
        r = _redis()
        macs = sorted(r.smembers("jarvis:sensors:index"))
        if not macs:
            return ("No sensor data. Is the RuuviTag listener running on Windows? "
                    "(scripts/ruuvi_ingest_windows.py)")
        q = (query or "").lower().strip()
        lines = []
        stale = []
        for mac in macs:
            data = r.hgetall(f"jarvis:sensors:{mac}")
            if not data:
                stale.append(mac)      # index entry but reading expired (>1h)
                continue
            if q and q not in (data.get("name", "") + data.get("batch", "") + mac).lower():
                continue
            lines.append(_fmt_reading(data))
        if not lines and q:
            return f"No sensor matching '{query}'."
        if stale:
            lines.append(f"⚠️ {len(stale)} tag(s) silent for over an hour: {', '.join(stale)}")
        return "\n".join(lines) if lines else "No live sensor readings."
    except Exception as e:
        return f"Sensor read error: {e}"


def exec_sensor_history(query: str, hours: int = 24) -> str:
    """Hourly temperature trend for a tag (by name, batch, or MAC)."""
    try:
        r = _redis()
        q = (query or "").lower().strip()
        target = None
        for mac in r.smembers("jarvis:sensors:index"):
            data = r.hgetall(f"jarvis:sensors:{mac}")
            hay = (data.get("name", "") + data.get("batch", "") + mac).lower()
            if q in hay:
                target = (mac, data)
                break
        if not target:
            return f"No sensor matching '{query}'."
        mac, data = target
        entries = r.lrange(f"jarvis:sensors:{mac}:hourly", -min(int(hours), 168), -1)
        if not entries:
            return f"{data.get('name', mac)}: no hourly history yet (rollups start after the first hour)."
        lines = [f"{data.get('name', mac)} — last {len(entries)}h:"]
        for raw in entries[-24:]:
            e = json.loads(raw)
            lines.append(f"- {e['ts'][11:16]}  avg {e['avg']}°C  ({e['min']}–{e['max']})")
        return "\n".join(lines)
    except Exception as e:
        return f"Sensor history error: {e}"


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "sensor_status",
            "description": (
                "Live RuuviTag sensor readings — temperatures/humidity of kombucha batches "
                "and rooms. Use for 'how's the batch', 'what temperature is X', 'sensor status'."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Optional filter by tag name, batch name, or MAC.",
                    },
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "sensor_history",
            "description": "Hourly temperature trend for a sensor/batch over the last N hours.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Tag name, batch, or MAC."},
                    "hours": {"type": "integer", "description": "Hours back (default 24, max 168)."},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
]

TOOL_MAP = {
    "sensor_status": exec_sensor_status,
    "sensor_history": exec_sensor_history,
}

KEYWORDS = {
    "sensor_status": [
        "batch temperature", "how's the batch", "hows the batch", "sensor",
        "ruuvi", "fermentation temperature", "temperature of", "how warm",
    ],
    "sensor_history": [
        "temperature history", "temperature trend", "batch history",
        "overnight temperature",
    ],
}

SKILL_EXAMPLES = [
    {"command": "how's the seabuckthorn batch", "tool": "sensor_status", "args": {"query": "seabuckthorn"}},
    {"command": "sensor status", "tool": "sensor_status", "args": {}},
    {"command": "seabuckthorn temperature overnight", "tool": "sensor_history", "args": {"query": "seabuckthorn", "hours": 12}},
]
