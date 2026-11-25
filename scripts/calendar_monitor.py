#!/usr/bin/env python3
"""
JARVIS Calendar Monitor — Bürohub calendar → /api/events
========================================================
Reads Sami's Bürohub calendar through Bürohub's MCP tool `list_meetings`
(own events, invitations and imported Teams/Google events, repeats already
expanded, one entry per occurrence) and:

  * posts new / moved / changed / removed events of the next
    JARVIS_CAL_UPCOMING_DAYS days to the ReAct server's /api/events
    (Telegram alerts go out from there);
  * keeps today's schedule in Redis (jarvis:calendar:today) for the 07:30
    morning briefing.

Titan (the old CalDAV source) is gone since 2026-11. The one-way Google
Calendar mirror that came with it is not carried over: Bürohub already
imports the Google calendar, so mirroring back would loop.

Token: BUROHUB_MCP_TOKEN in .env, else the "burohub" MCP server in Windows
~/.claude.json (the same token n8n and Vault Dweller use). Never copied.

Usage:
  python3 calendar_monitor.py --once     # single poll (testing)
  python3 calendar_monitor.py            # daemon loop (default interval 300s)
  python3 calendar_monitor.py --reset    # clear state (re-baseline)
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Europe/Tallinn")
except Exception:  # pragma: no cover
    TZ = timezone(timedelta(hours=2))

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            k = k.strip()
            if k and k not in os.environ:
                os.environ[k] = v.strip().strip('"').strip("'")
    except Exception:
        pass


_load_dotenv(PROJECT_ROOT / ".env")

MCP_URL = os.getenv("BUROHUB_MCP_URL", "https://burohub.app/api/mcp")
def _claude_json() -> list[Path]:
    """BUROHUB_CLAUDE_JSON, else every Windows user's ~/.claude.json (no user name in the code: public repo)."""
    if os.getenv("BUROHUB_CLAUDE_JSON"):
        return [Path(os.environ["BUROHUB_CLAUDE_JSON"])]
    return sorted(Path("/mnt/c/Users").glob("*/.claude.json"))
JARVIS_EVENTS = os.getenv("JARVIS_API_URL", "http://127.0.0.1:7900").rstrip("/") + "/api/events"
STATE_FILE = Path(os.getenv("JARVIS_CAL_STATE", str(PROJECT_ROOT / "data" / "calendar_monitor_state.json")))
POLL_INTERVAL = int(os.getenv("JARVIS_CAL_INTERVAL", "300"))
UPCOMING_DAYS = int(os.getenv("JARVIS_CAL_UPCOMING_DAYS", "14"))
MAX_ALERTS = 6  # per poll; more than that becomes one summary line


# ── Bürohub ─────────────────────────────────────────────────────────────────────
def _token() -> str:
    tok = os.getenv("BUROHUB_MCP_TOKEN", "").strip()
    if tok:
        return tok
    for f in _claude_json():
        try:
            j = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        for s in [j.get("mcpServers")] + [p.get("mcpServers") for p in (j.get("projects") or {}).values() if p]:
            a = ((s or {}).get("burohub") or {}).get("headers", {}).get("Authorization", "")
            if a:
                return a.split()[-1]
    raise RuntimeError("no Bürohub MCP token (BUROHUB_MCP_TOKEN in .env)")


def list_meetings(start: datetime, end: datetime) -> list[dict]:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": "list_meetings",
                                  "arguments": {"from": start.date().isoformat(), "to": end.date().isoformat()}}}).encode()
    req = urllib.request.Request(MCP_URL, data=body, method="POST", headers={
        "Authorization": "Bearer " + _token(), "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream"})
    with urllib.request.urlopen(req, timeout=30) as r:
        text = r.read().decode("utf-8", "replace")
    if text.lstrip().startswith(("event:", "data:")):
        text = "".join(l[5:] for l in text.splitlines() if l.startswith("data:"))
    j = json.loads(text)
    res = j.get("result") or {}
    if j.get("error") or res.get("isError"):
        raise RuntimeError("Bürohub: " + str((j.get("error") or {}).get("message") or res.get("content", [{}])[0].get("text", "error"))[:200])
    data = json.loads(res["content"][0]["text"])
    if not isinstance(data, list):
        raise RuntimeError("Bürohub: unexpected answer")
    return data


def _local(iso: str) -> datetime:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(TZ)


def _pretty(iso: str) -> str:
    return _local(iso).strftime("%a %d.%m %H:%M")


def _key(m: dict) -> str:
    return f"{m['id']}@{m['starts_at']}"


def _fp(m: dict) -> str:
    return hashlib.sha1(json.dumps([m.get("title"), m.get("ends_at"), m.get("join_url")]).encode()).hexdigest()[:12]


