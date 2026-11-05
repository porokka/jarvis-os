#!/usr/bin/env python3
"""
Spam cleanup for Titan mailboxes (JARVIS_MASTER_EMAIL, JARVIS_SECOND_EMAIL).

Two stages:
  scan   - score every message in every folder (except Sent/Drafts/Trash/Spam).
           score >= 85  -> moved to the Spam folder automatically (audited, restorable)
           50 <= s < 85 -> written to the review list for the web UI
           optional --llm refines the 40-90 band with local Gemma (:8091)
  serve  - review UI on http://localhost:7910 - list, filter by account/month/
           date, select all, then Delete (-> Trash), Spam (-> Spam folder),
           Keep (whitelist sender + drop) or Remove from list.

Credentials come from KeePass (jarvis/email/*) via keepass_secrets, so run with
jarvis-os .env loaded:
    cd /mnt/e/coding/jarvis-os && set -a && . ./.env && set +a
    python3 scripts/spam_cleaner.py scan --account all --llm
    python3 scripts/spam_cleaner.py serve

State lives in data/spam/: review.json, actions_log.jsonl (every move, with
enough header info to find the message again), whitelist.json, seen.json
(scored UIDs so rescans only look at new mail).
"""

import argparse
import email
import email.header
import email.utils
import imaplib
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
import keepass_secrets as ks  # noqa: E402

DATA_DIR = SCRIPT_DIR.parent / "data" / "spam"
REVIEW_FILE = DATA_DIR / "review.json"
LOG_FILE = DATA_DIR / "actions_log.jsonl"
WHITELIST_FILE = DATA_DIR / "whitelist.json"
SEEN_FILE = DATA_DIR / "seen.json"

IMAP_HOST = "imap.titan.email"
IMAP_PORT = 993

ACCOUNTS = {
    # kp_path is the full KeePass path — title lookup would be ambiguous
    # (a stale pre-Titan entry shares the title of the second mailbox).
    label: {"user": addr, "kp_path": f"jarvis/email/{addr}"}
    for label, addr in (
        ("poro-it", os.getenv("JARVIS_MASTER_EMAIL", "").strip()),
        ("hi-is", os.getenv("JARVIS_SECOND_EMAIL", "").strip()),
    )
    if addr
}

OWN_DOMAINS = {d.strip().lower() for d in os.getenv("JARVIS_OWN_DOMAINS", "").split(",") if d.strip()}
SKIP_FOLDER_FLAGS = {"\\Sent", "\\Drafts", "\\Trash", "\\Junk"}
SKIP_FOLDER_NAMES = {"sent", "sent items", "drafts", "trash", "spam", "scheduled",
                     "calendar", "contacts", "notes", "journal", "tasks"}

SPAM_FOLDER = "Spam"
TRASH_FOLDER = "Trash"

GEMMA_URL = "http://localhost:8091/v1/chat/completions"

SPAM_TLDS = {".xyz", ".top", ".club", ".loan", ".work", ".click", ".link", ".gq",
             ".tk", ".ml", ".cf", ".icu", ".rest", ".buzz", ".cam", ".date",
             ".bid", ".stream", ".racing", ".win", ".men", ".party"}

SUBJECT_SPAM_WORDS = [
    "viagra", "cialis", "pharmacy", "lottery", "winner", "you won", "prize",
    "jackpot", "casino", "bitcoin", "crypto", "investment opportunity", "forex",
    "loan offer", "credit score", "debt", "inheritance", "beneficiary",
    "million usd", "million dollars", "wire transfer", "western union",
    "act now", "urgent response", "limited time", "risk free", "free money",
    "weight loss", "miracle", "enlargement", "hot singles", "dating",
    "sex", "adult", "escort", "unclaimed", "compensation fund", "atm card",
    "dear friend", "dear beneficiary", "confidential business",
]
MARKETING_WORDS = [
    "sale", "% off", "discount", "deal", "offer expires", "newsletter",
    "webinar", "black friday", "cyber monday", "promo", "voucher", "coupon",
]


