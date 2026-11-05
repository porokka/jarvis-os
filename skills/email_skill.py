"""
JARVIS Skill — Email via SMTP/IMAP.

Send emails and read inbox. Supports any email provider
(Gmail, Outlook, custom SMTP).

Config: config/email.json
Gmail setup: enable "App Passwords" in Google account security.
"""

import json
import email
import email.header
import email.mime.text
import email.mime.multipart
import email.mime.base
import email.mime.application
import email.utils
import imaplib
import smtplib
import os
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from scripts.keepass_secrets import get_secret


SKILL_NAME = "email"
SKILL_DESCRIPTION = "Email — send, read inbox, search via SMTP/IMAP"

CONFIG_FILE = Path(__file__).parent.parent / "config" / "email.json"
VAULT_DIR = Path("/mnt/d/Jarvis_vault") if os.name != "nt" else Path("D:/Jarvis_vault")


def _load_config() -> dict:
    try:
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _creds(cfg: dict, caller: str) -> tuple[str, str]:
    """Resolve username/password via KeePass (credential_ref) — the only
    working credential path in this file. _read_inbox/_search_email/_read_email
    used to read raw cfg['username']/cfg['password'] keys that config/email.json
    never actually had, so they always failed with 'Email not configured' even
    once credential_ref was fixed. Unified onto _send_email's working pattern."""
    ref = cfg.get("credential_ref", "")
    if not ref:
        return "", ""
    try:
        cred = get_secret(ref, caller=caller)
        return cred.get("username", ""), cred.get("password", "")
    except Exception:
        return "", ""


def _send_email(to: str, subject: str, body: str) -> str:
    """Send an email via SMTP."""
    cfg = _load_config()
    smtp_host = cfg.get("smtp_host", "smtp.gmail.com")
    smtp_port = cfg.get("smtp_port", 587)
    username, password = _creds(cfg, "email.send")
    from_name = cfg.get("from_name", "JARVIS")

    if not username or not password:
        return "Email not configured. Add credentials to config/email.json"

    try:
        msg = email.mime.multipart.MIMEMultipart()
        msg["From"] = f"{from_name} <{username}>"
        msg["To"] = to
        msg["Subject"] = subject
        msg.attach(email.mime.text.MIMEText(body, "plain"))

        with smtplib.SMTP(smtp_host, smtp_port) as server:
            server.starttls()
            server.login(username, password)
            server.send_message(msg)

        return f"Email sent to {to}: {subject}"
    except Exception as e:
        return f"Email send error: {e}"


def _read_inbox(count: int = 10, folder: str = "INBOX") -> str:
    """Read recent emails via IMAP."""
    cfg = _load_config()
    imap_host = cfg.get("imap_host", "imap.gmail.com")
    imap_port = cfg.get("imap_port", 993)
    username = cfg.get("username", "")
    password = cfg.get("password", "")

    if not username or not password:
        return "Email not configured."

    try:
        with imaplib.IMAP4_SSL(imap_host, imap_port) as mail:
            mail.login(username, password)
            mail.select(folder)

            _, msg_nums = mail.search(None, "ALL")
            nums = msg_nums[0].split()

            if not nums:
                return "Inbox is empty."

            recent = nums[-count:]
            recent.reverse()

            lines = []
            for num in recent:
                _, data = mail.fetch(num, "(RFC822)")
                msg = email.message_from_bytes(data[0][1])

                sender = msg.get("From", "?")
                subject = msg.get("Subject", "(no subject)")
                date = msg.get("Date", "")[:20]

                if "=?" in subject:
                    decoded = email.header.decode_header(subject)
                    first = decoded[0]
                    subject = (
                        str(first[0], first[1] or "utf-8")
                        if isinstance(first[0], bytes)
                        else str(first[0])
                    )

                lines.append(f"  {date:20s} {sender[:30]:30s} {subject[:50]}")

            return f"Inbox ({len(lines)} recent):\n" + "\n".join(lines)
    except Exception as e:
        return f"Email read error: {e}"


