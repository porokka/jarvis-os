# skills/accounting_missing_receipts.py

from __future__ import annotations

import base64
import os
import re
import json
import shutil
import zipfile
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional


RECEIPT_ROOT = Path(os.getenv("JARVIS_RECEIPT_ROOT", "/tmp/receipts"))
DEFAULT_WINDOW_DAYS = int(os.getenv("JARVIS_RECEIPT_SEARCH_WINDOW_DAYS", "14"))
_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".heic")

# Generic words that could plausibly appear as a company name but are also
# common enough in unrelated correspondence that a TEXT search on them alone
# is worthless — seeded from an actual OCR misread ("Current" instead of
# "AMAZON EU SARL") that matched an unrelated Interactive Brokers email.
# Vision extraction of a dense table isn't perfectly consistent between runs;
# this is the safety net for when it slips.
_TOO_GENERIC_COMPANY_NAMES = {
    "current", "total", "balance", "invoice", "receipt", "payment",
    "amount", "unknown", "account", "summary", "statement", "other",
}

# Legal-entity / geographic qualifier tokens stripped from company names
# before searching — a bank statement says "Circle K Eesti Aktsiaselts",
# a real receipt email almost never does. Word-boundary, case-insensitive.
_LEGAL_SUFFIX_TOKENS = [
    "aktsiaselts", "osaühing", "osauhing", "oü", "ou", "as", "sarl", "pbc",
    "corporation", "corp", "inc", "ltd", "limited", "gmbh", "llc", "plc",
    "eesti", "suomi", "eu",
]
_LEGAL_SUFFIX_RE = re.compile(
    r"\b(" + "|".join(_LEGAL_SUFFIX_TOKENS) + r")\b\.?", re.IGNORECASE
)


def _core_company_name(company: str) -> str:
    """'Circle K Eesti Aktsiaselts' -> 'Circle K'; 'DigiKey Corporation (DKC)'
    -> 'DigiKey'. Best-effort — search falls back to just the first word of
    this if the full cleaned name gets zero hits (see find_receipt_for_item)."""
    name = re.sub(r"\([^)]*\)", " ", company)  # parentheticals
    name = _LEGAL_SUFFIX_RE.sub(" ", name)
    name = re.sub(r"[,.]", " ", name)
    return re.sub(r"\s+", " ", name).strip() or company


@dataclass
class MissingReceipt:
    date: str
    company: str
    sum: Optional[str] = None
    currency: str = "EUR"
    source: str = ""
    status: str = "missing"
    found_files: List[str] = None
    notes: str = ""

    def __post_init__(self):
        if self.found_files is None:
            self.found_files = []


def skill_info() -> Dict[str, Any]:
    return {
        "name": "accounting_missing_receipts",
        "description": "Finds missing receipts/invoices from accounting emails, searches mailbox, saves attachments, and sends report.",
        "intent_aliases": [
            "find missing receipts",
            "accounting missing invoices",
            "search receipts for accounting",
            "send receipts to accountant",
        ],
        "args_schema": {
            "sender": "Accounting email address to read missing receipt requests from",
            "accounting_to": "Email address where report should be sent",
            "cc": "Optional CC address",
            "max_requests": "How many recent accounting request emails to process",
            "execute": "false=dry run, true=send email",
        },
    }


# ---------------------------------------------------------------------
# Main entry point called by Jarvis
# ---------------------------------------------------------------------