# ─── util ────────────────────────────────────────────────────────────────────

def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path: Path, obj):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def log_action(entry: dict):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    entry["ts"] = now_iso()
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def decode_hdr(value) -> str:
    if not value:
        return ""
    try:
        parts = email.header.decode_header(str(value))
        out = []
        for part, charset in parts:
            if isinstance(part, bytes):
                out.append(part.decode(charset or "utf-8", errors="replace"))
            else:
                out.append(part)
        return "".join(out)
    except Exception:
        return str(value)


def addr_of(value: str) -> str:
    return (email.utils.parseaddr(value or "")[1] or "").lower()


def domain_of(addr: str) -> str:
    return addr.rsplit("@", 1)[-1].lower() if "@" in addr else ""


# ─── IMAP ────────────────────────────────────────────────────────────────────

def imap_login(account: str) -> imaplib.IMAP4_SSL:
    cfg = ACCOUNTS[account]
    kp = ks.get_keepass()
    pw = None
    for e in kp.entries:
        if "/".join(e.path or []).lower() == cfg["kp_path"].lower():
            pw = e.password
            break
    if not pw:
        raise RuntimeError(f"No KeePass entry at {cfg['kp_path']}")
    ks.log_event("secret_access", f"caller=spam_cleaner ref={cfg['kp_path']} result=ok")
    conn = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT)
    conn.login(cfg["user"], pw)
    return conn


LIST_RE = re.compile(rb'\((?P<flags>[^)]*)\)\s+"(?P<delim>[^"]*)"\s+(?P<name>.+)$')


def list_folders(conn) -> list:
    """Return [(name, flags_set)] from LIST, robust against quoted names."""
    status, rows = conn.list()
    out = []
    if status != "OK":
        return out
    for row in rows or []:
        if isinstance(row, tuple):  # literal continuation - name in second part
            row = row[0] + row[1]
        m = LIST_RE.search(row)
        if not m:
            continue
        flags = {f.decode() for f in m.group("flags").split()}
        name = m.group("name").strip()
        if name.startswith(b'"') and name.endswith(b'"'):
            name = name[1:-1]
        out.append((name.decode("utf-8", errors="replace"), flags))
    return out


def scannable_folders(conn) -> list:
    keep = []
    for name, flags in list_folders(conn):
        if flags & SKIP_FOLDER_FLAGS:
            continue
        root = name.split("/")[0].strip().lower()
        if root in SKIP_FOLDER_NAMES:
            continue
        keep.append(name)
    return keep


def uid_move(conn, folder: str, uid: str, target: str) -> bool:
    """MOVE with COPY+STORE+EXPUNGE fallback. Folder must be selected."""
    try:
        status, _ = conn.uid("MOVE", uid, f'"{target}"')
        if status == "OK":
            return True
    except imaplib.IMAP4.error:
        pass
    try:
        status, _ = conn.uid("COPY", uid, f'"{target}"')
        if status != "OK":
            return False
        conn.uid("STORE", uid, "+FLAGS", "(\\Deleted)")
        conn.expunge()
        return True
    except Exception:
        return False


# ─── scoring ─────────────────────────────────────────────────────────────────

def build_sent_whitelist(conn) -> set:
    """Addresses the user has written to = ham senders."""
    addrs = set()
    for name, flags in list_folders(conn):
        if "\\Sent" not in flags and name.split("/")[0].strip().lower() not in ("sent", "sent items"):
            continue
        try:
            status, _ = conn.select(f'"{name}"', readonly=True)
            if status != "OK":
                continue
            status, data = conn.uid("SEARCH", None, "ALL")
            if status != "OK" or not data or not data[0]:
                continue
            uids = data[0].split()
            for i in range(0, len(uids), 500):
                chunk = b",".join(uids[i:i + 500])
                status, rows = conn.uid(
                    "FETCH", chunk,
                    "(BODY.PEEK[HEADER.FIELDS (TO CC)])")
                if status != "OK":
                    continue
                for row in rows or []:
                    if not isinstance(row, tuple):
                        continue
                    hdr = email.message_from_bytes(row[1])
                    for field in ("To", "Cc"):
                        for _, a in email.utils.getaddresses([hdr.get(field, "")]):
                            a = a.lower().strip()
                            if a and "@" in a:
                                addrs.add(a)
        except Exception as e:
            print(f"  [whitelist] {name}: {e}")
    return addrs


