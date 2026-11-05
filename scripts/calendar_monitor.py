#!/usr/bin/env python3
"""
JARVIS Calendar Monitor — Titan CalDAV → /api/events
====================================================
Polls the Titan CalDAV calendar (which has no IDLE and no plain ICS feed, and
whose REPORT does not return inline calendar-data), detects new/changed/deleted
events by ETag, and posts them to the JARVIS ReAct server at /api/events.

Runs Jarvis-side because n8n's HTTP node cannot speak CalDAV (REPORT/PROPFIND).

Credentials come from KeePass (jarvis/email/<JARVIS_MASTER_EMAIL>) — the same
Titan account used for email.

Usage:
  python3 calendar_monitor.py --once     # single poll (systemd timer / testing)
  python3 calendar_monitor.py            # daemon loop (default interval 300s)
  python3 calendar_monitor.py --reset    # clear state (re-baseline)
"""
from __future__ import annotations

import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Europe/Tallinn")
except Exception:  # pragma: no cover
    TZ = timezone(timedelta(hours=3))

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

# ── .env self-load (works under nohup/systemd) ──────────────────────────────────
def _load_dotenv(path: Path) -> None:
    try:
        if not path.exists():
            return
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

# ── Config ──────────────────────────────────────────────────────────────────────
CALDAV_HOST = os.getenv("TITAN_CALDAV_HOST", "https://dav.titan.email")
MASTER_EMAIL = os.getenv("JARVIS_MASTER_EMAIL", "").strip()
TITAN_CALENDAR_ID = os.getenv("TITAN_CALENDAR_ID", "").strip()
CALDAV_PATH = os.getenv("TITAN_CALDAV_PATH", f"/principals/{MASTER_EMAIL}/calendar/{TITAN_CALENDAR_ID}/")
JARVIS_EVENTS = os.getenv("JARVIS_API_URL", "http://127.0.0.1:7900").rstrip("/") + "/api/events"
STATE_FILE = Path(os.getenv("JARVIS_CAL_STATE", str(PROJECT_ROOT / "data" / "calendar_monitor_state.json")))
POLL_INTERVAL = int(os.getenv("JARVIS_CAL_INTERVAL", "300"))   # seconds
UPCOMING_DAYS = int(os.getenv("JARVIS_CAL_UPCOMING_DAYS", "14"))


def _creds() -> tuple[str, str]:
    from keepass_secrets import get_keepass
    group = get_keepass().find_groups(path=["jarvis", "email"])
    # Compared case-insensitively: entry titles don't always match the
    # lowercase address (e.g. a capitalised first letter).
    for e in (group.entries if group else []):
        if (e.title or "").lower() == MASTER_EMAIL.lower():
            return (e.username or "").strip(), e.password
    raise RuntimeError("Titan email credential not found in KeePass (check JARVIS_MASTER_EMAIL)")


