# skills/raamat_reconcile.py
#
# Monthly bank reconciliation: pull Raamat's unmatched bank transactions,
# find a matching receipt in email for each (reusing every safeguard built
# for the Merike missing-receipts pipeline — sender exclusion, generic-name
# guard, meta-conversation filter, attachment-count sanity check), then:
#   - POST found receipts into Raamat as drafts (X-Receipt-Ingest-Key) for
#     one-tap Telegram approval via the existing raamat.py flow
#   - email the same report+zip to the accountant, same as the manual
#     Merike pipeline
#
# Statement sync (LHV Connect -> Raamat bank_transactions) happens first,
# via skills/lhv_connect.py's ingest_all_lhv_statements() — dedup'd
# server-side on externalTransactionId, so re-running with an overlapping
# date range is safe. Only after that does this module pull
# GET /api/bank-transactions?status=unmatched and reconcile against email.
#
# Required env vars (jarvis-os's root .env):
#   RAAMAT_API_URL, RAAMAT_TENANT_ID, RAAMAT_AUTOMATION_KEY  (already set —
#     shared with skills/raamat.py)
#   RAAMAT_RECEIPT_INGEST_KEY                                (already set —
#     shared with skills/raamat_receipt_capture.py)
#   RAAMAT_BANK_FEED_KEY                                     (already set —
#     shared with skills/lhv_connect.py's statement ingest)

from __future__ import annotations

import os
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from skills.accounting import (
    EmailSkillClient,
    MissingReceipt,
    RECEIPT_ROOT,
    create_csv,
    create_report,
    find_receipt_for_item,
)
from skills.lhv_connect import ingest_all_lhv_statements
from skills.raamat import _request, _tenant_id


def get_unmatched_transactions(tenant_id: str = "", bank_account_id: str = "") -> List[Dict[str, Any]]:
    """GET /api/bank-transactions (automation-key auth) — only status='unmatched'
    rows, per the route's own filter. Optionally narrowed to one bank account."""
    result = _request("GET", "/api/bank-transactions", params={"tenantId": _tenant_id(tenant_id)})
    rows = result.get("data", [])
    if bank_account_id:
        rows = [r for r in rows if r.get("bankAccountId") == bank_account_id]
    return rows


