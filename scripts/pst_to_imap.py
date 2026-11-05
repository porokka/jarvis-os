#!/usr/bin/env python3
"""
PST -> IMAP Migration Script - fixed attachment version

Fixes compared to the earlier script:
  - Attachments are included even when transport_headers exists.
  - Attachment names use long_filename / filename / display_name / name fallback.
  - Attachment stream reading is safer and seeks to start when possible.
  - Duplicate delete-by-Message-ID is a real IMAPClient method.
  - Message-ID is generated when missing so reruns can delete/reinsert reliably.
  - MIME is always rebuilt as valid RFC822 with multipart/mixed when attachments exist.
  - Plain + HTML body are preserved as multipart/alternative.

Sender/completeness fixes (2026-08-24):
  - Real SMTP senders resolved from MAPI props (PidTagSenderSmtpAddress etc.)
    instead of Exchange X.500 (/O=.../CN=...) addresses or bare display names.
  - Sent/Drafts items with X.500-only senders fall back to the mailbox owner
    (--owner, defaults to --user) with the display name attached.
  - Recipients resolved via PR_SMTP_ADDRESS and split into real To/Cc/Bcc
    by PR_RECIPIENT_TYPE (previously everything landed in To).
  - Thread-Topic/Thread-Index, Importance/X-Priority, List-Id headers preserved;
    IMAP flags now include \\Answered, \\Flagged, \\Draft.
  - Synthetic Message-IDs still hash the raw PST sender chain, so re-running
    the import replaces previously imported (bad-sender) copies, not duplicates.

Dependencies:
    pip install libpff-python vobject

Usage:
    python3 pst_to_imap_fixed.py --pst file.pst --host imap.titan.email \
        --user you@domain.com --password 'pw' --dry-run

    python3 pst_to_imap_fixed.py --pst file.pst --host imap.titan.email \
        --user you@domain.com --password 'pw'
"""

import argparse
import imaplib
import re
import email
import email.utils
import email.header
import email.policy
import sys
import time
import logging
import traceback
import subprocess
import tempfile
import shutil
import mimetypes
import hashlib
from pathlib import Path
from email.message import EmailMessage
from email.utils import make_msgid

# ─── Logging ─────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("pst_migration.log", encoding="utf-8"),
    ],
)
log = logging.getLogger(__name__)

# ─── Dependencies ────────────────────────────────────────────────────────────

try:
    import pypff
except ImportError:
    log.error("pypff not found. Install with: pip install libpff-python")
    sys.exit(1)

try:
    import vobject
    HAS_VOBJECT = True
except ImportError:
    log.warning("vobject not found — contact/calendar fallback building disabled. Install with: pip install vobject")
    HAS_VOBJECT = False

# ─── Constants ───────────────────────────────────────────────────────────────

DEFAULT_SKIP_FOLDERS = {
    "sync issues", "conflicts", "local failures", "server failures",
    "personmetadata", "recipient cache", "quick step settings",
    "suggested contacts", "united states holidays", "yammer root",
    "social activity feeds", "social activity notifications",
    "files", "at", "eventcheckpoints", "conversation action settings",
    "externalcontacts", "conversation history", "notes", "journal",
    "tasks", "search root", "ipm_common_views", "itemprocsearch",
}

PST_ROOT_NAMES = {
    "top of outlook data file", "personal folders", "outlook data file", "mailbox",
}

FOLDER_MAP = {
    "inbox": "INBOX",
    "sent items": "Sent",
    "sent mail": "Sent",
    "deleted items": "Trash",
    "junk e-mail": "Junk",
    "junk email": "Junk",
    "junk": "Junk",
    "drafts": "Drafts",
    "archive": "Archive",
    "outbox": "Sent",
    "trash": "Trash",
}

CONTACT_FOLDERS = {"contacts"}
CALENDAR_FOLDERS = {"calendar"}

EMAIL_SKIP_CLASSES = {
    "ipm.contact", "ipm.distlist", "ipm.appointment",
    "ipm.task", "ipm.stickynote", "ipm.schedule",
}

# MAPI property ids (see [MS-OXPROPS])
PR_SENDER_NAME                     = 0x0C1A
PR_SENDER_EMAIL_ADDRESS            = 0x0C1F
PR_SENDER_SMTP_ADDRESS             = 0x5D01
PR_SENT_REPRESENTING_SMTP_ADDRESS  = 0x5D02
PR_SENT_REPRESENTING_EMAIL_ADDRESS = 0x0065
PR_SENT_REPRESENTING_NAME          = 0x0042
PR_RECIPIENT_SMTP_ADDRESS          = 0x39FE
PR_RECIPIENT_EMAIL_ADDRESS         = 0x3003
PR_RECIPIENT_DISPLAY_NAME          = 0x3001
PR_RECIPIENT_TYPE                  = 0x0C15   # 1=To, 2=Cc, 3=Bcc
PR_IMPORTANCE                      = 0x0017   # 0=low, 1=normal, 2=high
PR_LAST_VERB_EXECUTED              = 0x1081   # 102/103=replied, 104=forwarded
PR_FLAG_STATUS                     = 0x1090   # 2=flagged

# Sent-side folders where an unresolvable sender is the mailbox owner.
SENT_SIDE_ROOTS = {"Sent", "Drafts"}

