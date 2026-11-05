#!/usr/bin/env python3
"""
briefing_agent.py — JARVIS OS proactive morning briefing.

Runs via systemd timer (jarvis-briefing.timer, Persistent=true) or `--now`.
Gathers data from the running stack, composes a short briefing with
qwen3:14b, and delivers it to Telegram — one message per section.

Sections (each skips gracefully when its source is unavailable):
  headline     — 2-3 sentence LLM overview of everything below
  plans        — plan_runner outcomes from the last 24h (failed/pending/done)
  bullishbeat  — paper-trading portfolio summary (api.bullishbeat.ai)
  fermentation — batch notes from the vault (Brewing/batches.md)
  lessons      — strongest recent lessons from jarvis_lessons (reflection)

Config (env, all optional):
  BULLISHBEAT_API_URL / BULLISHBEAT_API_KEY
  BRIEFING_BATCH_NOTE      default /mnt/d/Jarvis_vault/Brewing/batches.md
  BRIEFING_SECTIONS        comma list, default all
  BRIEFING_MODEL           default qwen3:14b
"""

import argparse
import json
import logging
import os
import subprocess
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

REDIS_HOST = os.environ.get("JARVIS_REDIS_HOST", "localhost")
OLLAMA_URL = os.environ.get("JARVIS_OLLAMA_URL", "http://localhost:11434")
QDRANT_URL = "http://localhost:6333"
BRIEFING_MODEL = os.environ.get("BRIEFING_MODEL", "qwen3:14b")

BB_URL = os.environ.get("BULLISHBEAT_API_URL", "https://api.bullishbeat.ai").rstrip("/")
BB_KEY = os.environ.get("BULLISHBEAT_API_KEY", "").strip()

# TravelBook — bookings/revenue for the briefing. Needs an ADMIN api key
# (platform-wide, cross-tenant); the /api/jarvis/metrics endpoint requires it.
TB_URL = os.environ.get("TRAVELBOOK_API_URL", "https://travel-nine-topaz.vercel.app").rstrip("/")
TB_KEY = os.environ.get("TRAVELBOOK_API_KEY", "").strip()

BATCH_NOTE = Path(os.environ.get(
    "BRIEFING_BATCH_NOTE", "/mnt/d/Jarvis_vault/Brewing/batches.md"
))

DEFAULT_SECTIONS = ["calendar", "caskra", "travelbook", "plans", "plan_hygiene", "bullishbeat", "fermentation", "lessons", "ai_study"]
SECTIONS = [
    s.strip() for s in os.environ.get("BRIEFING_SECTIONS", ",".join(DEFAULT_SECTIONS)).split(",")
    if s.strip()
]

log = logging.getLogger("briefing")


# ── helpers ──────────────────────────────────────────────────────────────────

def _redis():
    import redis
    return redis.Redis(host=REDIS_HOST, port=6379, decode_responses=True)


def _ollama(prompt: str, timeout: int = 300) -> str:
    payload = json.dumps({
        "model": BRIEFING_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False, "think": False,
        "options": {"temperature": 0.4, "num_predict": 400},
    }).encode()
    req = urllib.request.Request(
        f"{OLLAMA_URL}/api/chat", data=payload,
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read()).get("message", {}).get("content", "").strip()


def _send_telegram(text: str) -> None:
    token = os.environ.get("JARVIS_TELEGRAM_BOT_TOKEN", "").strip()
    # User chat only — the second allowed ID is the mobile bridge channel
    explicit = os.environ.get("JARVIS_TELEGRAM_NOTIFY_CHAT_ID", "").strip()
    chat_ids = [explicit] if explicit else [
        c.strip() for c in
        os.environ.get("JARVIS_TELEGRAM_ALLOWED_CHAT_IDS", "").split(",") if c.strip()
    ][:1]
    if not token or not chat_ids:
        log.warning("telegram not configured — printing instead:\n%s", text)
        return
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from services.telegram_gateway import TelegramGateway
    pieces = TelegramGateway._split_for_telegram(text) or [""]
    for chat_id in chat_ids:
        for i, piece in enumerate(pieces):
            if i:
                time.sleep(0.3)
            try:
                payload = urllib.parse.urlencode({"chat_id": chat_id, "text": piece}).encode()
                urllib.request.urlopen(urllib.request.Request(
                    f"https://api.telegram.org/bot{token}/sendMessage", data=payload,
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                ), timeout=15)
            except Exception as e:
                log.warning("telegram send failed (chunk %d/%d): %s", i + 1, len(pieces), e)