def heuristic_score(h: dict, whitelist: set) -> tuple:
    """Return (score 0-100, reasons)."""
    reasons = []
    from_addr = h["from_addr"]
    subject = h["subject"].lower()
    dom = domain_of(from_addr)

    if from_addr in whitelist:
        return 0, ["sender in whitelist"]
    if dom in OWN_DOMAINS:
        return 0, ["own domain"]

    s = 0
    if re.match(r"^\s*(re|vs|sv|aw|fw|fwd|vl):", subject):
        s -= 25
        reasons.append("reply/forward thread")

    hits = [w for w in SUBJECT_SPAM_WORDS if w in subject]
    if hits:
        pts = min(20 * len(hits), 45)
        s += pts
        reasons.append(f"spam words: {', '.join(hits[:4])} (+{pts})")

    mk = [w for w in MARKETING_WORDS if w in subject]
    if mk:
        s += 18
        reasons.append(f"marketing words: {', '.join(mk[:3])} (+18)")

    if h.get("list_unsubscribe"):
        s += 32
        reasons.append("List-Unsubscribe (+32)")
    if h.get("precedence") in ("bulk", "junk", "list"):
        s += 15
        reasons.append(f"Precedence: {h['precedence']} (+15)")

    local_part = from_addr.split("@")[0] if "@" in from_addr else ""
    if local_part in ("noreply", "no-reply", "newsletter", "news", "marketing",
                      "offers", "info", "mailer", "notifications"):
        s += 10
        reasons.append(f"bulk sender {local_part}@ (+10)")

    if any(dom.endswith(t) for t in SPAM_TLDS):
        s += 28
        reasons.append(f"spammy TLD .{dom.rsplit('.', 1)[-1]} (+28)")

    subj_raw = h["subject"]
    letters = [c for c in subj_raw if c.isalpha()]
    if len(letters) >= 8 and sum(c.isupper() for c in letters) / len(letters) > 0.7:
        s += 12
        reasons.append("ALL CAPS subject (+12)")
    if subj_raw.count("!") + subj_raw.count("?") >= 3:
        s += 10
        reasons.append("excessive punctuation (+10)")

    local = from_addr.split("@")[0] if "@" in from_addr else ""
    if len(local) >= 14 and sum(c.isdigit() for c in local) >= 4:
        s += 12
        reasons.append("random-looking sender (+12)")

    disp = h["from_disp"].lower()
    m = re.search(r"[\w.+-]+@[\w.-]+", disp)
    if m and m.group(0) != from_addr:
        s += 18
        reasons.append("display-name address mismatch (+18)")

    if h.get("x_spam") and ("yes" in h["x_spam"].lower()):
        s += 45
        reasons.append("X-Spam flagged (+45)")

    if not from_addr:
        s += 20
        reasons.append("missing sender address (+20)")

    return max(0, min(100, s)), reasons


