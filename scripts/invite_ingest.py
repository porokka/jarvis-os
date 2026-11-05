#!/usr/bin/env python3
"""
JARVIS Invite Guard — safety layer over Titan's auto-imported calendar invites
==============================================================================
Titan auto-imports EVERY calendar invite it receives by email straight into the
CalDAV calendar (verified: even forged / bad-dated invites land within seconds).
That is convenient but unsafe. This guard scans the inbox (read-only IMAP), and
for each invite decides a safety verdict:

  * TRUSTED + valid   → leave it (Titan already added it). Adds it only if Titan
                        somehow missed it.
  * UNTRUSTED sender  → FLAG (⚠️ Telegram + /api/events). With INVITE_AUTO_REMOVE=1
    or INVALID event    it is deleted from the calendar instead.

Trust = INVITE_ALLOW_DOMAINS / INVITE_ALLOW_EMAILS. Validation = UID present +
parseable DTSTART within [today-365d, today+1095d]; fields sanitized/capped.

Safety properties:
  * Read-only mailbox   — IMAP opened readonly; never marks/moves/deletes email.
  * Non-destructive default — AUTO_REMOVE is OFF; suspicious invites are only
    flagged, never deleted, unless you opt in.
  * Idempotent          — Message-ID state (each email once) + per-run cap.
  * No injection        — any event we (re)write is a clean whitelisted VEVENT
    with CR/LF-sanitized values.

Usage:
  python3 invite_ingest.py --once [--verbose]
  python3 invite_ingest.py                 # daemon loop (default 300s)
  INVITE_AUTO_REMOVE=1 python3 invite_ingest.py --once   # also delete suspicious
"""
from __future__ import annotations

import email
import email.utils
import imaplib
import json
import os
import re
import ssl
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))
import calendar_monitor as cm  # reuse CalDAV helpers + .env self-load


# ── Config ──────────────────────────────────────────────────────────────────────
IMAP_HOST = os.getenv("TITAN_IMAP_HOST", "imap.titan.email")
IMAP_PORT = int(os.getenv("TITAN_IMAP_PORT", "993"))
SCAN_DAYS = int(os.getenv("INVITE_SCAN_DAYS", "3"))
MAX_PER_RUN = int(os.getenv("INVITE_MAX_PER_RUN", "20"))
POLL_INTERVAL = int(os.getenv("INVITE_INTERVAL", "300"))
STATE_FILE = Path(os.getenv("INVITE_STATE", str(PROJECT_ROOT / "data" / "invite_ingest_state.json")))

# Trusted senders. Titan auto-imports EVERY invite server-side, so this guard's
# job is to flag (and optionally remove) invites NOT from these senders.
ALLOW_DOMAINS = {d.strip().lower() for d in os.getenv(
    "INVITE_ALLOW_DOMAINS", "poro-it.com,hi-is.com,alchemians.com").split(",") if d.strip()}
ALLOW_EMAILS = {a.strip().lower() for a in os.getenv(
    "INVITE_ALLOW_EMAILS", "").split(",") if a.strip()}

# Safety: auto-remove untrusted/invalid invites Titan auto-added. Default OFF —
# deleting calendar events is destructive, so by default we only FLAG them.
AUTO_REMOVE = os.getenv("INVITE_AUTO_REMOVE", "0").strip() in ("1", "true", "yes")

# Date sanity window
_MIN_DATE = datetime.now(cm.TZ) - timedelta(days=365)
_MAX_DATE = datetime.now(cm.TZ) + timedelta(days=1095)

VERBOSE = "--verbose" in sys.argv


def log(*a):
    print("[invite]", *a, flush=True)


def vlog(*a):
    if VERBOSE:
        log(*a)


# ── State ───────────────────────────────────────────────────────────────────────
def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"seen_msgids": []}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    state["seen_msgids"] = state.get("seen_msgids", [])[-2000:]
    STATE_FILE.with_suffix(".tmp").write_text(json.dumps(state, indent=2), encoding="utf-8")
    STATE_FILE.with_suffix(".tmp").replace(STATE_FILE)


# ── Helpers ─────────────────────────────────────────────────────────────────────
def _sender_email(msg) -> str:
    return (email.utils.parseaddr(msg.get("From", ""))[1] or "").strip().lower()


def _is_allowed(sender: str) -> bool:
    if not sender or "@" not in sender:
        return False
    if sender in ALLOW_EMAILS:
        return True
    return sender.rsplit("@", 1)[-1] in ALLOW_DOMAINS


def _sanitize(value: str, limit: int) -> str:
    # kill CR/LF (ICS line-injection) and control chars; collapse whitespace
    v = re.sub(r"[\r\n\t]+", " ", value or "")
    v = re.sub(r"[\x00-\x1f]", "", v)
    return v.strip()[:limit]