# ── sections ─────────────────────────────────────────────────────────────────

def section_calendar() -> str:
    """Today's events from Redis (jarvis:calendar:today) — an n8n workflow
    with the Google Calendar node fills this key on a morning cron, which
    keeps OAuth out of Jarvis entirely. Value: JSON list of strings or
    {"time": ..., "title": ...} objects, or a plain text blob."""
    try:
        r = _redis()
        raw = r.get("jarvis:calendar:today")
        if not raw:
            return ""
        try:
            events = json.loads(raw)
        except json.JSONDecodeError:
            return f"Calendar:\n{raw.strip()[:600]}"
        if not events:
            return ""
        lines = ["Calendar today:"]
        for e in events[:10]:
            if isinstance(e, dict):
                lines.append(f"- {e.get('time', '')} {e.get('title', e.get('summary', ''))}".strip())
            else:
                lines.append(f"- {e}")
        return "\n".join(lines)
    except Exception as e:
        log.warning("calendar section failed: %s", e)
        return ""


def section_plans() -> str:
    """plan_runner outcomes from the last 24h."""
    try:
        r = _redis()
        cutoff = datetime.now() - timedelta(hours=24)
        lines = []
        for pid in r.hkeys("jarvis:plans"):
            plan = json.loads(r.hget("jarvis:plans", pid))
            tasks = plan.get("tasks", [])
            if not tasks:
                continue
            counts = {"done": 0, "failed": 0, "other": 0}
            recent = False
            for t in tasks:
                uid = f"{pid}:{t.get('task_id')}"
                raw = r.hget("jarvis:task_status", uid)
                if not raw:
                    continue
                st = json.loads(raw)
                state = st.get("status", "")
                counts["done" if state == "done" else "failed" if state == "failed" else "other"] += 1
                try:
                    if datetime.fromisoformat(st.get("updated_at", "")) >= cutoff:
                        recent = True
                except Exception:
                    pass
            if not recent:
                continue
            total = len(tasks)
            goal = (plan.get("goal") or "")[:60].replace("\n", " ")
            if counts["failed"]:
                lines.append(f"⚠️ {pid}: {counts['failed']} failed, {counts['done']}/{total} done — {goal}")
            elif counts["done"] == total:
                lines.append(f"✅ {pid}: complete ({total} tasks) — {goal}")
            elif counts["other"]:
                lines.append(f"⏳ {pid}: in progress {counts['done']}/{total} — {goal}")
        depth = r.llen("jarvis:tasks")
        if depth:
            lines.append(f"Queue: {depth} task(s) waiting")
        if not lines:
            return "Plans: nothing ran in the last 24h."
        return "Plans (last 24h):\n" + "\n".join(lines[:8])
    except Exception as e:
        log.warning("plans section failed: %s", e)
        return ""