# ── Jarvis ──────────────────────────────────────────────────────────────────────
def emit(event_type: str, message: str, data: dict) -> bool:
    payload = json.dumps({"type": event_type, "source": "burohub", "message": message, "data": data}).encode()
    req = urllib.request.Request(JARVIS_EVENTS, data=payload, method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return bool(json.loads(r.read() or "{}").get("ok", False))
    except Exception as e:
        print(f"[cal] emit failed: {e}", flush=True)
        return False


def _redis():
    import redis
    return redis.from_url(os.getenv("JARVIS_MEMORY_REDIS_URL", "redis://localhost:6379/0"), decode_responses=True)


def write_today(meetings: list[dict]) -> int:
    today = datetime.now(TZ).date()
    out = [{"time": _local(m["starts_at"]).strftime("%H:%M"), "title": m.get("title") or "(no title)",
            "location": "online" if m.get("join_url") else ""}
           for m in sorted(meetings, key=lambda m: m["starts_at"]) if _local(m["starts_at"]).date() == today]
    try:
        _redis().set("jarvis:calendar:today", json.dumps(out), ex=6 * 3600)
    except Exception as e:
        print(f"[cal] redis write failed: {e}", flush=True)
    return len(out)


# ── State ───────────────────────────────────────────────────────────────────────
def load_state() -> dict:
    try:
        s = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return s if s.get("source") == "burohub" else {}   # Titan state → re-baseline
    except Exception:
        return {}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
    tmp.replace(STATE_FILE)


# ── Poll ────────────────────────────────────────────────────────────────────────
def poll_once(state: dict) -> dict:
    now = datetime.now(timezone.utc)
    end = now + timedelta(days=UPCOMING_DAYS)
    all_m = [m for m in list_meetings(now - timedelta(days=1), end + timedelta(days=1)) if not m.get("cancelled")]
    write_today(all_m)

    in_win = lambda iso, lo, hi: lo <= datetime.fromisoformat(iso.replace("Z", "+00:00")) <= hi
    cur = {_key(m): m for m in all_m if in_win(m["starts_at"], now, end)}
    cur_fp = {k: _fp(m) for k, m in cur.items()}

    first = not state
    prev_occ: dict = state.get("occ", {})          # key -> {fp, title, start}
    seen_ids: set = set(state.get("seen_ids", []))
    prev_end = datetime.fromisoformat(state["window_end"]) if state.get("window_end") else end

    new_state = {"source": "burohub", "window_end": end.isoformat(),
                 "occ": {k: {"fp": cur_fp[k], "title": m.get("title") or "(no title)", "start": m["starts_at"]} for k, m in cur.items()},
                 "seen_ids": sorted(seen_ids | {m["id"] for m in all_m})}

    if first:
        soon = sorted(cur.values(), key=lambda m: m["starts_at"])[:5]
        emit("calendar_sync", f"Calendar monitor (Bürohub) started: {len(cur)} events in the next {UPCOMING_DAYS} days"
             + ("; next: " + "; ".join(f"{m.get('title')} ({_pretty(m['starts_at'])})" for m in soon) if soon else ""),
             {"tracked": len(cur)})
        state.clear(); state.update(new_state)
        return {"first_run": True, "tracked": len(cur)}

    # Only compare what both polls could see: from now to the old window end.
    # Occurrences that slid into the past or into the far edge are not changes.
    prev = {k: v for k, v in prev_occ.items() if in_win(v["start"], now, prev_end)}
    both = {k for k in cur if in_win(cur[k]["starts_at"], now, prev_end)}
    added = [k for k in both if k not in prev]
    removed = [k for k in prev if k not in cur]
    changed = [k for k in both if k in prev and prev[k]["fp"] != cur_fp[k]]
    # A brand-new series first seen at the far edge is news too.
    added += [k for k in cur if k not in both and cur[k]["id"] not in seen_ids]

    by_id: dict[str, dict] = {}
    for k in added:
        by_id.setdefault(k.split("@")[0], {"a": [], "r": []})["a"].append(k)
    for k in removed:
        by_id.setdefault(k.split("@")[0], {"a": [], "r": []})["r"].append(k)

    alerts = []
    for mid, g in by_id.items():
        a = sorted(g["a"]); r = sorted(g["r"])
        if a and r:
            m = cur[a[0]]
            alerts.append(("moved", f"Moved: {m.get('title')} {_pretty(prev[r[0]]['start'])} → {_pretty(m['starts_at'])}", m))
        elif a:
            m = cur[a[0]]
            more = f" (+{len(a) - 1} more)" if len(a) > 1 else ""
            alerts.append(("new", f"New: {m.get('title')} {_pretty(m['starts_at'])}{more}", m))
        else:
            p = prev[r[0]]
            alerts.append(("removed", f"Cancelled: {p['title']} {_pretty(p['start'])}", {"id": mid, "title": p["title"], "starts_at": p["start"]}))
    for k in changed:
        m = cur[k]
        alerts.append(("changed", f"Updated: {m.get('title')} {_pretty(m['starts_at'])}", m))

    sent = 0
    for action, msg, m in alerts[:MAX_ALERTS]:
        data = {"action": action, "id": m.get("id"), "summary": m.get("title"), "start": m.get("starts_at"),
                "end": m.get("ends_at"), "start_pretty": _pretty(m["starts_at"]), "join_url": m.get("join_url", ""),
                "organizer": m.get("organizer", "")}
        sent += emit("calendar_event", msg, data)
    if len(alerts) > MAX_ALERTS:
        emit("calendar_event", f"…and {len(alerts) - MAX_ALERTS} more calendar changes", {"action": "summary"})

    state.clear(); state.update(new_state)
    return {"tracked": len(cur), "alerts": len(alerts), "sent": sent}


def main() -> None:
    args = set(sys.argv[1:])
    if "--reset" in args:
        STATE_FILE.unlink(missing_ok=True)
        print("[cal] state reset")
        if "--once" not in args:
            return
    once = "--once" in args
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import heartbeat

    while True:
        try:
            state = load_state()
            result = poll_once(state)
            save_state(state)
            print(f"[cal] {time.strftime('%H:%M:%S')} poll -> {result}", flush=True)
            heartbeat.beat("calendar_monitor", ok=True, detail=str(result), interval=POLL_INTERVAL)
        except Exception as e:
            print(f"[cal] poll error: {e}", flush=True)
            heartbeat.beat("calendar_monitor", ok=False, detail=str(e), interval=POLL_INTERVAL)
        if once:
            break
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