def _prop(block: str, name: str) -> tuple[str, str]:
    m = re.search(rf"^{name}([^:\r\n]*):(.*)$", block, re.M)
    return (m.group(1), m.group(2).strip()) if m else ("", "")


def _safe_uid_filename(uid: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", uid)[:120]


def parse_invite(ics_text: str) -> dict | None:
    text = re.sub(r"\r?\n[ \t]", "", ics_text)  # unfold
    method = (_prop(text, "METHOD")[1] or "").upper()
    m = re.search(r"BEGIN:VEVENT(.*?)END:VEVENT", text, re.S)
    if not m:
        return None
    block = m.group(1)
    uid = _prop(block, "UID")[1]
    dts_params, dts_val = _prop(block, "DTSTART")
    dte_params, dte_val = _prop(block, "DTEND")
    if not uid or not dts_val:
        return None
    dt, all_day = cm._parse_dt(dts_val, dts_params)
    if dt is None:
        return None
    try:
        seq = int(_prop(block, "SEQUENCE")[1] or "0")
    except ValueError:
        seq = 0
    return {
        "method": method or "PUBLISH",
        "uid": uid,
        "summary": _sanitize(_prop(block, "SUMMARY")[1], 200) or "(no title)",
        "location": _sanitize(_prop(block, "LOCATION")[1], 200),
        "description": _sanitize(_prop(block, "DESCRIPTION")[1], 500),
        "organizer": _sanitize(_prop(block, "ORGANIZER")[1], 200),
        "dtstart_params": dts_params, "dtstart": dts_val,
        "dtend_params": dte_params, "dtend": dte_val,
        "dt": dt, "all_day": all_day, "seq": seq,
    }


def validate(inv: dict) -> str | None:
    """Return an error string if the invite should be rejected, else None."""
    if not (_MIN_DATE <= inv["dt"] <= _MAX_DATE):
        return f"DTSTART {inv['dt'].date()} outside sane window"
    if not re.fullmatch(r"\d{8}(T\d{6}Z?)?", inv["dtstart"]):
        return f"unparseable DTSTART value {inv['dtstart']!r}"
    if inv["dtend"] and not re.fullmatch(r"\d{8}(T\d{6}Z?)?", inv["dtend"]):
        return f"unparseable DTEND value {inv['dtend']!r}"
    if len(inv["uid"]) > 255:
        return "UID too long"
    return None


def build_vevent(inv: dict) -> str:
    now = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//JARVIS//invite-ingest//EN",
             "METHOD:PUBLISH", "BEGIN:VEVENT",
             f"UID:{inv['uid']}", f"DTSTAMP:{now}",
             f"DTSTART{inv['dtstart_params']}:{inv['dtstart']}"]
    if inv["dtend"]:
        lines.append(f"DTEND{inv['dtend_params']}:{inv['dtend']}")
    lines.append(f"SUMMARY:{inv['summary']}")
    if inv["location"]:
        lines.append(f"LOCATION:{inv['location']}")
    if inv["description"]:
        lines.append(f"DESCRIPTION:{inv['description']}")
    if inv["organizer"]:
        lines.append(f"ORGANIZER:{inv['organizer']}")
    lines += [f"SEQUENCE:{inv['seq']}", f"LAST-MODIFIED:{now}", "END:VEVENT", "END:VCALENDAR"]
    return "\r\n".join(lines) + "\r\n"


# ── CalDAV write (reuses calendar_monitor auth/host/path) ────────────────────────
def _event_url(uid: str) -> str:
    return cm.CALDAV_HOST + cm.CALDAV_PATH + _safe_uid_filename(uid) + ".ics"


def _existing_seq(auth: str, uid: str) -> int | None:
    st, ics = cm._dav(auth, cm.CALDAV_PATH + _safe_uid_filename(uid) + ".ics", "GET", accept="text/calendar")
    if st != 200 or "BEGIN:VEVENT" not in ics:
        return None
    m = re.search(r"^SEQUENCE:(\d+)", re.sub(r"\r?\n[ \t]", "", ics), re.M)
    return int(m.group(1)) if m else 0