def exec_accounting_missing(
    sender: str,
    accounting_to: str = "",
    cc: str = "",
    max_requests: int = 1,
    execute: bool = False,
) -> dict:


    if not sender:
        return {"ok": False, "error": "Missing required arg: sender"}

    RECEIPT_ROOT.mkdir(parents=True, exist_ok=True)

    email = EmailSkillClient()

    request_emails = email.search_emails(
        from_addr=sender,
        since=(datetime.now() - timedelta(days=180)).strftime("%Y-%m-%d"),
        max_results=max_requests,
    )

    all_missing: List[MissingReceipt] = []

    for msg in request_emails:
        full = email.read_email(msg["id"])
        extracted = extract_missing_receipts_from_email(email, full)

        for item in extracted:
            find_receipt_for_item(email, item, exclude_from=sender)
            all_missing.append(item)

    report_md = create_report(all_missing)
    report_path = RECEIPT_ROOT / f"accounting_report_{datetime.now():%Y%m%d_%H%M%S}.md"
    report_path.write_text(report_md, encoding="utf-8")

    csv_path = RECEIPT_ROOT / f"accounting_report_{datetime.now():%Y%m%d_%H%M%S}.csv"
    csv_path.write_text(create_csv(all_missing), encoding="utf-8")

    found_files = [(item, f) for item in all_missing for f in item.found_files]
    zip_path: Optional[Path] = None
    if found_files:
        zip_path = RECEIPT_ROOT / f"found_receipts_{datetime.now():%Y%m%d_%H%M%S}.zip"
        used_names: set = set()
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for item, f in found_files:
                # Different line items can share a source file (one invoice
                # covering several missing charges) — a bare filename would
                # silently collide in the zip (seen in testing: zipfile warns
                # but still overwrites), so every entry gets a unique,
                # traceable name.
                safe_company = re.sub(r"[^A-Za-z0-9ÅÄÖåäö_-]+", "_", item.company).strip("_")
                arcname = f"{item.date}_{safe_company}_{Path(f).name}"
                if arcname in used_names:
                    arcname = f"{item.date}_{safe_company}_{Path(f).stem}_{len(used_names)}{Path(f).suffix}"
                used_names.add(arcname)
                zf.write(f, arcname=arcname)

    attachments = [str(report_path), str(csv_path)]
    if zip_path:
        attachments.append(str(zip_path))

    result = {
        "ok": True,
        "execute": execute,
        "items": [asdict(x) for x in all_missing],
        "report": str(report_path),
        "csv": str(csv_path),
        "zip": str(zip_path) if zip_path else None,
        "attachments": attachments,
        "missing_count": sum(1 for x in all_missing if x.status != "found"),
        "found_count": sum(1 for x in all_missing if x.status == "found"),
    }

    if execute and accounting_to:
        email.send_email(
            to=accounting_to,
            cc=cc,
            subject=f"Missing receipts report {datetime.now():%Y-%m-%d}",
            body=report_md,
            attachments=attachments,
        )
        result["sent_to"] = accounting_to

    return result


# ---------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------

def extract_missing_receipts_from_email(
    email: "EmailSkillClient", email_obj: Dict[str, Any]
) -> List[MissingReceipt]:
    text_parts = []
    body = email_obj.get("body") or email_obj.get("text") or ""
    text_parts.append(body)

    rows: List[MissingReceipt] = []
    message_id = email_obj.get("id", "")

    for att in email_obj.get("attachments", []):
        content_text = att.get("text")
        if content_text:
            text_parts.append(content_text)
            continue

        filename = (att.get("filename") or "").lower()
        if filename.endswith(_IMAGE_EXTS):
            rows.extend(_extract_missing_rows_from_image(email, message_id, att))

    # Only regex-parse the body text for date+amount rows when no image gave
    # us real rows already. Otherwise incidental date-shaped text in a normal
    # email (e.g. a signature line "Planned vacations: 20-30.08.2026") gets
    # misread as a missing-invoice row — happened in testing.
    if not rows:
        text = "\n".join(text_parts)
        rows.extend(parse_missing_rows(text, source=email_obj.get("subject", "")))

    return dedupe_missing(rows)