def _auth_header(user: str, pw: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()


# ── CalDAV ──────────────────────────────────────────────────────────────────────
def _dav(auth: str, path: str, method: str, body: str | None = None, depth: str | None = None,
         accept: str = "application/xml") -> tuple[int, str]:
    headers = {"Authorization": auth, "Accept": accept}
    if depth is not None:
        headers["Depth"] = depth
    if body:
        headers["Content-Type"] = "application/xml; charset=utf-8"
    url = path if path.startswith("http") else CALDAV_HOST + path
    req = urllib.request.Request(url, data=body.encode() if body else None, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as ex:
        return ex.code, (ex.read() or b"").decode("utf-8", "replace")


_PROPFIND_LIST = (
    '<?xml version="1.0"?><d:propfind xmlns:d="DAV:" '
    'xmlns:cs="http://calendarserver.org/ns/"><d:prop><d:getetag/><cs:getctag/></d:prop></d:propfind>'
)


def list_events(auth: str) -> tuple[str, dict[str, str]]:
    """Return (ctag, {href: etag}) for every .ics resource in the calendar."""
    st, xml = _dav(auth, CALDAV_PATH, "PROPFIND", _PROPFIND_LIST, depth="1")
    if st >= 400:
        raise RuntimeError(f"PROPFIND failed: {st}")
    ctag_m = re.search(r"getctag[^>]*>([^<]*)</", xml, re.I)
    ctag = ctag_m.group(1).strip() if ctag_m else ""
    etags: dict[str, str] = {}
    for resp in re.findall(r"<[^>]*?:?response[ >].*?</[^>]*?:?response>", xml, re.S | re.I):
        href_m = re.search(r":?href[^>]*>([^<]+)</", resp, re.I)
        etag_m = re.search(r":?getetag[^>]*>([^<]*)</", resp, re.I)
        if not href_m:
            continue
        href = href_m.group(1).strip()
        if href.endswith(".ics"):
            etags[href] = (etag_m.group(1).strip() if etag_m else "")
    return ctag, etags


def _unfold(ics: str) -> str:
    return re.sub(r"\r?\n[ \t]", "", ics)


def parse_event(ics: str) -> dict:
    """Parse the VEVENT block (not VTIMEZONE) into a flat dict."""
    text = _unfold(ics)
    m = re.search(r"BEGIN:VEVENT(.*?)END:VEVENT", text, re.S)
    block = m.group(1) if m else text

    def field(name: str) -> str:
        mm = re.search(rf"^{name}(;[^:\r\n]*)?:(.*)$", block, re.M)
        return mm.group(2).strip() if mm else ""

    return {
        "summary": field("SUMMARY") or "(no title)",
        "start": field("DTSTART"),
        "end": field("DTEND"),
        "location": field("LOCATION"),
        "uid": field("UID"),
        "rrule": field("RRULE"),
        "last_modified": field("LAST-MODIFIED"),
        "organizer": field("ORGANIZER"),
    }


# ── Jarvis emit ─────────────────────────────────────────────────────────────────
def emit(event_type: str, message: str, data: dict) -> bool:
    payload = json.dumps({"type": event_type, "source": "titan-caldav",
                          "message": message, "data": data}).encode()
    req = urllib.request.Request(JARVIS_EVENTS, data=payload,
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read() or "{}").get("ok", False)
    except Exception as e:
        print(f"[cal] emit failed: {e}", flush=True)
        return False


# ── State ───────────────────────────────────────────────────────────────────────
def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"ctag": "", "etags": {}}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


# ── Google Calendar mirror (one-way Titan → Google) ─────────────────────────────
# Auth: service account (config/gcal-service-account.json) + the target calendar
# shared with the SA email. No OAuth browser flow, no refresh-token expiry.
GCAL_SA_JSON = os.getenv("GCAL_SA_JSON", str(PROJECT_ROOT / "config" / "gcal-service-account.json"))
GCAL_CALENDAR_ID = os.getenv("GCAL_CALENDAR_ID", "").strip()
GCAL_SYNC = (os.getenv("GCAL_SYNC", "1").strip() in ("1", "true", "yes")) and Path(GCAL_SA_JSON).exists() and bool(GCAL_CALENDAR_ID)

_gcal_creds = None


def _gcal_token():
    global _gcal_creds
    try:
        from google.oauth2 import service_account
        from google.auth.transport.requests import Request
        if _gcal_creds is None:
            _gcal_creds = service_account.Credentials.from_service_account_file(
                GCAL_SA_JSON, scopes=["https://www.googleapis.com/auth/calendar"])
        if not _gcal_creds.valid:
            _gcal_creds.refresh(Request())
        return _gcal_creds.token
    except Exception as e:
        print(f"[cal] gcal auth failed: {e}", flush=True)
        return None


def _gcal_api(method: str, path: str, body=None):
    tok = _gcal_token()
    if not tok:
        return None, "no token"
    import urllib.parse as _up
    url = f"https://www.googleapis.com/calendar/v3/calendars/{_up.quote(GCAL_CALENDAR_ID)}/{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Authorization": f"Bearer {tok}",
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        return e.code, (e.read() or b"").decode()[:200]
    except Exception as e:
        return None, str(e)[:150]


def _gcal_time(value: str):
    """Titan DTSTART/DTEND raw value → Google start/end object."""
    v = (value or "").strip()
    m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})(Z?)", v)
    if m:
        y, mo, d, hh, mi, ss, z = m.groups()
        iso = f"{y}-{mo}-{d}T{hh}:{mi}:{ss}"
        return {"dateTime": iso + "Z"} if z else {"dateTime": iso, "timeZone": "Europe/Tallinn"}
    m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})", v)
    if m:
        return {"date": "%s-%s-%s" % m.groups()}
    return None