def _post_receipt_draft_from_transaction(item: MissingReceipt, transaction: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """POST a receipt draft using the BANK TRANSACTION's own fields (vendor/
    date/amount), not vision-guessed values — we already know these exactly,
    unlike the photo-capture pipeline this mirrors. No rawFileUrl: the actual
    matched email attachment stays local and goes out in the zip instead —
    same as raamat_receipt_capture.py, which also posts fields-only."""
    api_url = os.environ.get("RAAMAT_API_URL", "").rstrip("/")
    tenant_id = os.environ.get("RAAMAT_TENANT_ID", "")
    key = os.environ.get("RAAMAT_RECEIPT_INGEST_KEY", "")
    if not (api_url and tenant_id and key):
        return None

    import json
    import urllib.error
    import urllib.request

    body = {
        "tenantId": tenant_id,
        "sourceChannel": "email",
        "extractedVendor": item.company,
        "extractedDate": item.date,
        "extractedTotal": item.sum,
        "extractedCurrency": item.currency,
        "extractedRaw": {
            "bank_transaction_id": transaction.get("id"),
            "matched_via": item.notes,
            "found_files": [Path(f).name for f in item.found_files],
        },
    }
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        f"{api_url}/api/receipt-drafts",
        data=data,
        headers={"Content-Type": "application/json", "X-Receipt-Ingest-Key": key},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")
        print(f"[RAAMAT_RECONCILE] POST /api/receipt-drafts -> {e.code}: {detail}", flush=True)
        return None
    except Exception as e:
        print(f"[RAAMAT_RECONCILE] POST /api/receipt-drafts failed: {e}", flush=True)
        return None


def reconcile_bank_transactions(
    tenant_id: str = "",
    bank_account_id: str = "",
    accounting_to: str = "",
    cc: str = "",
    execute: bool = False,
    insert_to_raamat: bool = True,
    sync_statement: bool = True,
    statement_days: int = 35,
) -> Dict[str, Any]:
    """For every unmatched bank transaction (money OUT only — incoming
    transfers don't need a purchase receipt), search email for a matching
    receipt using the exact same matching pipeline as accounting_missing_receipts.
    Found receipts get POSTed into Raamat as drafts (if insert_to_raamat) and
    everything gets zipped + emailed to accounting_to (if execute).

    sync_statement (default True): pull fresh LHV statements for every
    active LHV bank account first (statement_days back, 35 not 30 so a
    monthly run always has a few days' overlap with the previous one —
    harmless, ingest dedupes on externalTransactionId). Set False to
    reconcile only against whatever's already unmatched in Raamat, e.g.
    when re-running after fixing an email-matching issue without wanting
    to re-hit LHV."""
    statement_sync_result: Optional[Dict[str, Any]] = None
    if sync_statement:
        to_date = datetime.now().strftime("%Y-%m-%d")
        from_date = (datetime.now() - timedelta(days=statement_days)).strftime("%Y-%m-%d")
        statement_sync_result = ingest_all_lhv_statements(from_date, to_date, tenant_id)

    transactions = get_unmatched_transactions(tenant_id, bank_account_id)
    expense_txns = [t for t in transactions if float(t.get("amount", 0)) < 0]

    email = EmailSkillClient()
    all_missing: List[MissingReceipt] = []
    inserted: List[Dict[str, Any]] = []

    for txn in expense_txns:
        company = (txn.get("counterpartyName") or txn.get("description") or "UNKNOWN").strip() or "UNKNOWN"
        item = MissingReceipt(
            date=str(txn.get("bookingDate", ""))[:10],
            company=company,
            sum=f"{abs(float(txn.get('amount', 0))):.2f}",
            currency=txn.get("currency", "EUR"),
            source=f"bank_transaction:{txn.get('id')}",
        )
        find_receipt_for_item(email, item)
        all_missing.append(item)

        if item.status == "found" and insert_to_raamat:
            posted = _post_receipt_draft_from_transaction(item, txn)
            if posted:
                inserted.append({"transaction_id": txn.get("id"), "draft": posted.get("data")})

    RECEIPT_ROOT.mkdir(parents=True, exist_ok=True)
    report_md = create_report(all_missing)
    report_path = RECEIPT_ROOT / f"reconcile_report_{datetime.now():%Y%m%d_%H%M%S}.md"
    report_path.write_text(report_md, encoding="utf-8")

    csv_path = RECEIPT_ROOT / f"reconcile_report_{datetime.now():%Y%m%d_%H%M%S}.csv"
    csv_path.write_text(create_csv(all_missing), encoding="utf-8")

    import re
    import zipfile

    found_files = [(item, f) for item in all_missing for f in item.found_files]
    zip_path: Optional[Path] = None
    if found_files:
        zip_path = RECEIPT_ROOT / f"reconcile_receipts_{datetime.now():%Y%m%d_%H%M%S}.zip"
        used_names: set = set()
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for item, f in found_files:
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
        "statement_sync": statement_sync_result,
        "transactions_checked": len(expense_txns),
        "items": [asdict(x) for x in all_missing],
        "inserted_to_raamat": inserted,
        "report": str(report_path),
        "csv": str(csv_path),
        "zip": str(zip_path) if zip_path else None,
        "attachments": attachments,
        "missing_count": sum(1 for x in all_missing if x.status != "found"),
        "found_count": sum(1 for x in all_missing if x.status == "found"),
    }

    if execute and accounting_to:
        email.send_email(
            to=accounting_to, cc=cc,
            subject=f"Monthly bank reconciliation {datetime.now():%Y-%m-%d}",
            body=report_md, attachments=attachments,
        )
        result["sent_to"] = accounting_to

    return result


SKILL_NAME = "raamat_reconcile"
SKILL_DESCRIPTION = (
    "Monthly bank reconciliation — finds unmatched Raamat bank transactions, "
    "searches email for matching receipts, inserts found ones as Raamat drafts, "
    "and emails a missing/found report to the accountant."
)

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "raamat_reconcile_bank_transactions",
            "description": (
                "Find unmatched Raamat bank transactions, search email for receipts, "
                "insert found ones as Raamat drafts, and email a report to the accountant."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "bank_account_id": {"type": "string", "description": "Limit to one Raamat bank account id, omit for all"},
                    "accounting_to": {"type": "string", "description": "Accountant email for the report"},
                    "cc": {"type": "string", "description": "Optional CC address"},
                    "execute": {"type": "boolean", "description": "False=dry run (default), true=send the email"},
                    "insert_to_raamat": {"type": "boolean", "description": "Default true — POST found receipts into Raamat as drafts"},
                    "sync_statement": {"type": "boolean", "description": "Default true — pull fresh LHV statements before reconciling"},
                    "statement_days": {"type": "integer", "description": "Default 35 — how many days back to pull statements for"},
                },
                "additionalProperties": False,
            },
        },
    },
]

TOOL_MAP = {
    "raamat_reconcile_bank_transactions": reconcile_bank_transactions,
}

KEYWORDS = {
    "raamat_reconcile_bank_transactions": [
        "reconcile", "reconciliation", "bank reconciliation", "monthly reconciliation",
        "unmatched transactions", "match bank transactions",
    ],
}