def put_event(auth: str, inv: dict) -> str:
    url = _event_url(inv["uid"])
    body = build_vevent(inv).encode()
    req = urllib.request.Request(url, data=body, method="PUT",
                                 headers={"Authorization": auth, "Content-Type": "text/calendar; charset=utf-8"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return "added" if r.status in (200, 201, 204) else f"http {r.status}"
    except Exception as e:
        return f"put failed: {e}"


REMOVED_LOG = Path(os.getenv("INVITE_REMOVED_LOG", str(PROJECT_ROOT / "data" / "invite_removed_log.jsonl")))


def _find_hrefs_by_uid(auth: str, uid: str) -> list[tuple[str, str]]:
    """Titan stores auto-imported invites under its own filename, so locate the
    actual resource(s) by matching UID. Returns (href, raw_ics) pairs."""
    hits = []
    try:
        _, etags = cm.list_events(auth)
    except Exception:
        return hits
    pat = re.compile(rf"^UID:{re.escape(uid)}\s*$", re.M)
    for href in etags:
        st, ics = cm._dav(auth, href, "GET", accept="text/calendar")
        if st == 200 and isinstance(ics, str) and pat.search(re.sub(r"\r?\n[ \t]", "", ics)):
            hits.append((href, ics))
    return hits


def _log_removed(sender: str, reason: str, inv: dict, removed: list[dict]) -> None:
    """Append an audit record (incl. the full VEVENT) so removals are traceable
    and restorable. The source email always remains in Titan regardless."""
    rec = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "uid": inv["uid"], "summary": inv["summary"], "start": inv["dtstart"],
        "sender": sender, "reason": reason, "count": len(removed),
        "note": "source invite email remains in Titan inbox; re-PUT ics to restore",
        "removed": removed,   # [{href, ics}] — full calendar data for restore
    }
    try:
        REMOVED_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(REMOVED_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        log(f"logged removal of '{inv['summary']}' -> {REMOVED_LOG}")
    except Exception as e:
        log("removed-log write failed:", e)


def _delete_hrefs(auth: str, matches: list[dict]) -> list[dict]:
    """Delete the given calendar resources. matches: [{href, ics}]. Returns the
    ones actually removed (ics captured before deletion for the audit/restore log)."""
    removed = []
    for m in matches:
        st, _ = cm._dav(auth, m["href"], "DELETE")
        if st in (200, 204, 404):
            removed.append(m)
    return removed


def delete_event(auth: str, uid: str) -> list[dict]:
    """Delete all calendar resources for a UID (used outside the scan loop)."""
    return _delete_hrefs(auth, [{"href": h, "ics": i} for h, i in _find_hrefs_by_uid(auth, uid)])


# ── Emit to Jarvis ──────────────────────────────────────────────────────────────
def emit(event_type: str, message: str, data: dict) -> None:
    payload = json.dumps({"type": event_type, "source": "invite-ingest",
                          "message": message, "data": data}).encode()
    try:
        urllib.request.urlopen(urllib.request.Request(
            cm.JARVIS_EVENTS, data=payload,
            headers={"Content-Type": "application/json"}, method="POST"), timeout=10)
    except Exception as e:
        log("emit failed:", e)


def notify_telegram(text: str) -> None:
    """Push a safety alert to the user's phone (first allowed chat)."""
    import urllib.parse
    token = (os.environ.get("JARVIS_TELEGRAM_BOT_TOKEN")
             or os.environ.get("TELEGRAM_BOT_TOKEN", "")).strip()
    chat = os.environ.get("JARVIS_TELEGRAM_NOTIFY_CHAT_ID", "").strip()
    if not chat:
        ids = [c.strip() for c in os.environ.get("JARVIS_TELEGRAM_ALLOWED_CHAT_IDS", "").split(",") if c.strip()]
        chat = ids[0] if ids else ""
    if not token or not chat:
        return
    try:
        sys.path.insert(0, str(PROJECT_ROOT))
        from services.telegram_gateway import TelegramGateway
        for i, piece in enumerate(TelegramGateway._split_for_telegram(text) or [""]):
            if i:
                time.sleep(0.3)
            urllib.request.urlopen(urllib.request.Request(
                f"https://api.telegram.org/bot{token}/sendMessage",
                data=urllib.parse.urlencode({"chat_id": chat, "text": piece}).encode(),
                headers={"Content-Type": "application/x-www-form-urlencoded"}), timeout=10)
    except Exception as e:
        log("telegram failed:", e)


# ── IMAP scan ────────────────────────────────────────────────────────────────────
def _extract_ics(msg) -> list[str]:
    out = []
    for part in msg.walk():
        ctype = (part.get_content_type() or "").lower()
        fname = (part.get_filename() or "").lower()
        if ctype == "text/calendar" or fname.endswith(".ics"):
            try:
                payload = part.get_payload(decode=True)
                if payload:
                    out.append(payload.decode(part.get_content_charset() or "utf-8", "replace"))
            except Exception:
                continue
    return out


def scan_once(state: dict) -> dict:
    user, pw = cm._creds()
    auth = cm._auth_header(user, pw)
    counts = {"ok": 0, "added": 0, "flagged": 0, "removed": 0, "notified": 0, "skipped": 0}

    imap = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT, ssl_context=ssl.create_default_context(), timeout=20)
    imap.login(user, pw)
    imap.select("INBOX", readonly=True)  # READ ONLY — never modifies the mailbox
    since = (datetime.now() - timedelta(days=SCAN_DAYS)).strftime("%d-%b-%Y")
    typ, data = imap.search(None, "SINCE", since)
    ids = data[0].split() if data and data[0] else []
    seen = set(state.get("seen_msgids", []))
    processed = 0

    # Build UID -> [{href, ics}] once (Titan stores invites under its own
    # filenames). Used for both presence detection and deletion — consistently.
    uid_map: dict[str, list[dict]] = {}
    try:
        _, etags = cm.list_events(auth)
        for href in etags:
            st, ics = cm._dav(auth, href, "GET", accept="text/calendar")
            if st == 200 and isinstance(ics, str):
                um = re.search(r"^UID:(.*)$", re.sub(r"\r?\n[ \t]", "", ics), re.M)
                if um:
                    uid_map.setdefault(um.group(1).strip(), []).append({"href": href, "ics": ics})
    except Exception as ex:
        vlog("uid_map build failed:", ex)

    for num in reversed(ids):  # newest first
        if processed >= MAX_PER_RUN:
            break
        typ, mdata = imap.fetch(num, "(RFC822)")
        if typ != "OK" or not mdata or not mdata[0]:
            continue
        msg = email.message_from_bytes(mdata[0][1])
        msgid = (msg.get("Message-ID") or f"noid-{num.decode()}").strip()
        if msgid in seen:
            continue
        ics_list = _extract_ics(msg)
        if not ics_list:
            continue

        sender = _sender_email(msg)
        trusted = _is_allowed(sender)
        for ics in ics_list:
            inv = parse_invite(ics)
            if not inv:
                continue
            processed += 1
            seen.add(msgid)

            if inv["method"] in ("REPLY", "COUNTER", "REFRESH"):
                counts["skipped"] += 1
                continue

            err = validate(inv)
            when = "?" if err else ("all day" if inv["all_day"] else inv["dt"].strftime("%Y-%m-%d %H:%M"))
            matches = uid_map.get(inv["uid"], [])         # calendar resources Titan auto-added
            present = bool(matches)

            # Decide safety verdict. Titan auto-imports every invite, so our job
            # is to guard: flag/remove anything untrusted or invalid.
            problem = err if err else (None if trusted else "untrusted sender")

            if problem is None:
                counts["ok"] += 1                       # trusted + valid — Titan handled it
                if not present:                          # rare: Titan missed it → add as backup
                    put_event(auth, inv)
                    counts["added"] += 1
                    emit("calendar_event", f"Added trusted invite from {sender}: {inv['summary']} on {when}",
                         {"action": "added", "sender": sender, **_pub(inv)})
                continue

            # Suspicious invite (untrusted or invalid).
            if present and AUTO_REMOVE:
                removed = _delete_hrefs(auth, matches)
                _log_removed(sender, problem, inv, removed)   # audit trail (restorable)
                counts["removed"] += 1
                msgtxt = (f"🛡️ Removed suspicious auto-added invite: '{inv['summary']}' ({when}) "
                          f"from {sender} — {problem}. Email kept in Titan; logged for restore.")
                emit("calendar_invite_removed", msgtxt,
                     {"action": "removed", "sender": sender, "reason": problem,
                      "removed_count": len(removed), **_pub(inv)})
                notify_telegram(msgtxt)
            elif present:
                counts["flagged"] += 1
                msgtxt = (f"⚠️ Titan auto-added an invite from UNTRUSTED/invalid source — review:\n"
                          f"'{inv['summary']}' ({when})\nfrom {sender} · reason: {problem}")
                emit("calendar_invite_flagged", msgtxt,
                     {"action": "flagged", "sender": sender, "reason": problem, **_pub(inv)})
                notify_telegram(msgtxt)
            else:
                counts["notified"] += 1                  # not in calendar; just note it
                emit("calendar_invite", f"Invite from {sender} (untrusted/invalid, not in calendar): {inv['summary']}",
                     {"action": "notify", "sender": sender, "reason": problem, **_pub(inv)})

    imap.logout()
    state["seen_msgids"] = list(seen)
    return counts


def _pub(inv: dict) -> dict:
    return {"summary": inv["summary"], "start": inv["dtstart"], "uid": inv["uid"],
            "location": inv["location"], "organizer": inv["organizer"]}


def main() -> None:
    once = "--once" in sys.argv
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import heartbeat

    while True:
        try:
            state = load_state()
            counts = scan_once(state)
            save_state(state)
            log(time.strftime("%H:%M:%S"), "scan ->", counts)
            heartbeat.beat("invite_guard", ok=True, detail=str(counts), interval=POLL_INTERVAL)
        except Exception as e:
            log("scan error:", e)
            heartbeat.beat("invite_guard", ok=False, detail=str(e), interval=POLL_INTERVAL)
        if once:
            break
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