def _gcal_body(ev: dict):
    start = _gcal_time(ev.get("start", ""))
    if not start:
        return None
    end = _gcal_time(ev.get("end", "")) if ev.get("end") else None
    if not end:  # Google requires an end — default 1h / next day
        if "date" in start:
            d = datetime.strptime(start["date"], "%Y-%m-%d") + timedelta(days=1)
            end = {"date": d.strftime("%Y-%m-%d")}
        else:
            iso = start["dateTime"].rstrip("Z")
            d = datetime.strptime(iso, "%Y-%m-%dT%H:%M:%S") + timedelta(hours=1)
            end = {"dateTime": d.strftime("%Y-%m-%dT%H:%M:%S")
                   + ("Z" if start["dateTime"].endswith("Z") else "")}
            if "timeZone" in start:
                end["timeZone"] = start["timeZone"]
    body = {"summary": ev.get("summary") or "(no title)", "start": start, "end": end,
            "description": "Synced from Titan calendar by JARVIS",
            "extendedProperties": {"private": {"titanUid": ev.get("uid", ""), "jarvisSync": "titan"}}}
    if ev.get("location"):
        body["location"] = ev["location"]
    if ev.get("rrule"):
        body["recurrence"] = ["RRULE:" + ev["rrule"]]
    return body


def gcal_upsert(state: dict, href: str, ev: dict) -> None:
    if not GCAL_SYNC:
        return
    body = _gcal_body(ev)
    if body is None:
        return
    gmap = state.setdefault("gcal_map", {})
    gid = gmap.get(href)
    if gid:
        st, resp = _gcal_api("PATCH", f"events/{gid}", body)
        if st and st < 300:
            print(f"[cal] gcal updated: {ev.get('summary')}", flush=True)
            return
        if st != 404:  # 404 → recreate below
            print(f"[cal] gcal update failed ({st}): {resp}", flush=True)
            return
    st, resp = _gcal_api("POST", "events", body)
    if st and st < 300 and isinstance(resp, dict):
        gmap[href] = resp.get("id")
        print(f"[cal] gcal added: {ev.get('summary')}", flush=True)
    else:
        print(f"[cal] gcal insert failed ({st}): {resp}", flush=True)


def gcal_delete(state: dict, href: str) -> None:
    if not GCAL_SYNC:
        return
    gid = state.setdefault("gcal_map", {}).pop(href, None)
    if not gid:
        return
    st, _ = _gcal_api("DELETE", f"events/{gid}")
    print(f"[cal] gcal removed (http {st})", flush=True)


def _gcal_backfill(state: dict, auth: str, etags: dict) -> int:
    """One-time mirror of current events (today onward, plus recurring)."""
    state.setdefault("gcal_map", {})
    today = time.strftime("%Y%m%d")
    n = 0
    for href in etags:
        st, ics = _dav(auth, href, "GET", accept="text/calendar")
        if st != 200 or "BEGIN:VEVENT" not in ics:
            continue
        ev = parse_event(ics)
        if not ev.get("start"):
            continue
        if ev.get("rrule") or ev["start"][:8] >= today:
            gcal_upsert(state, href, ev)
            n += 1
    return n


# ── Today's schedule (for the morning briefing) ─────────────────────────────────
def _redis():
    import redis
    url = os.getenv("JARVIS_MEMORY_REDIS_URL", "redis://localhost:6379/0")
    return redis.from_url(url, decode_responses=True)