def _search_email(query: str, count: int = 5) -> str:
    """Search emails via IMAP."""
    cfg = _load_config()
    imap_host = cfg.get("imap_host", "imap.gmail.com")
    username, password = _creds(cfg, "email.search")

    if not username or not password:
        return "Email not configured."

    try:
        with imaplib.IMAP4_SSL(imap_host) as mail:
            mail.login(username, password)
            mail.select("INBOX")

            _, msg_nums = mail.search(None, f'(OR SUBJECT "{query}" FROM "{query}")')
            nums = msg_nums[0].split()

            if not nums:
                return f"No emails matching '{query}'."

            recent = nums[-count:]
            recent.reverse()

            lines = []
            for num in recent:
                _, data = mail.fetch(num, "(RFC822)")
                msg = email.message_from_bytes(data[0][1])
                sender = msg.get("From", "?")
                subject = msg.get("Subject", "(no subject)")
                date = msg.get("Date", "")[:20]
                lines.append(f"  {date:20s} {sender[:30]:30s} {subject[:50]}")

            return f"Found {len(lines)} emails for '{query}':\n" + "\n".join(lines)
    except Exception as e:
        return f"Email search error: {e}"


def _read_email(index: int = 0) -> str:
    """Read a specific email body."""
    cfg = _load_config()
    imap_host = cfg.get("imap_host", "imap.gmail.com")
    username, password = _creds(cfg, "email.read")

    if not username or not password:
        return "Email not configured."

    try:
        with imaplib.IMAP4_SSL(imap_host) as mail:
            mail.login(username, password)
            mail.select("INBOX")

            _, msg_nums = mail.search(None, "ALL")
            nums = msg_nums[0].split()

            if not nums:
                return "Inbox is empty."

            target = nums[-(index + 1)]
            _, data = mail.fetch(target, "(RFC822)")
            msg = email.message_from_bytes(data[0][1])

            sender = msg.get("From", "?")
            subject = msg.get("Subject", "(no subject)")
            date = msg.get("Date", "")

            body = ""
            if msg.is_multipart():
                for part in msg.walk():
                    if part.get_content_type() == "text/plain":
                        payload = part.get_payload(decode=True)
                        if payload:
                            body = payload.decode("utf-8", errors="replace")
                            break
            else:
                payload = msg.get_payload(decode=True)
                if payload:
                    body = payload.decode("utf-8", errors="replace")

            return f"From: {sender}\nDate: {date}\nSubject: {subject}\n\n{body[:2000]}"
    except Exception as e:
        return f"Email read error: {e}"


# ---------------------------------------------------------------------
# Structured IMAP — real attachment handling, used by skills/accounting.py
# (accounting_missing_receipts). Everything above this point predates
# attachments entirely; these use IMAP UIDs (stable across the session,
# unlike sequence numbers) so search -> read -> download_attachment can
# each open their own connection safely.
# ---------------------------------------------------------------------

def _decode_mime_header(raw: str) -> str:
    if not raw:
        return ""
    try:
        parts = email.header.decode_header(raw)
        out = []
        for text, enc in parts:
            out.append(text.decode(enc or "utf-8", errors="replace") if isinstance(text, bytes) else text)
        return "".join(out)
    except Exception:
        return raw