def llm_score(h: dict) -> int | None:
    """Ask local Gemma for a 0-100 spam rating. None on failure."""
    prompt = (
        "Rate how likely this email is spam/junk on a 0-100 scale "
        "(100 = certainly spam, 0 = certainly legitimate personal/business mail). "
        "The recipient is a Finnish IT consultant/entrepreneur; mail may be in "
        "Finnish, English, German or Estonian. Marketing newsletters count as "
        "spam (>70). Reply with ONLY the number.\n\n"
        f"From: {h['from_disp']} <{h['from_addr']}>\n"
        f"Subject: {h['subject']}\n"
        f"Date: {h['date']}\n"
    )
    body = json.dumps({
        "model": "gemma",
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 8,
        "temperature": 0,
    }).encode("utf-8")
    try:
        req = urllib.request.Request(
            GEMMA_URL, data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.loads(r.read().decode("utf-8"))
        txt = data["choices"][0]["message"]["content"]
        m = re.search(r"\d{1,3}", txt)
        if m:
            return max(0, min(100, int(m.group(0))))
    except Exception:
        return None
    return None


# ─── scan ────────────────────────────────────────────────────────────────────

def parse_headers(raw: bytes) -> dict:
    msg = email.message_from_bytes(raw)
    from_disp, from_addr = email.utils.parseaddr(decode_hdr(msg.get("From", "")))
    date_hdr = msg.get("Date", "")
    try:
        dt = email.utils.parsedate_to_datetime(date_hdr)
        date_iso = dt.astimezone(timezone.utc).strftime("%Y-%m-%d")
    except Exception:
        date_iso = ""
    return {
        "from_disp": from_disp or "",
        "from_addr": (from_addr or "").lower(),
        "subject": decode_hdr(msg.get("Subject", "")).strip() or "(no subject)",
        "date": date_iso,
        "msgid": msg.get("Message-ID", ""),
        "list_unsubscribe": msg.get("List-Unsubscribe", ""),
        "precedence": (msg.get("Precedence", "") or "").lower().strip(),
        "x_spam": msg.get("X-Spam-Flag", "") or msg.get("X-Spam-Status", ""),
    }


def scan_account(account: str, use_llm: bool, auto_th: int, low_th: int,
                 review: dict, seen: dict, whitelist_extra: set):
    print(f"=== {account} ({ACCOUNTS[account]['user']}) ===")
    conn = imap_login(account)
    print("  building whitelist from Sent...")
    wl = build_sent_whitelist(conn) | whitelist_extra
    print(f"  whitelist: {len(wl)} addresses")

    stats = {"scanned": 0, "auto": 0, "review": 0, "ham": 0}
    acc_seen = seen.setdefault(account, {})

    for folder in scannable_folders(conn):
        try:
            status, data = conn.select(f'"{folder}"', readonly=False)
            if status != "OK":
                continue
            status, uv = conn.response("UIDVALIDITY")
            uidvalidity = (uv[0] or b"0").decode() if uv else "0"
            status, data = conn.uid("SEARCH", None, "ALL")
            if status != "OK" or not data or not data[0]:
                continue
            uids = [u.decode() for u in data[0].split()]
        except Exception as e:
            print(f"  [{folder}] select/search failed: {e}")
            continue

        fkey = f"{folder}|{uidvalidity}"
        done = set(acc_seen.get(fkey, []))
        todo = [u for u in uids if u not in done]
        if not todo:
            continue
        print(f"  [{folder}] {len(todo)} new / {len(uids)} total")

        for i in range(0, len(todo), 200):
            chunk = todo[i:i + 200]
            try:
                status, rows = conn.uid(
                    "FETCH", ",".join(chunk),
                    "(UID BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE MESSAGE-ID "
                    "LIST-UNSUBSCRIBE PRECEDENCE X-SPAM-FLAG X-SPAM-STATUS)])")
                if status != "OK":
                    continue
            except Exception as e:
                print(f"  [{folder}] fetch failed: {e}")
                break

            for row in rows or []:
                if not isinstance(row, tuple):
                    continue
                mu = re.search(rb"UID (\d+)", row[0])
                if not mu:
                    continue
                uid = mu.group(1).decode()
                h = parse_headers(row[1])
                score, reasons = heuristic_score(h, wl)
                stats["scanned"] += 1

                if use_llm and 25 <= score <= 92:
                    ls = llm_score(h)
                    if ls is not None:
                        score = round(0.4 * score + 0.6 * ls)
                        reasons.append(f"gemma: {ls}")

                item_id = f"{account}|{folder}|{uidvalidity}|{uid}"
                if score >= auto_th:
                    if uid_move(conn, folder, uid, SPAM_FOLDER):
                        stats["auto"] += 1
                        log_action({"action": "auto_spam", "id": item_id,
                                    "from": h["from_addr"], "subject": h["subject"],
                                    "date": h["date"], "msgid": h["msgid"],
                                    "score": score, "reasons": reasons})
                    else:
                        print(f"    move failed uid {uid} in {folder}")
                elif score >= low_th:
                    stats["review"] += 1
                    review["items"][item_id] = {
                        "id": item_id, "account": account, "folder": folder,
                        "uid": uid, "uidvalidity": uidvalidity,
                        "date": h["date"], "month": h["date"][:7],
                        "from": h["from_disp"] or h["from_addr"],
                        "from_addr": h["from_addr"],
                        "subject": h["subject"], "score": score,
                        "reasons": reasons,
                    }
                else:
                    stats["ham"] += 1

                done.add(uid)

            acc_seen[fkey] = sorted(done, key=int)
            save_json(SEEN_FILE, seen)
            save_json(REVIEW_FILE, review)

    try:
        conn.logout()
    except Exception:
        pass
    print(f"  done: {stats}")
    return stats


def cmd_scan(args):
    accounts = list(ACCOUNTS) if args.account == "all" else [args.account]
    review = load_json(REVIEW_FILE, {"items": {}})
    review.setdefault("items", {})
    seen = load_json(SEEN_FILE, {})
    wl_extra = set(load_json(WHITELIST_FILE, []))
    total = {}
    for acc in accounts:
        total[acc] = scan_account(acc, args.llm, args.auto_threshold,
                                  args.review_threshold, review, seen, wl_extra)
    review["generated"] = now_iso()
    save_json(REVIEW_FILE, review)
    print(json.dumps(total, indent=1))
    print(f"review list: {len(review['items'])} items -> serve with: "
          f"python3 scripts/spam_cleaner.py serve")


# ─── serve ───────────────────────────────────────────────────────────────────

HTML_PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>Spam review</title>
<style>
 body{font-family:system-ui,sans-serif;margin:0;background:#111;color:#ddd}
 header{padding:10px 16px;background:#1b1b1b;display:flex;gap:10px;align-items:center;
        flex-wrap:wrap;position:sticky;top:0;border-bottom:1px solid #333}
 h1{font-size:16px;margin:0 12px 0 0}
 select,input,button{background:#222;color:#ddd;border:1px solid #444;border-radius:5px;
        padding:5px 9px;font-size:13px}
 button{cursor:pointer}
 #tabs{display:flex;gap:2px;margin-right:8px}
 .tab{padding:6px 14px;border:1px solid #444;border-bottom:none;border-radius:8px 8px 0 0;
      cursor:pointer;background:#191919;color:#999;font-size:13px}
 .tab.active{background:#2a3a4a;color:#fff;border-color:#4a6a8a}
 .tab .n{color:#8ac;margin-left:5px;font-size:11px}
 button.danger{background:#5a1d1d;border-color:#7a2b2b}
 button.warn{background:#5a4a1d;border-color:#7a662b}
 button.ok{background:#1d4a2a;border-color:#2b6a3d}
 table{border-collapse:collapse;width:100%;font-size:13px}
 th,td{padding:5px 8px;border-bottom:1px solid #262626;text-align:left;vertical-align:top}
 th{position:sticky;top:52px;background:#181818;cursor:pointer;user-select:none}
 tr:hover{background:#191d22}
 .score{font-weight:600;text-align:right}
 .s-high{color:#ff7b6b}.s-mid{color:#ffc66b}
 .sub{color:#9aa}.reason{color:#778;font-size:11px}
 #count{color:#8ac}
</style></head><body>
<header>
 <h1>Spam review</h1>
 <nav id="tabs"></nav>
 <span id="count"></span>
 <select id="fMonth"><option value="">all months</option></select>
 <input id="fFrom" type="date" title="from date">
 <input id="fTo" type="date" title="to date">
 <input id="fText" placeholder="filter text..." size="18">
 <button onclick="selVisible(true)">Select all</button>
 <button onclick="selVisible(false)">Clear</button>
 <button class="danger" onclick="act('delete')">Delete</button>
 <button class="warn" onclick="act('spam')">Move to Spam</button>
 <button class="ok" onclick="act('keep')">Keep + whitelist</button>
 <button onclick="act('drop')">Remove from list</button>
</header>
<table id="tbl"><thead><tr>
 <th></th><th data-k="score">Score</th><th data-k="date">Date</th>
 <th data-k="account">Acct</th><th data-k="folder">Folder</th>
 <th data-k="from_addr">From</th><th data-k="subject">Subject</th>
</tr></thead><tbody></tbody></table>
<script>
let items=[],sortK='score',sortD=-1,accounts=[],activeAcc='';
async function load(){
  accounts=await (await fetch('/api/accounts')).json();
  items=await (await fetch('/api/list')).json();
  const acc=new Set(accounts),mon=new Set();
  items.forEach(i=>{acc.add(i.account);if(i.month)mon.add(i.month)});
  accounts=[...acc].sort();
  fill('fMonth',[...mon].sort().reverse());
  renderTabs();render();
}
function renderTabs(){
  const nav=document.getElementById('tabs');nav.innerHTML='';
  const counts={};items.forEach(i=>counts[i.account]=(counts[i.account]||0)+1);
  const mk=(label,val,n)=>{
    const t=document.createElement('div');
    t.className='tab'+((activeAcc===val)?' active':'');
    t.innerHTML=esc(label)+'<span class="n">'+n+'</span>';
    t.onclick=()=>{activeAcc=val;renderTabs();render();};
    nav.appendChild(t);
  };
  mk('All','',items.length);
  accounts.forEach(a=>mk(a,a,counts[a]||0));
}
function fill(id,vals){
  const s=document.getElementById(id),cur=s.value;
  while(s.options.length>1)s.remove(1);
  vals.forEach(v=>{const o=document.createElement('option');o.value=o.textContent=v;s.add(o)});
  s.value=cur;
}
function visible(){
  const a=activeAcc,m=fMonth.value,f=fFrom.value,t=fTo.value,q=fText.value.toLowerCase();
  return items.filter(i=>
    (!a||i.account===a)&&(!m||i.month===m)&&
    (!f||i.date>=f)&&(!t||i.date<=t)&&
    (!q||(i.from_addr+' '+i.from+' '+i.subject).toLowerCase().includes(q)));
}
function render(){
  const v=visible().sort((x,y)=>(x[sortK]<y[sortK]?-1:x[sortK]>y[sortK]?1:0)*sortD);
  const tb=document.querySelector('#tbl tbody');tb.innerHTML='';
  v.forEach(i=>{
    const tr=document.createElement('tr');
    tr.innerHTML=`<td><input type="checkbox" data-id="${i.id}"></td>
     <td class="score ${i.score>=70?'s-high':'s-mid'}">${i.score}</td>
     <td>${i.date||''}</td><td>${i.account}</td><td>${i.folder}</td>
     <td>${esc(i.from_addr||i.from)}</td>
     <td>${esc(i.subject)}<div class="reason">${esc((i.reasons||[]).join(' · '))}</div></td>`;
    tb.appendChild(tr);
  });
  count.textContent=v.length+' shown / '+items.length+' total';
}
function esc(s){return (s||'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
function selVisible(on){document.querySelectorAll('#tbl tbody input').forEach(c=>c.checked=on)}
async function act(action){
  const ids=[...document.querySelectorAll('#tbl tbody input:checked')].map(c=>c.dataset.id);
  if(!ids.length)return alert('nothing selected');
  if(action==='delete'&&!confirm('Move '+ids.length+' message(s) to Trash?'))return;
  const r=await (await fetch('/api/action',{method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action,ids})})).json();
  if(r.errors&&r.errors.length)alert('Errors:\\n'+r.errors.join('\\n'));
  load();
}
['fMonth','fFrom','fTo'].forEach(id=>document.getElementById(id).onchange=render);
fText.oninput=render;
document.querySelectorAll('th[data-k]').forEach(th=>th.onclick=()=>{
  const k=th.dataset.k;sortD=(sortK===k)?-sortD:(k==='score'?-1:1);sortK=k;render();});
load();
</script></body></html>"""


class ReviewServer(BaseHTTPRequestHandler):
    conns = {}  # account -> imap connection

    def log_message(self, fmt, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/" or self.path.startswith("/index"):
            self._send(200, HTML_PAGE, "text/html; charset=utf-8")
        elif self.path == "/api/list":
            review = load_json(REVIEW_FILE, {"items": {}})
            self._send(200, json.dumps(list(review.get("items", {}).values())))
        elif self.path == "/api/accounts":
            self._send(200, json.dumps(sorted(ACCOUNTS)))
        else:
            self._send(404, '{"error":"not found"}')

    def _conn(self, account):
        c = self.conns.get(account)
        if c is not None:
            try:
                c.noop()
                return c
            except Exception:
                pass
        c = imap_login(account)
        self.conns[account] = c
        return c

    def do_POST(self):
        if self.path != "/api/action":
            self._send(404, '{"error":"not found"}')
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            req = json.loads(self.rfile.read(length))
            action = req["action"]
            ids = req["ids"]
            assert action in ("delete", "spam", "keep", "drop")
        except Exception as e:
            self._send(400, json.dumps({"error": str(e)}))
            return

        review = load_json(REVIEW_FILE, {"items": {}})
        whitelist = set(load_json(WHITELIST_FILE, []))
        errors, done = [], 0

        for item_id in ids:
            item = review["items"].get(item_id)
            if not item:
                continue
            ok = True
            if action in ("delete", "spam"):
                target = TRASH_FOLDER if action == "delete" else SPAM_FOLDER
                try:
                    c = self._conn(item["account"])
                    status, _ = c.select(f'"{item["folder"]}"', readonly=False)
                    if status != "OK":
                        raise RuntimeError(f"select {item['folder']} failed")
                    st, uv = c.response("UIDVALIDITY")
                    uidvalidity = (uv[0] or b"0").decode() if uv else "0"
                    if uidvalidity != item["uidvalidity"]:
                        raise RuntimeError("UIDVALIDITY changed - rescan needed")
                    ok = uid_move(c, item["folder"], item["uid"], target)
                    if not ok:
                        raise RuntimeError("move failed")
                except Exception as e:
                    ok = False
                    errors.append(f"{item['from_addr']} / {item['subject'][:40]}: {e}")
            elif action == "keep" and item.get("from_addr"):
                whitelist.add(item["from_addr"])

            if ok:
                done += 1
                review["items"].pop(item_id, None)
                log_action({"action": action, "id": item_id,
                            "from": item.get("from_addr"), "subject": item.get("subject"),
                            "date": item.get("date"), "score": item.get("score")})

        save_json(REVIEW_FILE, review)
        save_json(WHITELIST_FILE, sorted(whitelist))
        self._send(200, json.dumps({"done": done, "errors": errors}))


def cmd_serve(args):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), ReviewServer)
    print(f"Spam review UI: http://localhost:{args.port}/  (Ctrl-C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


# ─── main ────────────────────────────────────────────────────────────────────

def main():
    p = argparse.ArgumentParser(description="Titan mailbox spam cleanup")
    sub = p.add_subparsers(dest="cmd", required=True)

    ps = sub.add_parser("scan", help="score mail, auto-move sure spam, build review list")
    ps.add_argument("--account", choices=[*ACCOUNTS, "all"], default="all")
    ps.add_argument("--llm", action="store_true", help="refine 40-90 band with local Gemma")
    ps.add_argument("--auto-threshold", type=int, default=85)
    ps.add_argument("--review-threshold", type=int, default=50)
    ps.set_defaults(fn=cmd_scan)

    pv = sub.add_parser("serve", help="review UI")
    pv.add_argument("--port", type=int, default=7910)
    pv.set_defaults(fn=cmd_serve)

    args = p.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