def _vevent_block(ics: str) -> str:
    m = re.search(r"BEGIN:VEVENT(.*?)END:VEVENT", _unfold(ics), re.S)
    return m.group(1) if m else ""


def _prop(block: str, name: str) -> tuple[str, str]:
    """Return (params, value) for a property line, e.g. DTSTART;TZID=..:<value>."""
    m = re.search(rf"^{name}([^:\r\n]*):(.*)$", block, re.M)
    return (m.group(1), m.group(2).strip()) if m else ("", "")


def _parse_dt(value: str, params: str):
    """Return (aware_datetime_local, all_day)."""
    v = value.strip()
    all_day = "VALUE=DATE" in params.upper() and "DATE-TIME" not in params.upper()
    is_utc = v.endswith("Z")
    v = v.rstrip("Z")
    try:
        if re.fullmatch(r"\d{8}T\d{6}", v):
            dt = datetime.strptime(v, "%Y%m%dT%H%M%S")
        elif re.fullmatch(r"\d{8}", v):
            dt, all_day = datetime.strptime(v, "%Y%m%d"), True
        else:
            return None, False
    except ValueError:
        return None, False
    if all_day:
        return dt.replace(tzinfo=TZ), True
    if is_utc:
        return dt.replace(tzinfo=timezone.utc).astimezone(TZ), False
    return dt.replace(tzinfo=TZ), False  # floating / TZID → treat as local


def _occurs_today(dtstart, rrule: str, all_day: bool) -> bool:
    now = datetime.now(TZ)
    day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    day1 = day0 + timedelta(days=1)
    if not rrule:
        return day0.date() == dtstart.date()
    try:
        from dateutil.rrule import rrulestr
        occ = rrulestr(rrule, dtstart=dtstart).between(day0, day1, inc=True)
        return len(occ) > 0
    except Exception:
        return day0.date() == dtstart.date()


def todays_schedule(auth: str) -> list[dict]:
    """Events occurring today (local), with recurrence expansion."""
    _, etags = list_events(auth)
    out = []
    for href in etags:
        st, ics = _dav(auth, href, "GET", accept="text/calendar")
        if st != 200 or "BEGIN:VEVENT" not in ics:
            continue
        block = _vevent_block(ics)
        p_params, p_val = _prop(block, "DTSTART")
        if not p_val:
            continue
        dt, all_day = _parse_dt(p_val, p_params)
        if dt is None:
            continue
        rrule = _prop(block, "RRULE")[1]
        if _occurs_today(dt, rrule, all_day):
            summary = (_prop(block, "SUMMARY")[1] or "(no title)")
            loc = _prop(block, "LOCATION")[1]
            out.append({"time": "all day" if all_day else dt.strftime("%H:%M"),
                        "title": summary, "location": loc, "_s": dt.strftime("%H%M") if not all_day else "0000"})
    out.sort(key=lambda e: (e["time"] != "all day" and False, e["_s"]))
    for e in out:
        e.pop("_s", None)
    return out


def write_calendar_today(auth: str) -> int:
    sched = todays_schedule(auth)
    try:
        _redis().set("jarvis:calendar:today", json.dumps(sched), ex=6 * 3600)
    except Exception as e:
        print(f"[cal] redis write failed: {e}", flush=True)
    return len(sched)


# ── Poll ────────────────────────────────────────────────────────────────────────
def _fmt_start(v: str) -> str:
    # DTSTART values: 20260507T073000Z, 20260507T093000, 20260507
    d = v.strip()
    m = re.match(r"(\d{4})(\d{2})(\d{2})(?:T(\d{2})(\d{2}))?", d)
    if not m:
        return d
    y, mo, da, hh, mi = m.groups()
    return f"{y}-{mo}-{da}" + (f" {hh}:{mi}" if hh else "")