# ─── Generic helpers ─────────────────────────────────────────────────────────

def safe_str(obj, attr, default=""):
    try:
        v = getattr(obj, attr, None)
        if v is None:
            return default
        if callable(v):
            v = v()
        if isinstance(v, bytes):
            return v.decode("utf-8", errors="replace")
        return str(v)
    except Exception:
        return default


def decode_hdr(value):
    if value is None:
        return ""
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    try:
        parts = email.header.decode_header(value)
        out = []
        for part, charset in parts:
            if isinstance(part, bytes):
                out.append(part.decode(charset or "utf-8", errors="replace"))
            else:
                out.append(part)
        return "".join(out)
    except Exception:
        return str(value)


def first_nonempty(*values):
    for v in values:
        if v is not None and str(v).strip():
            return str(v).strip()
    return ""


def get_ts(msg) -> float:
    for attr in ("client_submit_time", "delivery_time", "creation_time"):
        try:
            t = getattr(msg, attr, None)
            if t:
                return t.timestamp()
        except Exception:
            pass
    return time.time()


def get_flags(msg) -> str:
    flags = []
    try:
        f = getattr(msg, "message_flags", 0) or 0
        if isinstance(f, int):
            if f & 0x01:  # MSGFLAG_READ
                flags.append("\\Seen")
            if f & 0x08:  # MSGFLAG_UNSENT (draft)
                flags.append("\\Draft")
    except Exception:
        pass
    verb = get_record_entry_int(msg, {PR_LAST_VERB_EXECUTED})
    if verb in (102, 103):  # reply / reply-all
        flags.append("\\Answered")
    if get_record_entry_int(msg, {PR_FLAG_STATUS}) == 2:
        flags.append("\\Flagged")
    return " ".join(flags)


def imap_folder_name(pst_path: str) -> str:
    parts = pst_path.split("/")
    cleaned = []
    for p in parts:
        s = p.strip()
        if not s:
            continue
        if s.lower() in PST_ROOT_NAMES:
            continue
        if any(s.lower().startswith(r) for r in PST_ROOT_NAMES):
            continue
        cleaned.append(s)
    if not cleaned:
        return "INBOX"
    mapped = [FOLDER_MAP.get(p.lower(), p) for p in cleaned]
    return "/".join(mapped)


def should_skip(name: str, extra: set) -> bool:
    return name.strip().lower() in DEFAULT_SKIP_FOLDERS or name.strip().lower() in extra


def sanitize_filename(name: str, fallback="attachment.bin") -> str:
    name = (name or fallback).replace("\x00", "").strip()
    name = name.replace("/", "_").replace("\\", "_")
    safe = "".join(c if c.isalnum() or c in "._- ()[]" else "_" for c in name)
    safe = safe.strip(" ._")
    return safe or fallback


def detect_ext(data: bytes) -> str:
    d = data[:32]
    if d.startswith(b"%PDF"):
        return ".pdf"
    if d.startswith(b"\x89PNG"):
        return ".png"
    if d.startswith(b"\xff\xd8"):
        return ".jpg"
    if d.startswith(b"GIF87a") or d.startswith(b"GIF89a"):
        return ".gif"
    if d.startswith(b"PK"):
        return ".zip"
    if d.lstrip().upper().startswith(b"BEGIN:VCALENDAR"):
        return ".ics"
    if d.lstrip().upper().startswith(b"BEGIN:VCARD"):
        return ".vcf"
    return ".bin"

# ─── Attachment extraction helpers ───────────────────────────────────────────
def get_record_entry_string(obj, wanted_types):
    try:
        for rsi in range(obj.number_of_record_sets):
            rs = obj.get_record_set(rsi)

            for ei in range(rs.number_of_entries):
                entry = rs.get_entry(ei)

                et = getattr(entry, "entry_type", None)
                if et not in wanted_types:
                    continue

                value = getattr(entry, "data_as_string", None)
                if value:
                    return str(value)
    except Exception:
        pass

    return ""


def get_record_entry_string_ordered(obj, props) -> str:
    """Try MAPI string properties in priority order, return first non-empty."""
    for p in props:
        v = get_record_entry_string(obj, {p})
        if v and v.strip():
            return v.strip()
    return ""


def get_record_entry_int(obj, wanted_types):
    try:
        for rsi in range(obj.number_of_record_sets):
            rs = obj.get_record_set(rsi)
            for ei in range(rs.number_of_entries):
                entry = rs.get_entry(ei)
                if getattr(entry, "entry_type", None) not in wanted_types:
                    continue
                for attr in ("data_as_integer", "get_data_as_integer"):
                    try:
                        v = getattr(entry, attr, None)
                        if callable(v):
                            v = v()
                        if v is not None:
                            return int(v)
                    except Exception:
                        pass
    except Exception:
        pass
    return None


def looks_like_smtp(addr: str) -> bool:
    """True for real SMTP addresses, False for Exchange X.500 (/O=.../CN=...) or bare names."""
    a = (addr or "").strip()
    return "@" in a and not a.startswith("/") and " " not in a.split("@")[-1]