def _ascii_safe(text: str) -> str:
    """imaplib's default (no-charset) SEARCH command encodes the whole
    command line as US-ASCII and raises UnicodeEncodeError on anything
    outside it (e.g. Osaühing's 'ü'). Declaring CHARSET UTF-8 is possible
    but fragile across IMAP servers; transliterating to plain ASCII sidesteps
    it entirely and rarely hurts matchability for company-name searches —
    real subject lines are at least as likely to be written without
    diacritics as with them."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).encode("ascii", "ignore").decode("ascii")


def _iter_attachment_parts(msg: "email.message.Message"):
    """Yield (index, part) for every MIME part that is a real attachment —
    has a filename and isn't the plain/html body text. Index is stable as
    long as the same raw message bytes are walked in the same order, which
    is what lets download_attachment_by_id re-fetch by (message_id, index)
    without needing to persist part objects between calls."""
    i = 0
    for part in msg.walk():
        if part.is_multipart():
            continue
        filename = part.get_filename()
        content_type = part.get_content_type()
        is_body_text = content_type in ("text/plain", "text/html") and not filename
        if filename and not is_body_text:
            yield i, part
        i += 1


def search_structured(
    from_addr: str = "",
    exclude_from: str = "",
    since: str = "",
    before: str = "",
    subject_contains: str = "",
    text_contains: str = "",
    has_attachment: Optional[bool] = None,
    folder: str = "INBOX",
    max_results: int = 10,
) -> List[Dict[str, Any]]:
    """Real IMAP SEARCH (FROM/SINCE/BEFORE/SUBJECT/TEXT criteria — not Gmail
    query syntax). since/before are 'YYYY-MM-DD'. has_attachment filters
    client-side (IMAP has no portable attachment criterion) by fetching each
    candidate, so keep max_results reasonable for wide date ranges.
    text_contains uses IMAP TEXT — headers AND body, broader than
    subject_contains alone; use it for "does this company name appear
    anywhere" rather than assuming it's in the subject line specifically.
    Returns [{id, subject, from, date, has_attachment}], newest first."""
    cfg = _load_config()
    imap_host = cfg.get("imap_host", "imap.gmail.com")
    username, password = _creds(cfg, "email.search_structured")
    if not username or not password:
        return []

    criteria: List[str] = []
    if from_addr:
        criteria += ["FROM", f'"{_ascii_safe(from_addr)}"']
    if exclude_from:
        criteria += ["NOT", "FROM", f'"{_ascii_safe(exclude_from)}"']
    if subject_contains:
        criteria += ["SUBJECT", f'"{_ascii_safe(subject_contains)}"']
    if text_contains:
        criteria += ["TEXT", f'"{_ascii_safe(text_contains)}"']
    if since:
        criteria += ["SINCE", datetime.strptime(since, "%Y-%m-%d").strftime("%d-%b-%Y")]
    if before:
        criteria += ["BEFORE", datetime.strptime(before, "%Y-%m-%d").strftime("%d-%b-%Y")]
    if not criteria:
        criteria = ["ALL"]

    try:
        with imaplib.IMAP4_SSL(imap_host) as mail:
            mail.login(username, password)
            mail.select(folder)

            typ, data = mail.uid("search", None, *criteria)
            if typ != "OK":
                return []
            uids = data[0].split()
            uids.reverse()  # newest first

            results: List[Dict[str, Any]] = []
            for uid in uids:
                if len(results) >= max_results:
                    break
                typ, msg_data = mail.uid("fetch", uid, "(RFC822)")
                if typ != "OK" or not msg_data or not msg_data[0]:
                    continue
                msg = email.message_from_bytes(msg_data[0][1])

                attachments_present = any(True for _ in _iter_attachment_parts(msg))
                if has_attachment is True and not attachments_present:
                    continue
                if has_attachment is False and attachments_present:
                    continue

                results.append({
                    "id": uid.decode() if isinstance(uid, bytes) else str(uid),
                    "subject": _decode_mime_header(msg.get("Subject", "")),
                    "from": msg.get("From", ""),
                    "date": msg.get("Date", ""),
                    "has_attachment": attachments_present,
                })

            return results
    except Exception as e:
        print(f"[EMAIL] search_structured error: {e}", flush=True)
        return []


def read_structured(message_id: str) -> Dict[str, Any]:
    """Full body + attachment listing for one message (by IMAP UID).
    attachments[].attachment_id is the index download_attachment_by_id needs."""
    cfg = _load_config()
    imap_host = cfg.get("imap_host", "imap.gmail.com")
    username, password = _creds(cfg, "email.read_structured")
    if not username or not password:
        return {}

    try:
        with imaplib.IMAP4_SSL(imap_host) as mail:
            mail.login(username, password)
            mail.select("INBOX")

            typ, msg_data = mail.uid("fetch", message_id.encode(), "(RFC822)")
            if typ != "OK" or not msg_data or not msg_data[0]:
                return {}
            msg = email.message_from_bytes(msg_data[0][1])

            body = ""
            for part in msg.walk():
                if part.get_content_type() == "text/plain" and not part.get_filename():
                    payload = part.get_payload(decode=True)
                    if payload:
                        body = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
                        break

            attachments = [
                {
                    "attachment_id": str(idx),
                    "filename": _decode_mime_header(part.get_filename() or f"attachment_{idx}"),
                    "content_type": part.get_content_type(),
                }
                for idx, part in _iter_attachment_parts(msg)
            ]

            return {
                "id": message_id,
                "subject": _decode_mime_header(msg.get("Subject", "")),
                "from": msg.get("From", ""),
                "date": msg.get("Date", ""),
                "body": body,
                "attachments": attachments,
            }
    except Exception as e:
        print(f"[EMAIL] read_structured error: {e}", flush=True)
        return {}


def download_attachment(
    message_id: str,
    attachment_id: str,
    filename: str = "",
    target_dir: str = "",
) -> Optional[str]:
    """Re-fetches the message and walks to the part at index attachment_id
    (matches read_structured's indexing — same raw bytes walked the same
    way). Saves it under target_dir and returns the local path, or None."""
    cfg = _load_config()
    imap_host = cfg.get("imap_host", "imap.gmail.com")
    username, password = _creds(cfg, "email.download_attachment")
    if not username or not password or not target_dir:
        return None

    try:
        with imaplib.IMAP4_SSL(imap_host) as mail:
            mail.login(username, password)
            mail.select("INBOX")

            typ, msg_data = mail.uid("fetch", message_id.encode(), "(RFC822)")
            if typ != "OK" or not msg_data or not msg_data[0]:
                return None
            msg = email.message_from_bytes(msg_data[0][1])

            target_idx = int(attachment_id)
            for idx, part in _iter_attachment_parts(msg):
                if idx != target_idx:
                    continue
                payload = part.get_payload(decode=True)
                if payload is None:
                    return None
                name = filename or _decode_mime_header(part.get_filename() or f"attachment_{idx}")
                Path(target_dir).mkdir(parents=True, exist_ok=True)
                out_path = Path(target_dir) / name
                out_path.write_bytes(payload)
                return str(out_path)

            return None
    except Exception as e:
        print(f"[EMAIL] download_attachment error: {e}", flush=True)
        return None


def send_with_attachments(
    to: str,
    subject: str,
    body: str,
    attachments: Optional[List[str]] = None,
    cc: str = "",
) -> str:
    """SMTP send with real file attachments and an actual Cc recipient
    (Cc header alone doesn't deliver — the address must be in sendmail's
    recipient list too, which _send_email's plain path never needed)."""
    cfg = _load_config()
    smtp_host = cfg.get("smtp_host", "smtp.gmail.com")
    smtp_port = cfg.get("smtp_port", 587)
    username, password = _creds(cfg, "email.send_with_attachments")
    from_name = cfg.get("from_name", "JARVIS")

    if not username or not password:
        return "Email not configured. Add credentials to config/email.json"

    try:
        msg = email.mime.multipart.MIMEMultipart()
        msg["From"] = f"{from_name} <{username}>"
        msg["To"] = to
        if cc:
            msg["Cc"] = cc
        msg["Subject"] = subject
        msg.attach(email.mime.text.MIMEText(body, "plain"))

        for path in (attachments or []):
            p = Path(path)
            if not p.is_file():
                print(f"[EMAIL] send_with_attachments: skipping missing file {path}", flush=True)
                continue
            part = email.mime.application.MIMEApplication(p.read_bytes())
            part.add_header("Content-Disposition", "attachment", filename=p.name)
            msg.attach(part)

        recipients = [to] + ([cc] if cc else [])
        with smtplib.SMTP(smtp_host, smtp_port) as server:
            server.starttls()
            server.login(username, password)
            server.send_message(msg, from_addr=username, to_addrs=recipients)

        return f"Email sent to {to}{' (cc ' + cc + ')' if cc else ''}: {subject}"
    except Exception as e:
        return f"Email send error: {e}"


def exec_email(action: str, to: str = "", subject: str = "", body: str = "", query: str = "") -> str:
    """Email management."""
    action = action.lower().strip()

    if action == "send":
        if not to or not subject:
            return "Specify to and subject. Example: send to@example.com 'Meeting' 'See you at 3pm'"
        return _send_email(to, subject, body or "(no body)")

    elif action in ("inbox", "recent"):
        # Redirect to what n8n's IMAP monitors already captured, rather than a
        # live IMAP fetch — instant, reliable, and covers all 3 monitored
        # mailboxes instead of just this one. See skills/recent_emails.py.
        from skills.recent_emails import get_recent_email_events, format_recent_emails
        items = get_recent_email_events(hours=24)
        return format_recent_emails(items, 24)

    elif action == "read":
        return _read_email(0)

    elif action == "search":
        if not query:
            return "Specify search query."
        return _search_email(query)

    elif action == "status":
        cfg = _load_config()
        username, _pw = _creds(cfg, "email.status")
        smtp = cfg.get("smtp_host", "not set")
        return f"Email: {username or 'not configured'}\nSMTP: {smtp}"

    else:
        return "Available actions: send, inbox, read, search, status"


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "email",
            "description": (
                "Send email, full-text search the mailbox, or read one specific message's full "
                "body — action=send/search/read. For 'any important emails' / 'check my email' / "
                "'new emails today', use the recent_emails tool instead — it's instant and covers "
                "all monitored mailboxes; action=inbox here now just redirects to it anyway."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": "Action: send, inbox, read, search, status",
                    },
                    "to": {
                        "type": "string",
                        "description": "Recipient email address",
                    },
                    "subject": {
                        "type": "string",
                        "description": "Email subject",
                    },
                    "body": {
                        "type": "string",
                        "description": "Email body text",
                    },
                    "query": {
                        "type": "string",
                        "description": "Search query for search action",
                    },
                },
                "required": ["action"],
            },
        },
    },
]

TOOL_MAP = {
    "email": exec_email,
}

KEYWORDS = {
    "email": [
        "send email",
        "compose",
        "reply",
        "search email",
        "read email",
    ],
}

# "inbox"/"check email"/"open inbox"/"show inbox" deliberately NOT listed here
# (or in direct_match below) — those now belong to skills/recent_emails.py,
# which answers from n8n's already-captured mail instead of a live IMAP fetch.
# Keeping both skills' direct_match lists claiming the same phrases is exactly
# how a request silently gets routed to the wrong (broken) tool — see the
# email_skill.py module docstring / recent_emails.py for the history.
SKILL_META = {
    "intent_aliases": [
        "send email",
        "search email",
        "read email",
        "smtp",
        "imap",
    ],
    "keywords": [
        "send email",
        "read email",
        "search email",
        "compose email",
        "reply by email",
        "smtp",
        "imap",
    ],
    "route": "reason",
    "tools": {
        "email": {
            "intent_aliases": [
                "send email",
                "search email",
                "read email",
            ],
            "keywords": [
                "send email",
                "read email",
                "search email",
                "compose email",
                "reply by email",
            ],
            "direct_match": [
                "send email",
                "search email",
                "compose email",
            ],
            "route": "reason",
        }
    },
}