# PLAN-20260908-001 (the OctoPrint printer monitor) sat finished-but-never-
# installed for two days and section_plans() never once mentioned it, because
# that section only looks at Redis task activity from the last 24h — Redis is
# ephemeral, and "24h" makes anything older simply disappear, complete or not.
# This reads plan.json on disk instead (durable, no time window) and flags the
# two states that actually went unnoticed: never approved, and done-but-not-
# installed. Also reports how much work is sitting uncommitted in jarvis-os,
# since that's the other thing that made this plan hard to find afterwards.
_VAULT_DIR = Path(os.environ.get("VAULT_DIR", "/mnt/d/Jarvis_vault"))
_PLANS_HISTORY_DIR = _VAULT_DIR / ".jarvis" / "history" / "plans"
_JARVIS_ROOT = Path(os.environ.get("JARVIS_ROOT", "/mnt/e/coding/jarvis-os"))
_STAGING_ROOT = Path(os.environ.get("JARVIS_STAGING_ROOT", "/mnt/e/coding/staging"))
_STALE_UNAPPROVED_HOURS = 4
_UNCOMMITTED_NAG_THRESHOLD = 15
_UNAPPROVED_DISPLAY_MAX = 2  # show at most this many individually; rest -> one summary line


def _plan_age_hours(plan: dict) -> float | None:
    try:
        created = datetime.fromisoformat(plan.get("created_at", ""))
        return (datetime.now() - created.replace(tzinfo=None)).total_seconds() / 3600
    except Exception:
        return None


def _has_staged_output(plan_id: str) -> bool:
    """True if any staging/{dev,tested,approved}/<plan_id>/ holds files.

    plan.json's status has never been updated for anything created before this
    section existed (mark_plan_status only starts firing going forward), so
    EVERY historical plan reads waiting_for_approval — including one-off chat
    requests that never produced anything. Gating on real staged output is
    what tells "PLAN-20260908-001, abandoned mid-flight with working code
    sitting in staging" apart from "someone asked for a lottery site once and
    never followed up." Without this gate the section listed 75+ lines.
    """
    for tier in ("dev", "tested", "approved"):
        d = _STAGING_ROOT / tier / plan_id
        if d.is_dir() and any(d.iterdir()):
            return True
    return False


def section_plan_hygiene() -> str:
    """Stale/uninstalled plans (disk, no time window) + uncommitted file count."""
    lines: list[str] = []
    try:
        unapproved: list[tuple[float, str, str]] = []  # (age_hours, plan_id, goal)

        if _PLANS_HISTORY_DIR.is_dir():
            for pdir in sorted(_PLANS_HISTORY_DIR.iterdir()):
                pfile = pdir / "plan.json"
                if not pfile.is_file():
                    continue
                try:
                    plan = json.loads(pfile.read_text(encoding="utf-8"))
                except Exception:
                    continue
                status = plan.get("status", "unknown")
                age = _plan_age_hours(plan)
                goal = (plan.get("user_request") or plan.get("goal") or "")[:70].replace("\n", " ")

                if (status == "waiting_for_approval" and age is not None
                        and age > _STALE_UNAPPROVED_HOURS and _has_staged_output(pdir.name)):
                    unapproved.append((age, pdir.name, goal))
                    continue

                if status == "done":
                    py_targets = [Path(f).name for f in plan.get("files", []) if f.endswith(".py")]
                    missing = [n for n in py_targets if not (_JARVIS_ROOT / "skills" / n).is_file()]
                    if py_targets and missing:
                        lines.append(f"📦 {pdir.name}: coded and done but never installed "
                                     f"— {', '.join(missing)} not in skills/")

        # Most recent first — that's the one most likely to still be wanted.
        unapproved.sort(key=lambda t: t[0])
        for age, pid, goal in unapproved[:_UNAPPROVED_DISPLAY_MAX]:
            lines.insert(0, f"⏳ {pid}: coded but never approved/installed, {age/24:.1f}d old — {goal}")
        if len(unapproved) > _UNAPPROVED_DISPLAY_MAX:
            rest = unapproved[_UNAPPROVED_DISPLAY_MAX:]
            oldest_age = max(a for a, _, _ in rest)
            lines.append(f"⏳ +{len(rest)} older plan(s) with staged code, never installed "
                         f"(oldest {oldest_age/24:.0f}d) — see staging/dev/ for plan_ids.")

        try:
            out = subprocess.run(
                ["git", "-C", str(_JARVIS_ROOT), "status", "--porcelain"],
                capture_output=True, text=True, timeout=10,
            )
            n = len([l for l in out.stdout.splitlines() if l.strip()])
            if n > _UNCOMMITTED_NAG_THRESHOLD:
                lines.append(f"🗃️ jarvis-os: {n} uncommitted files — the printer-monitor plan "
                             f"was lost in exactly this pile once already.")
        except Exception as e:
            log.warning("git status check failed: %s", e)

        return "\n".join(lines) if lines else ""
    except Exception as e:
        log.warning("plan_hygiene section failed: %s", e)
        return ""