def poll_once(auth: str, state: dict) -> dict:
    ctag, etags = list_events(auth)
    prev = state.get("etags", {})
    first_run = not prev

    # Refresh today's schedule into Redis (jarvis:calendar:today) for the morning
    # briefing — only when the calendar changed or the day rolled over.
    today_str = time.strftime("%Y-%m-%d")
    if first_run or ctag != state.get("ctag") or state.get("schedule_date") != today_str:
        try:
            n = write_calendar_today(auth)
            state["schedule_date"] = today_str
            print(f"[cal] today's schedule refreshed -> {n} event(s)", flush=True)
        except Exception as e:
            print(f"[cal] schedule refresh failed: {e}", flush=True)

    # One-time Google backfill (today onward + recurring), then incremental.
    if GCAL_SYNC and "gcal_map" not in state:
        try:
            n = _gcal_backfill(state, auth, etags)
            print(f"[cal] gcal backfill -> {n} event(s) mirrored", flush=True)
        except Exception as e:
            print(f"[cal] gcal backfill failed: {e}", flush=True)

    new_hrefs = [h for h in etags if h not in prev]
    changed = [h for h in etags if h in prev and etags[h] != prev[h]]
    deleted = [h for h in prev if h not in etags]

    if first_run:
        # Baseline silently, then announce a summary so we never flood on start.
        upcoming = []
        for href in list(etags)[:200]:
            st, ics = _dav(auth, href, "GET", accept="text/calendar")
            if st == 200 and "BEGIN:VEVENT" in ics:
                ev = parse_event(ics)
                upcoming.append(ev)
        upcoming_sorted = sorted([e for e in upcoming if e["start"]], key=lambda e: e["start"])
        soon = [e for e in upcoming_sorted if e["start"][:8] >= time.strftime("%Y%m%d")][:8]
        msg = f"Calendar monitor started — tracking {len(etags)} events; next up: " + \
              ("; ".join(f"{e['summary']} ({_fmt_start(e['start'])})" for e in soon) if soon else "none upcoming")
        emit("calendar_sync", msg, {"tracked": len(etags),
             "upcoming": [{"summary": e["summary"], "start": _fmt_start(e["start"]),
                           "uid": e["uid"]} for e in soon]})
        state["etags"] = etags
        state["ctag"] = ctag
        return {"first_run": True, "tracked": len(etags), "upcoming": len(soon)}

    emitted = {"new": 0, "changed": 0, "deleted": 0}
    for href in new_hrefs + changed:
        st, ics = _dav(auth, href, "GET", accept="text/calendar")
        if st != 200 or "BEGIN:VEVENT" not in ics:
            continue
        ev = parse_event(ics)
        action = "new" if href in new_hrefs else "changed"
        verb = "New" if action == "new" else "Updated"
        msg = f"{verb} calendar event: {ev['summary']} on {_fmt_start(ev['start'])}"
        if emit("calendar_event", msg, {**ev, "start_pretty": _fmt_start(ev["start"]),
                                        "action": action, "href": href}):
            emitted[action] += 1
        try:
            gcal_upsert(state, href, ev)   # mirror to Google
        except Exception as e:
            print(f"[cal] gcal upsert error: {e}", flush=True)

    for href in deleted:
        if emit("calendar_event", f"Calendar event removed ({href.rsplit('/', 1)[-1]})",
                {"action": "deleted", "href": href}):
            emitted["deleted"] += 1
        try:
            gcal_delete(state, href)       # mirror deletion to Google
        except Exception as e:
            print(f"[cal] gcal delete error: {e}", flush=True)

    state["etags"] = etags
    state["ctag"] = ctag
    return emitted


def main() -> None:
    args = set(sys.argv[1:])
    if "--reset" in args:
        try:
            STATE_FILE.unlink()
            print("[cal] state reset")
        except FileNotFoundError:
            pass
        if "--once" not in args and not args - {"--reset"}:
            return

    user, pw = _creds()
    auth = _auth_header(user, pw)
    once = "--once" in args

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import heartbeat

    while True:
        try:
            state = load_state()
            result = poll_once(auth, state)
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