def _extract_missing_rows_from_image(
    email: "EmailSkillClient", message_id: str, att: Dict[str, Any]
) -> List[MissingReceipt]:
    """Downloads the image attachment and sends it to the local vision model
    to read a table of missing invoices/receipts out of it. Same vision
    pattern as skills/raamat_receipt_capture.py, but for a whole table
    instead of a single receipt."""
    tmp_dir = RECEIPT_ROOT / "_inbound_images"
    local_path = email.download_attachment(
        message_id=message_id,
        attachment_id=att.get("attachment_id"),
        filename=att.get("filename"),
        target_dir=str(tmp_dir),
    )
    if not local_path:
        return []

    try:
        image_b64 = base64.b64encode(Path(local_path).read_bytes()).decode("ascii")
    except Exception:
        return []

    rows_raw = _vision_extract_missing_table(image_b64)
    return [
        MissingReceipt(
            date=normalize_date(str(r.get("date", ""))),
            company=str(r.get("company") or "UNKNOWN").strip() or "UNKNOWN",
            sum=str(r["sum"]) if r.get("sum") is not None else None,
            currency=str(r.get("currency") or "EUR"),
            source=f"image:{Path(local_path).name}",
        )
        for r in rows_raw
        if r.get("date")
    ]


def _vision_extract_missing_table(image_b64: str) -> List[Dict[str, Any]]:
    """Ask the local vision model to read a table of missing invoices/receipts
    out of a screenshot/photo. Returns [] on any failure — a broken image
    parse should not break the rest of the accounting run."""
    import urllib.request

    llama = os.environ.get("LLAMA_CPP_HOST", "http://127.0.0.1:8091").rstrip("/")
    prompt = (
        "This image shows a list/table of missing invoices or receipts "
        "(columns like date, company/vendor, and amount). Extract every row "
        "and respond with ONLY a JSON array, no other text, no markdown fences:\n"
        '[{"date": "YYYY-MM-DD", "company": string, "sum": number or null, '
        '"currency": 3-letter code (default EUR)}]\n'
        "If a row's date is not legible, omit that row entirely rather than guessing."
    )
    payload = json.dumps({
        "model": "gemma",
        "messages": [{
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"}},
                {"type": "text", "text": prompt},
            ],
        }],
        "temperature": 0.1,
        "stream": False,
    }).encode("utf-8")

    try:
        req = urllib.request.Request(
            f"{llama}/v1/chat/completions",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=90) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = (data.get("choices") or [{}])[0].get("message", {}).get("content", "").strip()
    except Exception as e:
        print(f"[ACCOUNTING] vision table extraction failed: {e}", flush=True)
        return []

    match = re.search(r"\[.*\]", content, re.DOTALL)
    if not match:
        print(f"[ACCOUNTING] vision response had no JSON array: {content[:200]!r}", flush=True)
        return []
    try:
        parsed = json.loads(match.group(0))
        return parsed if isinstance(parsed, list) else []
    except json.JSONDecodeError as e:
        print(f"[ACCOUNTING] vision JSON parse failed: {e} — {content[:200]!r}", flush=True)
        return []


def parse_missing_rows(text: str, source: str = "") -> List[MissingReceipt]:
    """
    Handles rows like:
    2026-05-10 Verkkokauppa.com 129.90
    10.5.2026 Bolt 18,40
    Missing receipt: Telia, 2026-04-03, 59.99 EUR
    """

    rows: List[MissingReceipt] = []

    date_patterns = [
        r"(?P<date>\d{4}-\d{2}-\d{2})",
        r"(?P<date>\d{1,2}\.\d{1,2}\.\d{4})",
        r"(?P<date>\d{1,2}/\d{1,2}/\d{4})",
    ]

    amount_pattern = r"(?P<sum>\d+[,.]\d{2})"

    for line in text.splitlines():
        raw = line.strip()
        if not raw:
            continue

        date_match = None
        for pat in date_patterns:
            date_match = re.search(pat, raw)
            if date_match:
                break

        if not date_match:
            continue

        amount_match = re.search(amount_pattern, raw)
        date_norm = normalize_date(date_match.group("date"))

        # Remove date and amount from line, remaining text is likely company/hint.
        company = raw
        company = company.replace(date_match.group("date"), " ")
        if amount_match:
            company = company.replace(amount_match.group("sum"), " ")

        company = re.sub(r"\b(EUR|€|invoice|receipt|kuitti|lasku|missing|puuttuu)\b", " ", company, flags=re.I)
        company = re.sub(r"[^A-Za-zÅÄÖåäö0-9 .,&_-]+", " ", company)
        company = re.sub(r"\s+", " ", company).strip(" -,:;")

        if len(company) < 2:
            company = "UNKNOWN"

        rows.append(
            MissingReceipt(
                date=date_norm,
                company=company,
                sum=amount_match.group("sum").replace(",", ".") if amount_match else None,
                source=source,
            )
        )

    return dedupe_missing(rows)