BB_DAILY_MOVE_ALERT_PCT = 6.0


def _bb_get(path: str):
    req = urllib.request.Request(
        f"{BB_URL}{path}",
        headers={"X-API-Key": BB_KEY, "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read())


def section_bullishbeat() -> str:
    """Top 3 AI portfolios (by all-time return): value, 1d change, all-time change.
    Flags any portfolio whose daily change exceeds BB_DAILY_MOVE_ALERT_PCT (either direction)."""
    if not BB_KEY:
        return ""
    try:
        listing = _bb_get("/ai-portfolio/list")
        portfolios = [p for p in (listing.get("portfolios") or []) if p.get("is_active")]
        if not portfolios:
            return ""
        top3 = sorted(portfolios, key=lambda p: p.get("total_return_pct") or 0, reverse=True)[:3]

        parts = ["BullishBeat — top 3 AI portfolios:"]
        for i, p in enumerate(top3, 1):
            try:
                live = _bb_get(f"/ai-portfolio/global?portfolio_id={p['id']}")
            except Exception:
                live = p  # fall back to list data (no daily_pnl_pct available)

            name = live.get("name", p.get("name", "?"))
            value = live.get("portfolio_value", p.get("portfolio_value", 0))
            all_time = live.get("total_return_pct", p.get("total_return_pct", 0))
            daily = live.get("daily_pnl_pct")

            line = f"{i}. {name}: ${value:,.2f} | 1d {daily:+.2f}%" if daily is not None else \
                   f"{i}. {name}: ${value:,.2f} | 1d n/a"
            line += f" | all-time {all_time:+.2f}%"
            if daily is not None and abs(daily) > BB_DAILY_MOVE_ALERT_PCT:
                line += f"  ⚠️ big move today ({daily:+.2f}%)"
            parts.append(line)
        return "\n".join(parts)
    except Exception as e:
        log.warning("bullishbeat section failed: %s", e)
        return ""


def section_travelbook() -> str:
    """TravelBook: today's bookings/revenue + the last 7 days, across all businesses."""
    if not TB_KEY:
        return ""
    try:
        req = urllib.request.Request(
            f"{TB_URL}/api/jarvis/metrics?days=7",
            headers={"x-api-key": TB_KEY, "Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read())
        today = data.get("today") or {}
        totals = data.get("totals") or {}
        parts = ["TravelBook:"]
        parts.append(
            f"- today ({today.get('date','')}): {today.get('bookings',0)} bookings, "
            f"{today.get('gross',0)} € gross"
        )
        parts.append(
            f"- last 7 days: {totals.get('bookings',0)} bookings, {totals.get('gross',0)} € gross"
        )
        by_biz = data.get("byBusiness") or []
        if isinstance(by_biz, list) and by_biz:
            top = by_biz[0]
            parts.append(f"- top: {top.get('business','?')} ({top.get('gross',0)} €)")
        return "\n".join(parts)
    except Exception as e:
        log.warning("travelbook section failed: %s", e)
        return ""


def section_fermentation() -> str:
    """Batch notes from the vault; day counts computed from start dates."""
    if not BATCH_NOTE.exists():
        return ""
    try:
        text = BATCH_NOTE.read_text(encoding="utf-8", errors="ignore").strip()
        if not text:
            return ""
        # Batch entries only: "name | started: YYYY-MM-DD | stage/notes".
        # Skip frontmatter, headings, prose, the example line, and anything
        # under "## Done".
        import re
        out = ["Fermentation:"]
        in_done = False
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.lower().startswith("## done"):
                in_done = True
                continue
            if in_done or "|" not in stripped or "started:" not in stripped.lower():
                continue
            entry = stripped.lstrip("-* ").strip()
            if entry.lower().startswith("example batch"):
                continue
            m = re.search(r"started:\s*(\d{4}-\d{2}-\d{2})", entry, re.IGNORECASE)
            if m:
                try:
                    days = (datetime.now() - datetime.fromisoformat(m.group(1))).days
                    entry += f"  (day {days})"
                except Exception:
                    pass
            out.append(f"- {entry}")
            if len(out) >= 8:
                break
        # Live RuuviTag readings (Windows BLE listener → Redis)
        try:
            r = _redis()
            for mac in sorted(r.smembers("jarvis:sensors:index")):
                d = r.hgetall(f"jarvis:sensors:{mac}")
                if d and d.get("temperature"):
                    label = d.get("name") or mac
                    batch = f" [{d['batch']}]" if d.get("batch") else ""
                    out.append(f"- 🌡 {label}{batch}: {d['temperature']}°C, {d.get('humidity','?')}% RH")
        except Exception:
            pass
        return "\n".join(out) if len(out) > 1 else ""
    except Exception as e:
        log.warning("fermentation section failed: %s", e)
        return ""


def section_ai_study() -> str:
    """Last night's AI-study digest (ai_study_agent.py, 02:00 timer)."""
    try:
        r = _redis()
        digest = r.get("jarvis:ai_study:latest")
        if not digest:
            return ""
        # No tight cap here — the digest is legitimately several KB across
        # 5-6 topics, and _send_telegram now chunks arbitrarily long text
        # into ordered messages instead of the old single 3900-char send.
        # An 800-char cap used to cut this to roughly one topic every
        # morning regardless of chunking; this sanity backstop just guards
        # against a runaway digest, not normal-length nights.
        return "AI study (last night):\n" + digest[:9000]
    except Exception as e:
        log.warning("ai_study section failed: %s", e)
        return ""


def section_lessons() -> str:
    """Strongest recent lessons from the reflection collection."""
    try:
        from qdrant_client import QdrantClient
        q = QdrantClient(url=QDRANT_URL)
        if not q.collection_exists("jarvis_lessons"):
            return ""
        points, _ = q.scroll("jarvis_lessons", limit=100, with_payload=True, with_vectors=False)
        ranked = sorted(points, key=lambda p: p.payload.get("score", 0), reverse=True)
        lines = []
        for p in ranked[:4]:
            pl = p.payload
            lines.append(f"- [{pl.get('type','?')}] {pl.get('lesson','')[:100]}")
        return ("Reflection highlights:\n" + "\n".join(lines)) if lines else ""
    except Exception as e:
        log.warning("lessons section failed: %s", e)
        return ""


def section_caskra() -> str:
    """Today's Caskra (Alchemians) pickups and new orders from the Nile DB.

    Reads DATABASE_URL from the Caskra repo .env (no secret duplication) unless
    CASKRA_DATABASE_URL is set. Resolves the Alchemians tenant by name.
    """
    try:
        import psycopg2
    except Exception:
        log.warning("caskra section: psycopg2 not installed")
        return ""

    db_url = os.environ.get("CASKRA_DATABASE_URL", "").strip()
    if not db_url:
        env_path = Path(os.environ.get("CASKRA_ENV", "/mnt/e/coding/alchemians-inventory/.env"))
        if env_path.exists():
            for line in env_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line.startswith("DATABASE_URL="):
                    db_url = line.split("=", 1)[1].strip().strip('"').strip("'")
    if not db_url:
        return ""

    try:
        conn = psycopg2.connect(db_url, connect_timeout=10)
        conn.autocommit = True
        cur = conn.cursor()

        tenant = os.environ.get("CASKRA_TENANT_ID", "").strip()
        if not tenant:
            cur.execute("SELECT id FROM app.organizations WHERE name ILIKE 'Alchemians%' ORDER BY name LIMIT 1")
            row = cur.fetchone()
            tenant = row[0] if row else None
        if not tenant:
            return ""

        cur.execute(
            """SELECT sale_number, customer_name, customer_phone, pickup_time, total, status
               FROM app.sales
               WHERE tenant_id = %s AND pickup_time::date = CURRENT_DATE
               ORDER BY pickup_time""",
            (tenant,),
        )
        pickups = cur.fetchall()

        cur.execute(
            """SELECT sale_number, customer_name, total, status, pickup_time
               FROM app.sales
               WHERE tenant_id = %s AND created_at::date = CURRENT_DATE
               ORDER BY created_at""",
            (tenant,),
        )
        new_orders = cur.fetchall()
        cur.close()
        conn.close()
    except Exception as e:
        log.warning("caskra section failed: %s", e)
        return ""

    if not pickups and not new_orders:
        return "Caskra: no pickups or new orders today."

    def _hm(v):
        return v.strftime("%H:%M") if hasattr(v, "strftime") else (str(v) if v else "—")

    lines = ["Caskra — today:"]
    if pickups:
        lines.append(f"📦 Pickups ({len(pickups)}):")
        for sn, name, phone, pt, total, status in pickups:
            ph = f" {phone}" if phone else ""
            lines.append(f"- {_hm(pt)} {name or '—'}{ph} — €{total} [{status}] #{sn}")
    if new_orders:
        lines.append(f"🆕 New orders today ({len(new_orders)}):")
        for sn, name, total, status, pt in new_orders:
            pick = f", pickup {pt.strftime('%d.%m %H:%M')}" if hasattr(pt, "strftime") and pt else ""
            lines.append(f"- {name or '—'} — €{total} [{status}]{pick} #{sn}")
    return "\n".join(lines)


# ── composition + delivery ──────────────────────────────────────────────────

def compose_headline(sections: dict[str, str]) -> str:
    data = "\n\n".join(f"## {k}\n{v}" for k, v in sections.items() if v)
    if not data:
        return ""
    prompt = (
        "You are JARVIS writing the 2-3 sentence opening of a morning briefing "
        "for Sami. Summarize only what is notable in the data below — plan "
        "failures, P&L swings, batches needing attention. Dry, concise, "
        "slightly witty butler tone. No greetings longer than two words, no "
        "markdown, no lists. If nothing is notable, say the systems are quiet.\n\n"
        + data
    )
    try:
        return _ollama(prompt)
    except Exception as e:
        log.warning("headline compose failed: %s", e)
        return ""


VAULT_DIR = Path(os.environ.get("VAULT_DIR", "/mnt/d/Jarvis_vault"))
BRIEFING_DIR = VAULT_DIR / "Daily" / "Briefings"


def _save_briefing(text: str) -> None:
    """Archive the briefing to the vault by date and expose it in Redis under
    jarvis:briefing:<date> (+ :latest / :last_date)."""
    date = datetime.now().strftime("%Y-%m-%d")
    try:
        BRIEFING_DIR.mkdir(parents=True, exist_ok=True)
        fm = (f"---\ntype: briefing\ndate: {date}\n"
              f"updated: {datetime.now().strftime('%Y-%m-%d %H:%M')}\n"
              f"tags: [briefing, daily]\n---\n\n")
        (BRIEFING_DIR / f"{date}.md").write_text(fm + text.strip() + "\n", encoding="utf-8")
    except Exception as e:
        log.warning("vault briefing save failed: %s", e)
    try:
        r = _redis()
        r.set(f"jarvis:briefing:{date}", text)
        r.set("jarvis:briefing:latest", text)
        r.set("jarvis:briefing:last_date", date)
    except Exception as e:
        log.warning("redis briefing save failed: %s", e)


def load_saved_briefing(date: str) -> str:
    """Retrieve a previously saved briefing by date (YYYY-MM-DD). Redis first,
    then the vault note. 'today'/'latest'/'' resolve to the newest."""
    date = (date or "").strip().lower()
    try:
        r = _redis()
        if date in ("", "today", "latest"):
            return r.get("jarvis:briefing:latest") or ""
        if date == "yesterday":
            date = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        val = r.get(f"jarvis:briefing:{date}")
        if val:
            return val
    except Exception:
        pass
    try:
        note = BRIEFING_DIR / f"{date}.md"
        if note.exists():
            return note.read_text(encoding="utf-8")
    except Exception:
        pass
    return ""


BUILDERS = {
    "calendar": section_calendar,
    "caskra": section_caskra,
    "travelbook": section_travelbook,
    "plans": section_plans,
    "plan_hygiene": section_plan_hygiene,
    "bullishbeat": section_bullishbeat,
    "fermentation": section_fermentation,
    "lessons": section_lessons,
    "ai_study": section_ai_study,
}


def gather_briefing(sections: list[str] | None = None, with_headline: bool = True) -> str:
    """Assemble the briefing text on demand (used by the `briefing` skill)."""
    names = sections or SECTIONS
    gathered: dict[str, str] = {}
    for name in names:
        fn = BUILDERS.get(name)
        if not fn:
            continue
        try:
            content = fn()
            if content:
                gathered[name] = content
        except Exception as e:
            log.warning("section %s failed: %s", name, e)
    date_str = datetime.now().strftime("%A %d.%m.%Y")
    parts = [f"☀️ Briefing — {date_str}"]
    if with_headline and gathered:
        h = compose_headline(gathered)
        if h:
            parts.append(h)
    for name in names:
        if gathered.get(name):
            parts.append(gathered[name])
    if not gathered:
        parts.append("All quiet — nothing notable to report.")
    text = "\n\n".join(parts)
    _save_briefing(text)
    return text


def run_briefing() -> None:
    gathered: dict[str, str] = {}
    for name in SECTIONS:
        fn = BUILDERS.get(name)
        if fn:
            content = fn()
            if content:
                gathered[name] = content

    date_str = datetime.now().strftime("%A %d.%m.%Y")
    headline = compose_headline(gathered)

    # archive combined briefing to vault + Redis (jarvis:briefing:<date>)
    _save_briefing("\n\n".join([f"☀️ Briefing — {date_str}"]
                               + ([headline] if headline else [])
                               + [gathered[n] for n in SECTIONS if gathered.get(n)]))

    _send_telegram(f"☀️ Morning briefing — {date_str}\n\n{headline}".strip())
    for name in SECTIONS:
        if gathered.get(name):
            time.sleep(0.4)
            _send_telegram(gathered[name])

    # feed the reflection loop
    try:
        r = _redis()
        key = f"jarvis:log:{datetime.now().strftime('%Y-%m-%d')}"
        r.rpush(key, json.dumps({
            "ts": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
            "kind": "tool",
            "user": "(scheduled)",
            "action": f"morning briefing sent ({', '.join(gathered) or 'empty'})",
            "outcome": "success",
            "detail": headline[:200],
        }))
        r.expire(key, 7 * 86400)
        r.set("jarvis:briefing:last_run", datetime.now().isoformat())
    except Exception:
        pass

    log.info("briefing sent: %s", ", ".join(gathered) or "no sections")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--now", action="store_true", help="send a briefing immediately")
    ap.add_argument("--dry", action="store_true", help="gather + compose but print instead of sending")
    args = ap.parse_args()

    if args.dry:
        os.environ["JARVIS_TELEGRAM_BOT_TOKEN"] = ""
    run_briefing()