def attachment_filename(att, index: int, data: bytes = b"") -> str:

    # MAPI properties from record set
    name = get_record_entry_string(att, {
        0x3707,  # PR_ATTACH_LONG_FILENAME
        0x3704,  # PR_ATTACH_FILENAME
        0x3001,  # PR_DISPLAY_NAME
    })

    if not name:
        name = first_nonempty(
            safe_str(att, "long_filename"),
            safe_str(att, "filename"),
            safe_str(att, "display_name"),
            safe_str(att, "name"),
            f"attachment_{index}",
        )

    name = sanitize_filename(name, fallback=f"attachment_{index}")

    if not Path(name).suffix and data:
        ext = get_record_entry_string(att, {
            0x3703,  # PR_ATTACH_EXTENSION
        })

        if ext:
            name += ext
        else:
            name += detect_ext(data)

    return name

def attachment_size(att) -> int:
    for attr in ("size", "get_size"):
        try:
            v = getattr(att, attr, None)
            if callable(v):
                v = v()
            if v:
                return int(v)
        except Exception:
            pass
    return 0


def read_attachment_data(att) -> bytes:
    size = attachment_size(att)

    # pypff often needs seek(0), and some builds return empty if buffer is too large.
    try:
        if hasattr(att, "seek"):
            att.seek(0)
    except Exception:
        pass

    if size > 0:
        try:
            data = att.read_buffer(size)
            if data:
                return data
        except Exception:
            pass

    # Chunk fallback.
    try:
        if hasattr(att, "seek"):
            att.seek(0)
    except Exception:
        pass

    chunks = []
    try:
        while True:
            chunk = att.read_buffer(1024 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
    except Exception:
        pass

    return b"".join(chunks)


def iter_attachments(msg):
    """Yield (name, data_bytes) for all normal attachments on a pypff message."""
    try:
        n = msg.number_of_attachments
    except Exception:
        return

    for i in range(n):
        try:
            att = msg.get_attachment(i)
            data = read_attachment_data(att)
            name = attachment_filename(att, i, data)
            if data:
                yield name, data
            else:
                log.warning(f"    Attachment {i} had no readable data: {name}")
        except Exception as e:
            log.warning(f"    Attachment {i} failed: {e}")

# ─── Calendar/contact extraction ─────────────────────────────────────────────

def extract_ics_from_item(msg):
    for name, data in iter_attachments(msg):
        if name.lower().endswith((".ics", ".vcs")):
            return data
        if data.lstrip().upper().startswith(b"BEGIN:VCALENDAR"):
            return data

    body = safe_str(msg, "plain_text_body")
    if "BEGIN:VCALENDAR" in body:
        start = body.find("BEGIN:VCALENDAR")
        end = body.find("END:VCALENDAR", start)
        if end > 0:
            return body[start:end + len("END:VCALENDAR")].encode("utf-8")

    html = safe_str(msg, "html_body")
    if "BEGIN:VCALENDAR" in html:
        start = html.find("BEGIN:VCALENDAR")
        end = html.find("END:VCALENDAR", start)
        if end > 0:
            return html[start:end + len("END:VCALENDAR")].encode("utf-8")

    return None


def build_ics_from_item(msg):
    if not HAS_VOBJECT:
        return None
    try:
        cal = vobject.iCalendar()
        vevent = cal.add("vevent")
        subject = safe_str(msg, "subject") or safe_str(msg, "conversation_topic") or "Untitled"
        vevent.add("summary").value = subject
        for attr in ("client_submit_time", "creation_time", "delivery_time"):
            t = getattr(msg, attr, None)
            if t:
                try:
                    vevent.add("dtstart").value = t
                    break
                except Exception:
                    pass
        body = safe_str(msg, "plain_text_body") or safe_str(msg, "html_body")
        if body:
            vevent.add("description").value = body[:1000]
        sender = safe_str(msg, "sender_name")
        if sender:
            vevent.add("organizer").value = f"CN={sender}"
        return cal.serialize().encode("utf-8")
    except Exception as e:
        log.debug(f"build_ics_from_item error: {e}")
        return None


def extract_vcf_from_item(msg):
    for name, data in iter_attachments(msg):
        if name.lower().endswith((".vcf", ".vcard")):
            return data
        if data.lstrip().upper().startswith(b"BEGIN:VCARD"):
            return data
    body = safe_str(msg, "plain_text_body")
    if "BEGIN:VCARD" in body:
        start = body.find("BEGIN:VCARD")
        end = body.find("END:VCARD", start)
        if end > 0:
            return body[start:end + len("END:VCARD")].encode("utf-8")
    return None


def build_vcf_from_item(msg):
    if not HAS_VOBJECT:
        return None
    try:
        name = safe_str(msg, "subject") or safe_str(msg, "sender_name") or "Unknown"
        if not name or name == "Unknown":
            return None
        card = vobject.vCard()
        card.add("fn").value = name
        n = card.add("n")
        parts = name.strip().split()
        n.value = vobject.vcard.Name(
            family=parts[-1] if len(parts) > 1 else name,
            given=" ".join(parts[:-1]) if len(parts) > 1 else "",
        )
        return card.serialize().encode("utf-8")
    except Exception as e:
        log.debug(f"build_vcf_from_item error: {e}")
        return None

# ─── readpst fallback ────────────────────────────────────────────────────────

def try_readpst_contacts(pst_path: str, output_dir: Path) -> int:
    if not shutil.which("readpst"):
        return -1
    tmpdir = Path(tempfile.mkdtemp())
    try:
        subprocess.run(["readpst", "-S", "-o", str(tmpdir), str(pst_path)], capture_output=True, text=True, timeout=300)
        count = 0
        for vcf in tmpdir.rglob("*.vcf"):
            dest = output_dir / f"readpst_{count:04d}_{vcf.name}"
            shutil.copy(vcf, dest)
            count += 1
        return count
    except Exception as e:
        log.warning(f"readpst contacts error: {e}")
        return -1
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def try_readpst_calendar(pst_path: str, output_dir: Path) -> int:
    if not shutil.which("readpst"):
        return -1
    tmpdir = Path(tempfile.mkdtemp())
    try:
        subprocess.run(["readpst", "-S", "-o", str(tmpdir), str(pst_path)], capture_output=True, text=True, timeout=300)
        count = 0
        for ics in tmpdir.rglob("*.ics"):
            dest = output_dir / f"readpst_{count:04d}_{ics.name}"
            shutil.copy(ics, dest)
            count += 1
        return count
    except Exception as e:
        log.warning(f"readpst calendar error: {e}")
        return -1
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

# ─── IMAP client ─────────────────────────────────────────────────────────────

class IMAPClient:
    def __init__(self, host, port, user, password, ssl=True, delete_existing=True):
        self.host = host
        self.port = port
        self.user = user
        self.password = password
        self.ssl = ssl
        self.delete_existing = delete_existing
        self.conn = None
        self._folders: set[str] = set()
        # folder -> {message-id: [uid, ...]}. Titan's SEARCH HEADER Message-ID
        # always returns empty, so dedup must use a fetched index instead.
        self._msgid_index: dict = {}

    def connect(self):
        log.info(f"Connecting to {self.host}:{self.port} ({'SSL' if self.ssl else 'STARTTLS'})")
        if self.ssl:
            self.conn = imaplib.IMAP4_SSL(self.host, self.port)
        else:
            self.conn = imaplib.IMAP4(self.host, self.port)
            self.conn.starttls()
        self.conn.login(self.user, self.password)
        log.info("Logged in successfully.")
        self._refresh()

    def reconnect(self):
        """Titan kills IMAP connections after a 3h TTL ('Time to live expired,
        please reconnect') — reconnect and carry on. Message-ID index survives."""
        try:
            self.conn.shutdown()
        except Exception:
            pass
        for attempt in range(1, 6):
            try:
                log.info(f"Reconnecting (attempt {attempt})...")
                self.connect()
                return
            except Exception as e:
                log.warning(f"Reconnect failed: {e}")
                time.sleep(min(60, 5 * attempt))
        raise RuntimeError("Could not reconnect to IMAP server")

    @staticmethod
    def _is_conn_error(exc: Exception) -> bool:
        text = f"{type(exc).__name__}: {exc}".lower()
        return any(t in text for t in (
            "time to live", "eof", "socket error", "connection closed",
            "connection reset", "broken pipe", "ssl", "abort", "timed out"))

    def _refresh(self):
        status, folders = self.conn.list()
        self._folders = set()
        if status != "OK":
            return
        for f in folders or []:
            if not f:
                continue
            decoded = f.decode("utf-8", errors="replace")
            name = decoded.split('"')[-1].strip().strip('"') if '"' in decoded else decoded.rsplit(" ", 1)[-1].strip()
            if name:
                self._folders.add(name)

    def ensure_folder(self, name: str):
        if name == "INBOX" or name in self._folders:
            return
        parts = name.split("/")
        for i in range(1, len(parts) + 1):
            partial = "/".join(parts[:i])
            if partial not in self._folders and partial != "INBOX":
                try:
                    status, _ = self.conn.create(f'"{partial}"')
                    if status == "OK":
                        log.info(f"  Created folder: {partial}")
                        self._folders.add(partial)
                except imaplib.IMAP4.error as e:
                    log.warning(f"  Create folder '{partial}' failed: {e}")

    def _folder_msgid_index(self, folder: str) -> dict:
        """Fetch all Message-IDs in a folder once and index msgid -> [uids]."""
        if folder in self._msgid_index:
            return self._msgid_index[folder]
        index: dict = {}
        self._msgid_index[folder] = index
        try:
            status, _ = self.conn.select(f'"{folder}"', readonly=False)
            if status != "OK":
                return index
            status, data = self.conn.uid("SEARCH", None, "ALL")
            if status != "OK" or not data or not data[0]:
                return index
            uids = data[0].split()
            log.info(f"  Indexing {len(uids)} Message-IDs in '{folder}' for dedup...")
            for i in range(0, len(uids), 500):
                chunk = b",".join(uids[i:i + 500])
                status, rows = self.conn.uid(
                    "FETCH", chunk, "(UID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
                if status != "OK":
                    continue
                for row in rows or []:
                    if not isinstance(row, tuple):
                        continue
                    m = re.search(rb"UID (\d+)", row[0])
                    if not m:
                        continue
                    hdr = email.message_from_bytes(row[1])
                    mid = str(hdr.get("Message-ID") or "").strip()
                    if mid:
                        index.setdefault(mid, []).append(m.group(1).decode())
        except Exception as e:
            if self._is_conn_error(e):
                # partial index must not be cached as complete
                self._msgid_index.pop(folder, None)
                raise
            log.warning(f"  Message-ID index for '{folder}' failed: {e}")
        return index

    def delete_by_message_id(self, folder: str, raw: bytes):
        """Delete existing copies of this message. Titan's SEARCH HEADER
        Message-ID silently matches nothing, so use a fetched per-folder index."""
        if not self.delete_existing:
            return
        try:
            parsed = email.message_from_bytes(raw, policy=email.policy.default)
            msgid = str(parsed.get("Message-ID") or "").strip()
            if not msgid:
                return

            self.ensure_folder(folder)
            index = self._folder_msgid_index(folder)
            uids = index.pop(msgid, [])
            if not uids:
                return

            status, _ = self.conn.select(f'"{folder}"', readonly=False)
            if status != "OK":
                return
            for uid in uids:
                self.conn.uid("STORE", uid, "+FLAGS", "(\\Deleted)")
            self.conn.expunge()
            log.info(f"  Deleted {len(uids)} existing message(s) with Message-ID {msgid}")
        except Exception as e:
            if self._is_conn_error(e):
                raise  # let append()'s retry reconnect and redo this message
            log.warning(f"Delete existing message failed: {e}")

    def append(self, folder: str, raw: bytes, flags: str = "", ts=None) -> bool:
        for attempt in (1, 2):
            try:
                self.ensure_folder(folder)
                self.delete_by_message_id(folder, raw)
                imap_date = imaplib.Time2Internaldate(ts or time.time())
                flag_str = f"({flags})" if flags else "()"
                status, _ = self.conn.append(f'"{folder}"', flag_str, imap_date, raw)
                return status == "OK"
            except Exception as e:
                if attempt == 1 and self._is_conn_error(e):
                    log.warning(f"  Connection error on APPEND '{folder}' ({e}) - reconnecting")
                    self.reconnect()
                    continue
                log.error(f"  APPEND '{folder}' failed: {e}")
                return False
        return False

    def disconnect(self):
        if self.conn:
            try:
                self.conn.logout()
            except Exception:
                pass

# ─── PST -> RFC822 ───────────────────────────────────────────────────────────

def get_transport_header_map(msg):
    """Parse original transport headers only for useful fields; do not reuse raw MIME body."""
    headers = safe_str(msg, "transport_headers")
    if not headers.strip():
        return {}
    try:
        parsed = email.message_from_string(headers, policy=email.policy.default)
        return {k.lower(): str(v) for k, v in parsed.items()}
    except Exception:
        return {}


def stable_message_id(msg, subject: str, sender: str, ts: float) -> str:
    existing = ""
    h = get_transport_header_map(msg)
    if h.get("message-id"):
        return h["message-id"]

    raw_key = "|".join([
        subject or "",
        sender or "",
        str(int(ts or 0)),
        safe_str(msg, "conversation_topic"),
        safe_str(msg, "identifier"),
    ])
    digest = hashlib.sha1(raw_key.encode("utf-8", errors="replace")).hexdigest()[:24]
    return f"<pst-{digest}@pst-migration.local>"


def resolve_sender(msg, header_map: dict, default_sender: str = "") -> str:
    """
    Return a real RFC822 From value. Priority:
      1. original transport-header From (real SMTP world data)
      2. MAPI SMTP properties (PidTagSenderSmtpAddress etc.)
      3. pypff sender_email_address, but only if it is SMTP (not X.500)
      4. default_sender (mailbox owner — correct for Sent/Drafts, where
         Exchange stores only an X.500 address and no transport headers)
    A display name is attached whenever one is known.
    """
    hdr_from = decode_hdr(header_map.get("from", "")).strip()
    if hdr_from:
        name, addr = email.utils.parseaddr(hdr_from)
        if looks_like_smtp(addr):
            return email.utils.formataddr((name, addr)) if name else addr

    name = decode_hdr(first_nonempty(
        safe_str(msg, "sender_name"),
        get_record_entry_string_ordered(msg, [PR_SENDER_NAME, PR_SENT_REPRESENTING_NAME]),
    ))

    addr = ""
    for prop in (PR_SENDER_SMTP_ADDRESS, PR_SENT_REPRESENTING_SMTP_ADDRESS,
                 PR_SENDER_EMAIL_ADDRESS, PR_SENT_REPRESENTING_EMAIL_ADDRESS):
        v = get_record_entry_string(msg, {prop})
        if looks_like_smtp(v):
            addr = v.strip()
            break

    if not addr:
        v = safe_str(msg, "sender_email_address")
        if looks_like_smtp(v):
            addr = v.strip()

    if not addr and looks_like_smtp(name):
        # Some PSTs put the SMTP address in the name field.
        addr, name = name, ""

    if not addr:
        addr = default_sender or "unknown@pst-import.invalid"

    return email.utils.formataddr((name, addr)) if name and name != addr else addr


def resolve_recipient(r):
    """Return (name, smtp_addr) for a pypff recipient, preferring real SMTP over X.500."""
    name = decode_hdr(first_nonempty(
        safe_str(r, "display_name"),
        safe_str(r, "name"),
        get_record_entry_string(r, {PR_RECIPIENT_DISPLAY_NAME}),
    ))
    addr = ""
    for prop in (PR_RECIPIENT_SMTP_ADDRESS, PR_RECIPIENT_EMAIL_ADDRESS):
        v = get_record_entry_string(r, {prop})
        if looks_like_smtp(v):
            addr = v.strip()
            break
    if not addr:
        for attr in ("smtp_address", "email_address"):
            v = safe_str(r, attr)
            if looks_like_smtp(v):
                addr = v.strip()
                break
    if not addr and looks_like_smtp(name):
        addr, name = name, ""
    return name, addr


def add_recipients(m: EmailMessage, msg, header_map: dict):
    # Original transport headers are the most faithful source when present.
    if header_map.get("to") or header_map.get("cc"):
        if header_map.get("to"):
            m["To"] = header_map["to"]
        if header_map.get("cc"):
            m["Cc"] = header_map["cc"]
        if header_map.get("bcc"):
            m["Bcc"] = header_map["bcc"]
        if not m.get("To"):
            m["To"] = "undisclosed-recipients:;"
        return

    # Rebuild To/Cc/Bcc from the PST recipient table (Sent items have no headers).
    buckets = {1: [], 2: [], 3: []}  # PR_RECIPIENT_TYPE: To / Cc / Bcc
    try:
        for i in range(msg.number_of_recipients):
            r = msg.get_recipient(i)
            name, addr = resolve_recipient(r)
            if not addr and not name:
                continue
            entry = email.utils.formataddr((name, addr)) if name and addr else (addr or name)
            rtype = get_record_entry_int(r, {PR_RECIPIENT_TYPE})
            if rtype is None:
                try:
                    rtype = int(getattr(r, "type", None) or getattr(r, "recipient_type", None) or 1)
                except Exception:
                    rtype = 1
            if rtype not in (1, 2, 3):
                rtype = 1
            buckets[rtype].append(entry)
    except Exception:
        pass

    m["To"] = ", ".join(buckets[1]) if buckets[1] else "undisclosed-recipients:;"
    if buckets[2]:
        m["Cc"] = ", ".join(buckets[2])
    if buckets[3]:
        m["Bcc"] = ", ".join(buckets[3])


def msg_to_rfc822(msg, default_sender: str = "") -> bytes | None:
    """
    Build a clean RFC822 message and always attach PST attachments.

    Important: we intentionally do NOT return transport_headers + body directly,
    because that loses attachments in many pypff PST messages.
    """
    try:
        header_map = get_transport_header_map(msg)

        plain = safe_str(msg, "plain_text_body")
        html = safe_str(msg, "html_body")

        subject = decode_hdr(first_nonempty(
            header_map.get("subject"),
            safe_str(msg, "subject"),
            safe_str(msg, "conversation_topic"),
            "(no subject)",
        ))

        sender_addr = resolve_sender(msg, header_map, default_sender)

        # Hash on the RAW sender chain (as the original import did) so reruns
        # generate identical Message-IDs and replace the old badly-imported
        # copies instead of duplicating them.
        raw_sender = first_nonempty(
            header_map.get("from"),
            safe_str(msg, "sender_email_address"),
            safe_str(msg, "sender_name"),
            "unknown@unknown",
        )
        ts = get_ts(msg)
        msgid = stable_message_id(msg, subject, raw_sender, ts)

        attachments = list(iter_attachments(msg))

        m = EmailMessage(policy=email.policy.SMTP)
        m["Subject"] = subject
        m["From"] = sender_addr
        add_recipients(m, msg, header_map)
        m["Date"] = header_map.get("date") or email.utils.formatdate(ts, usegmt=True)
        m["Message-ID"] = msgid

        # Threading / provenance headers worth preserving from the original mail.
        for hdr in ("references", "in-reply-to", "reply-to", "thread-topic",
                    "thread-index", "importance", "x-priority", "sender",
                    "list-id", "list-unsubscribe"):
            if header_map.get(hdr):
                proper = "-".join(part.capitalize() for part in hdr.split("-"))
                m[proper] = header_map[hdr]

        # MAPI importance when the original headers did not carry it.
        if not m.get("Importance"):
            imp = get_record_entry_int(msg, {PR_IMPORTANCE})
            if imp == 2:
                m["Importance"] = "High"
                m["X-Priority"] = "1"
            elif imp == 0:
                m["Importance"] = "Low"
                m["X-Priority"] = "5"

        if plain and html:
            m.set_content(plain, subtype="plain", charset="utf-8")
            m.add_alternative(html, subtype="html", charset="utf-8")
        elif html:
            # Some clients prefer a plain fallback even for HTML-only Outlook mail.
            m.set_content("This message contains HTML content.", subtype="plain", charset="utf-8")
            m.add_alternative(html, subtype="html", charset="utf-8")
        else:
            m.set_content(plain or "", subtype="plain", charset="utf-8")

        for att_name, att_data in attachments:
            ctype, _ = mimetypes.guess_type(att_name)
            if ctype:
                maintype, subtype = ctype.split("/", 1)
            else:
                maintype, subtype = "application", "octet-stream"

            m.add_attachment(
                att_data,
                maintype=maintype,
                subtype=subtype,
                filename=att_name,
            )

        log.debug(f"Built MIME: subject={subject!r}, attachments={len(attachments)}, bytes={len(m.as_bytes())}")
        return m.as_bytes(policy=email.policy.SMTP)

    except Exception as e:
        log.debug(f"msg_to_rfc822 error: {e}")
        return None

# ─── Export folders ──────────────────────────────────────────────────────────

def export_calendar_folder(folder, output_dir: Path, stats: dict):
    subject = safe_str(folder, "name")
    log.info(f"  Calendar folder [{subject}]: {folder.number_of_sub_messages} items")
    for i in range(folder.number_of_sub_messages):
        try:
            msg = folder.get_sub_message(i)
            data = extract_ics_from_item(msg) or build_ics_from_item(msg)
            if data:
                subj = safe_str(msg, "subject") or safe_str(msg, "conversation_topic") or f"event_{i}"
                safe_name = sanitize_filename(subj, fallback=f"event_{i}")[:60]
                path = output_dir / f"{safe_name}_{stats['calendar']:04d}.ics"
                path.write_bytes(data)
                stats["calendar"] += 1
        except Exception as e:
            log.debug(f"  Calendar item [{i}] error: {e}")


def export_contacts_folder(folder, output_dir: Path, stats: dict):
    log.info(f"  Contacts folder: {folder.number_of_sub_messages} items")
    for i in range(folder.number_of_sub_messages):
        try:
            msg = folder.get_sub_message(i)
            data = extract_vcf_from_item(msg) or build_vcf_from_item(msg)
            if data:
                name = safe_str(msg, "subject") or f"contact_{i}"
                safe_name = sanitize_filename(name, fallback=f"contact_{i}")[:60]
                path = output_dir / f"{safe_name}_{stats['contacts']:04d}.vcf"
                path.write_bytes(data)
                stats["contacts"] += 1
        except Exception as e:
            log.debug(f"  Contact item [{i}] error: {e}")

# ─── Folder traversal ────────────────────────────────────────────────────────

def migrate_emails(folder, imap: IMAPClient | None, stats: dict, dry_run: bool,
                   extra_skips: set, contacts_dir: Path, calendar_dir: Path,
                   skip_emails: bool, skip_contacts: bool, skip_calendar: bool,
                   path_str: str = "", owner: str = ""):

    name = safe_str(folder, "name")
    current_path = f"{path_str}/{name}" if path_str else name
    name_lc = name.strip().lower()

    if name_lc in CALENDAR_FOLDERS:
        if not skip_calendar:
            export_calendar_folder(folder, calendar_dir, stats)
        try:
            for i in range(folder.number_of_sub_folders):
                sub = folder.get_sub_folder(i)
                migrate_emails(sub, imap, stats, dry_run, extra_skips, contacts_dir, calendar_dir,
                               skip_emails, skip_contacts, skip_calendar, current_path, owner)
        except Exception:
            pass
        return

    if name_lc in CONTACT_FOLDERS:
        if not skip_contacts:
            export_contacts_folder(folder, contacts_dir, stats)
        return

    if should_skip(name, extra_skips):
        log.info(f"  SKIP [{current_path}]")
        return

    target = imap_folder_name(current_path)
    # In Sent/Drafts the PST has no transport headers and the sender is stored
    # as an Exchange X.500 address — the real sender is the mailbox owner.
    default_sender = owner if target.split("/")[0] in SENT_SIDE_ROOTS else ""
    try:
        n_msg = folder.number_of_sub_messages
    except Exception:
        n_msg = 0

    if n_msg > 0 and not skip_emails:
        log.info(f"  [{current_path}] -> [{target}]  ({n_msg} items)")

    uploaded = skipped = errors = 0

    if not skip_emails:
        for i in range(n_msg):
            try:
                msg = folder.get_sub_message(i)
            except Exception as e:
                log.debug(f"  get_sub_message({i}) failed in {current_path}: {e}")
                errors += 1
                stats["errors"] += 1
                continue

            try:
                mc = safe_str(msg, "message_class").lower().strip()
                if any(mc.startswith(c) for c in EMAIL_SKIP_CLASSES):
                    skipped += 1
                    continue

                raw = msg_to_rfc822(msg, default_sender)
                if not raw:
                    errors += 1
                    stats["errors"] += 1
                    continue

                flags = get_flags(msg)
                ts = get_ts(msg)

                if dry_run:
                    # Validate parse/build only.
                    parsed = email.message_from_bytes(raw, policy=email.policy.default)
                    att_count = sum(1 for part in parsed.walk() if part.get_content_disposition() == "attachment")
                    log.debug(f"    DRY {i}: {parsed.get('Subject')} attachments={att_count}")
                    uploaded += 1
                    stats["emails"] += 1
                else:
                    if imap and imap.append(target, raw, flags, ts):
                        uploaded += 1
                        stats["emails"] += 1
                    else:
                        errors += 1
                        stats["errors"] += 1

            except Exception as e:
                log.debug(f"  item error [{current_path}][{i}]: {e}")
                errors += 1
                stats["errors"] += 1

    if n_msg > 0 and not skip_emails:
        parts = [f"uploaded {uploaded}"]
        if skipped:
            parts.append(f"skipped {skipped} non-email")
        if errors:
            parts.append(f"errors {errors}")
        log.info(f"    ↳ {', '.join(parts)}")

    try:
        for i in range(folder.number_of_sub_folders):
            sub = folder.get_sub_folder(i)
            migrate_emails(sub, imap, stats, dry_run, extra_skips, contacts_dir, calendar_dir,
                           skip_emails, skip_contacts, skip_calendar, current_path, owner)
    except Exception as e:
        log.warning(f"  sub-folder error in {current_path}: {e}")

# ─── Main ────────────────────────────────────────────────────────────────────

def main():
    p = argparse.ArgumentParser(description="Migrate PST -> IMAP with fixed attachment handling")
    p.add_argument("--pst", required=True)
    p.add_argument("--host", required=True)
    p.add_argument("--port", type=int, default=993)
    p.add_argument("--user", required=True)
    p.add_argument("--password", required=True)
    p.add_argument("--no-ssl", action="store_true")
    p.add_argument("--dry-run", action="store_true", help="Parse only, do not upload")
    p.add_argument("--contacts-dir", default="./exported_contacts")
    p.add_argument("--calendar-dir", default="./exported_calendar")
    p.add_argument("--skip-emails", action="store_true")
    p.add_argument("--skip-contacts", action="store_true")
    p.add_argument("--skip-calendar", action="store_true")
    p.add_argument("--skip-folder", action="append", default=[], metavar="NAME")
    p.add_argument("--no-delete-existing", action="store_true", help="Do not delete same Message-ID before APPEND")
    p.add_argument("--owner", default="",
                   help="Mailbox owner address used as From for Sent/Drafts items whose "
                        "sender is only an Exchange X.500 address (default: --user)")
    p.add_argument("--debug", action="store_true")
    args = p.parse_args()

    owner = args.owner or args.user

    if args.debug:
        log.setLevel(logging.DEBUG)

    pst_path = Path(args.pst)
    contacts_dir = Path(args.contacts_dir)
    calendar_dir = Path(args.calendar_dir)
    extra_skips = {s.lower() for s in args.skip_folder}

    if not pst_path.exists():
        log.error(f"PST not found: {pst_path}")
        sys.exit(1)

    contacts_dir.mkdir(parents=True, exist_ok=True)
    calendar_dir.mkdir(parents=True, exist_ok=True)

    stats = {"emails": 0, "contacts": 0, "calendar": 0, "errors": 0}

    imap = None
    if not args.dry_run and not args.skip_emails:
        imap = IMAPClient(
            args.host,
            args.port,
            args.user,
            args.password,
            ssl=not args.no_ssl,
            delete_existing=not args.no_delete_existing,
        )
        imap.connect()
    elif args.dry_run:
        log.info("DRY RUN — nothing will be uploaded.")

    log.info(f"Opening PST: {pst_path}")
    pst = pypff.file()
    pst.open(str(pst_path))

    try:
        root = pst.get_root_folder()
        log.info("Processing PST...")
        for i in range(root.number_of_sub_folders):
            folder = root.get_sub_folder(i)
            migrate_emails(
                folder,
                imap,
                stats,
                args.dry_run,
                extra_skips,
                contacts_dir,
                calendar_dir,
                args.skip_emails,
                args.skip_contacts,
                args.skip_calendar,
                owner=owner,
            )
    except Exception as e:
        log.error(f"Error: {e}")
        traceback.print_exc()
    finally:
        try:
            pst.close()
        except Exception:
            pass
        if imap:
            imap.disconnect()

    # readpst fallback for contacts/calendar if pypff got nothing
    if stats["contacts"] == 0 and not args.skip_contacts:
        log.info("No contacts via pypff — trying readpst fallback...")
        n = try_readpst_contacts(str(pst_path), contacts_dir)
        if n == -1:
            log.warning("  readpst not installed. Run: sudo apt-get install pst-utils")
        elif n == 0:
            log.warning("  readpst found no .vcf files either.")
        else:
            stats["contacts"] = n
            log.info(f"  readpst exported {n} contact(s)")

    if stats["calendar"] == 0 and not args.skip_calendar:
        log.info("No calendar events via pypff — trying readpst fallback...")
        n = try_readpst_calendar(str(pst_path), calendar_dir)
        if n == -1:
            log.warning("  readpst not installed. Run: sudo apt-get install pst-utils")
        elif n == 0:
            log.warning("  readpst found no .ics files either.")
        else:
            stats["calendar"] = n
            log.info(f"  readpst exported {n} calendar file(s)")

    log.info("=" * 55)
    log.info("DONE")
    log.info(f"  Emails   : {stats['emails']:,}")
    log.info(f"  Contacts : {stats['contacts']:,}  ->  {contacts_dir}/")
    log.info(f"  Calendar : {stats['calendar']:,}  ->  {calendar_dir}/")
    log.info(f"  Errors   : {stats['errors']:,}")
    log.info("=" * 55)

    if stats["contacts"] > 0:
        log.info("Import contacts: Titan webmail -> Contacts -> Import .vcf")
    if stats["calendar"] > 0:
        log.info("Import calendar: Titan Calendar -> Import .ics")


if __name__ == "__main__":
    main()