def normalize_date(value: str) -> str:
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(value, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return value


def dedupe_missing(items: List[MissingReceipt]) -> List[MissingReceipt]:
    seen = set()
    out = []
    for x in items:
        key = (x.date, x.company.lower(), x.sum)
        if key not in seen:
            seen.add(key)
            out.append(x)
    return out


# ---------------------------------------------------------------------
# Search and save receipts
# ---------------------------------------------------------------------

# Header-independent backstop for exclude_from: pst_to_imap.py's mailbox
# import falls back to a placeholder "unknown@unknown" sender whenever the
# original From header couldn't be parsed (see scripts/pst_to_imap.py), which
# lets a corrupted-header copy of Merike's own "missing invoices" emails slip
# past a From-based exclusion. A message ABOUT missing invoices/receipts can
# never legitimately BE one, regardless of who it claims to be from.
_META_CONVERSATION_SUBJECT_RE = re.compile(
    r"(missing (invoice|receipt)|income tax from missing|puuttuv)", re.IGNORECASE
)


def _looks_like_meta_conversation(subject: str) -> bool:
    return bool(_META_CONVERSATION_SUBJECT_RE.search(subject or ""))


def find_receipt_for_item(email: "EmailSkillClient", item: MissingReceipt, exclude_from: str = "") -> None:
    try:
        dt = datetime.strptime(item.date, "%Y-%m-%d")
    except ValueError:
        item.status = "not_found"
        item.notes = f"Unparseable date '{item.date}' — couldn't search for it"
        return

    since = (dt - timedelta(days=DEFAULT_WINDOW_DAYS)).strftime("%Y-%m-%d")
    before = (dt + timedelta(days=DEFAULT_WINDOW_DAYS)).strftime("%Y-%m-%d")

    core = _core_company_name(item.company)
    first_word = core.split(" ")[0] if core else item.company
    # Full cleaned name first (more precise); if that gets zero candidates at
    # all, fall back to just its first word (broader — catches receipts sent
    # via Paytrail/PayPal etc. where only a plain merchant name like "Circle"
    # or "Telia" appears in the body, not the full "Circle K Eesti
    # Aktsiaselts" bank-statement style name).
    search_terms = [
        t for t in ([core] if core == first_word else [core, first_word])
        if t.strip().lower() not in _TOO_GENERIC_COMPANY_NAMES
    ]
    if not search_terms:
        item.status = "not_found"
        item.notes = f"Company name '{item.company}' too generic to search reliably"
        return

    for term in search_terms:
        # First pass restricted to messages with an attachment (what we
        # actually need); second pass without that restriction, on the
        # chance a matching confirmation email exists but has no downloadable
        # file. text_contains (IMAP TEXT) scans headers AND body, so this
        # also catches receipts where the merchant name is only mentioned in
        # the body (Paytrail/PayPal-style payment confirmations), not in the
        # subject or sender address.
        for has_attachment in (True, None):
            results = email.search_emails(
                text_contains=term,
                exclude_from=exclude_from,
                since=since, before=before,
                has_attachment=has_attachment,
                max_results=10,
            )
            for msg in results:
                if _looks_like_meta_conversation(msg.get("subject", "")):
                    continue
                full = email.read_email(msg["id"])
                saved = save_matching_attachments(email, full, item)

                if saved:
                    item.status = "found"
                    item.found_files.extend(saved)
                    item.notes = f"Matched: {msg.get('subject', '')} ({msg.get('date', '')})"
                    return

    item.status = "not_found"
    item.notes = "No matching attachment found"


_MAX_PLAUSIBLE_RECEIPT_ATTACHMENTS = 3


def save_matching_attachments(email: "EmailSkillClient", msg: Dict[str, Any], item: MissingReceipt) -> List[str]:
    attachments = msg.get("attachments", [])
    if not attachments:
        return []

    relevant = [
        a for a in attachments
        if (a.get("filename") or "").lower().endswith((".pdf", ".jpg", ".jpeg", ".png", ".webp", ".heic"))
    ]
    # A real single-vendor receipt email has a PDF invoice and maybe a logo —
    # not 4+ images. A message with a pile of image attachments is far more
    # likely a screenshot dump (a missing-invoices list image, a report,
    # something unrelated) than a receipt — matched in testing and would
    # have attached the wrong thing to a real accountant email.
    if len(relevant) > _MAX_PLAUSIBLE_RECEIPT_ATTACHMENTS:
        return []

    safe_company = re.sub(r"[^A-Za-z0-9ÅÄÖåäö_-]+", "_", item.company).strip("_")
    target_dir = RECEIPT_ROOT / f"{item.date}_{safe_company}"
    target_dir.mkdir(parents=True, exist_ok=True)

    saved = []

    for att in attachments:
        filename = att.get("filename", "").lower()

        if not filename.endswith((".pdf", ".jpg", ".jpeg", ".png", ".webp", ".heic")):
            continue

        local_file = email.download_attachment(
            message_id=msg["id"],
            attachment_id=att.get("attachment_id"),
            filename=att.get("filename"),
            target_dir=str(target_dir),
        )

        if local_file:
            saved.append(local_file)

    return saved


# ---------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------

def create_report(items: List[MissingReceipt]) -> str:
    lines = [
        "# Missing receipts report",
        "",
        f"Generated: {datetime.now():%Y-%m-%d %H:%M}",
        "",
        "| Date | Company | Sum | Status | Files | Notes |",
        "|---|---|---:|---|---|---|",
    ]

    for x in items:
        files = "<br>".join(Path(f).name for f in x.found_files) if x.found_files else ""
        lines.append(
            f"| {x.date} | {x.company} | {x.sum or ''} {x.currency} | {x.status} | {files} | {x.notes} |"
        )

    return "\n".join(lines)


def create_csv(items: List[MissingReceipt]) -> str:
    lines = ["date,company,sum,currency,status,files,notes"]
    for x in items:
        files = ";".join(x.found_files)
        lines.append(
            csv_escape([
                x.date,
                x.company,
                x.sum or "",
                x.currency,
                x.status,
                files,
                x.notes,
            ])
        )
    return "\n".join(lines)


def csv_escape(values: List[str]) -> str:
    out = []
    for v in values:
        v = str(v).replace('"', '""')
        out.append(f'"{v}"')
    return ",".join(out)


# ---------------------------------------------------------------------
# Adapter to the real IMAP structured functions in skills/email_skill.py
# ---------------------------------------------------------------------
class EmailSkillClient:
    def search_emails(
        self,
        from_addr: str = "",
        exclude_from: str = "",
        since: str = "",
        before: str = "",
        subject_contains: str = "",
        text_contains: str = "",
        has_attachment: Optional[bool] = None,
        max_results: int = 10,
    ) -> List[Dict[str, Any]]:
        from skills.email_skill import search_structured
        return search_structured(
            from_addr=from_addr, exclude_from=exclude_from, since=since, before=before,
            subject_contains=subject_contains, text_contains=text_contains,
            has_attachment=has_attachment, max_results=max_results,
        )

    def read_email(self, message_id: str) -> Dict[str, Any]:
        from skills.email_skill import read_structured
        return read_structured(message_id)

    def download_attachment(
        self,
        message_id: str,
        attachment_id: Optional[str],
        filename: Optional[str],
        target_dir: str,
    ) -> Optional[str]:
        from skills.email_skill import download_attachment as _download_attachment
        return _download_attachment(
            message_id=message_id,
            attachment_id=attachment_id or "",
            filename=filename or "",
            target_dir=target_dir,
        )

    def send_email(
        self,
        to: str,
        subject: str,
        body: str,
        attachments: List[str],
        cc: Optional[str] = None,
    ) -> Any:
        from skills.email_skill import send_with_attachments
        return send_with_attachments(
            to=to, subject=subject, body=body,
            attachments=attachments, cc=cc or "",
        )

SKILL_NAME = "accounting_missing_receipts"
SKILL_DESCRIPTION = "Find missing receipts and invoices from email requests, search mailbox, save attachments, and send accounting report"
SKILL_VERSION = "1.0.0"
SKILL_AUTHOR = "Sami Porokka"
SKILL_CATEGORY = "accounting"
SKILL_TAGS = ["accounting", "receipts", "invoices", "email", "ocr", "attachments", "sqlite"]
SKILL_REQUIREMENTS = ["email"]
SKILL_CAPABILITIES = [
    "read_missing_receipt_request",
    "extract_invoice_rows",
    "search_matching_receipts",
    "save_attachments",
    "create_report",
    "send_accounting_email",
]

SKILL_META = {
    "name": SKILL_NAME,
    "description": SKILL_DESCRIPTION,
    "version": SKILL_VERSION,
    "author": SKILL_AUTHOR,
    "category": SKILL_CATEGORY,
    "tags": SKILL_TAGS,
    "requirements": SKILL_REQUIREMENTS,
    "capabilities": SKILL_CAPABILITIES,
    "writes_files": True,
    "reads_files": True,
    "network_access": True,
    "entrypoint": "exec_accounting_missing",
    "route": "tools",
    "intent_aliases": [
        "missing receipts",
        "missing invoices",
        "find receipts",
        "find invoices for accounting",
        "accounting receipts",
        "send receipts to accountant",
    ],
    "keywords": [
        "accounting",
        "receipt",
        "receipts",
        "invoice",
        "invoices",
        "missing receipt",
        "missing invoice",
        "kuitti",
        "lasku",
        "bookkeeping",
        "accountant",
    ],
    "direct_match": [
        "missing receipts",
        "find missing receipts",
        "accounting missing invoices",
        "send receipts to accountant",
    ],
    "response_style": {
        "default": "structured_accounting_report",
        "avoid_raw_dump": True,
        "followup_hint": True,
    },
}

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "accounting_missing_receipts",
            "description": "Find missing receipts/invoices from accounting emails, search matching emails, save attachments, and optionally send report.",
            "parameters": {
                "type": "object",
                "properties": {
                    "sender": {
                        "type": "string",
                        "description": "Accounting sender email address to read missing receipt requests from.",
                    },
                    "accounting_to": {
                        "type": "string",
                        "description": "Recipient address for final accounting report.",
                    },
                    "cc": {
                        "type": "string",
                        "description": "Optional CC address.",
                    },
                    "max_requests": {
                        "type": "integer",
                        "description": "How many recent accounting request emails to process. Default 1.",
                    },
                    "execute": {
                        "type": "boolean",
                        "description": "False for dry run, true to send final email.",
                    },
                },
                "required": ["sender"],
                "additionalProperties": False,
            },
        },
    },
]

TOOL_MAP = {
    "accounting_missing_receipts": exec_accounting_missing,
}

KEYWORDS = {
    "accounting_missing_receipts": [
        "accounting",
        "receipt",
        "receipts",
        "invoice",
        "invoices",
        "missing receipt",
        "missing invoice",
        "kuitti",
        "lasku",
        "bookkeeping",
        "accountant",
    ],
}

SKILL_EXAMPLES = [
    {
        "command": "find missing receipts from accounting email",
        "tool": "accounting_missing_receipts",
        "args": {
            "sender": "accounting@example.com",
            "max_requests": 1,
            "execute": False,
        },
    },
    {
        "command": "send missing receipts report to accountant",
        "tool": "accounting_missing_receipts",
        "args": {
            "sender": "accounting@example.com",
            "accounting_to": "accounting@example.com",
            "max_requests": 1,
            "execute": True,
        },
    },
]