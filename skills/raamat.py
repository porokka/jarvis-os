# skills/raamat.py
#
# Bridge between Raamat (the accounting platform, e:/coding/raamat) and
# JARVIS's existing propose-and-approve Telegram flow (scripts/action_queue.py).
#
# Flow:
#   1. n8n POSTs a new receipt draft to Raamat's /api/receipt-drafts (existing
#      Gemma-vision pipeline — see Raamat's README).
#   2. n8n (or another trigger) calls notify_pending_receipt() here, which
#      sends a Telegram message via action_queue.propose(). If Gemma already
#      suggested an expense account AND a default cash/bank account is
#      configured, the message gets one-tap Approve/Deny buttons; otherwise
#      it's a plain notice pointing at Raamat's /receipts review page, since
#      guessing both ledger accounts wrong is worse than making a human pick.
#   3. Sami taps Approve in Telegram -> action_queue.resolve() -> plan_runner
#      executes this skill's raamat_approve_receipt() tool, which calls
#      Raamat's PATCH /api/receipt-drafts/{id} with the automation key.
#
# Required env vars (add to jarvis-os's root .env):
#   RAAMAT_API_URL              e.g. https://raamat.vercel.app (or localhost in dev)
#   RAAMAT_AUTOMATION_KEY       must match Raamat's AUTOMATION_API_KEY
#   RAAMAT_TENANT_ID            Poro-IT's organizations.id (from db:seed output)
#   RAAMAT_DEFAULT_CASH_ACCOUNT_ID   optional — chart-of-accounts id for the
#                                    default credit-side account on auto-approve

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any, Dict, Optional


def _api_url() -> str:
    url = os.environ.get("RAAMAT_API_URL", "").rstrip("/")
    if not url:
        raise RuntimeError("RAAMAT_API_URL not set")
    return url


def _tenant_id(explicit: str = "") -> str:
    tenant_id = explicit or os.environ.get("RAAMAT_TENANT_ID", "")
    if not tenant_id:
        raise RuntimeError("tenant_id not provided and RAAMAT_TENANT_ID not set")
    return tenant_id


def _request(method: str, path: str, params: Optional[Dict[str, str]] = None, body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    key = os.environ.get("RAAMAT_AUTOMATION_KEY", "")
    if not key:
        raise RuntimeError("RAAMAT_AUTOMATION_KEY not set")

    url = _api_url() + path
    if params:
        import urllib.parse
        url += "?" + urllib.parse.urlencode(params)

    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Content-Type": "application/json",
            "X-Automation-Key": key,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Raamat API {method} {path} -> {e.code}: {detail}") from e


# ---------------------------------------------------------------------
# Tool functions (called directly by the user, or by plan_runner after a
# Telegram Approve tap resolves an action_queue proposal)
# ---------------------------------------------------------------------

def raamat_list_pending_receipts(tenant_id: str = "") -> dict:
    """List receipts awaiting review in Raamat."""
    result = _request("GET", "/api/receipt-drafts", params={"tenantId": _tenant_id(tenant_id)})
    return {"ok": True, "receipts": result.get("data", [])}


def raamat_approve_receipt(
    receipt_id: str,
    debit_account_id: str,
    credit_account_id: str,
    vat_account_id: str = "",
    party_id: str = "",
    tenant_id: str = "",
) -> dict:
    """Approve a pending receipt draft — posts a balanced journal entry in Raamat."""
    body: Dict[str, Any] = {
        "action": "approve",
        "debitAccountId": debit_account_id,
        "creditAccountId": credit_account_id,
    }
    if vat_account_id:
        body["vatAccountId"] = vat_account_id
    if party_id:
        body["partyId"] = party_id

    result = _request(
        "PATCH", f"/api/receipt-drafts/{receipt_id}",
        params={"tenantId": _tenant_id(tenant_id)}, body=body,
    )
    return {"ok": True, "result": result.get("data")}


def raamat_reject_receipt(receipt_id: str, tenant_id: str = "") -> dict:
    """Reject a pending receipt draft — nothing gets posted to the ledger."""
    result = _request(
        "PATCH", f"/api/receipt-drafts/{receipt_id}",
        params={"tenantId": _tenant_id(tenant_id)}, body={"action": "reject"},
    )
    return {"ok": True, "result": result.get("data")}


# ---------------------------------------------------------------------
# Trigger: called by n8n right after it POSTs a new receipt draft to Raamat.
# Not itself a "tool" the LLM calls — invoke directly, e.g. from an n8n
# "Execute Command" node: `python -c "from skills.raamat import notify_pending_receipt; ..."`
# ---------------------------------------------------------------------

def _telegram_message(chat_id: str, text: str) -> None:
    token = os.environ.get("JARVIS_TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        return
    import sys
    import time
    import urllib.parse
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from services.telegram_gateway import TelegramGateway
    try:
        for i, piece in enumerate(TelegramGateway._split_for_telegram(text) or [""]):
            if i:
                time.sleep(0.3)
            payload = urllib.parse.urlencode({"chat_id": chat_id, "text": piece}).encode()
            urllib.request.urlopen(urllib.request.Request(
                f"https://api.telegram.org/bot{token}/sendMessage",
                data=payload,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            ), timeout=15)
    except Exception as e:
        print(f"[RAAMAT] telegram notify failed: {e}", flush=True)


def notify_pending_receipt(receipt: dict, tenant_id: str = "") -> dict:
    """
    Notify Sami in Telegram about a new receipt draft. One-tap Approve/Deny
    (via action_queue) only when Gemma suggested an expense account AND a
    default cash/bank account is configured — otherwise a plain message
    pointing at Raamat's /receipts page, since guessing the wrong ledger
    account is worse than asking a human to pick.
    """
    tenant_id = _tenant_id(tenant_id)
    vendor = receipt.get("extractedVendor") or "Unknown vendor"
    total = receipt.get("extractedTotal") or "?"
    currency = receipt.get("extractedCurrency") or "EUR"
    date = receipt.get("extractedDate") or "?"
    receipt_id = receipt["id"]

    suggested_account = receipt.get("suggestedAccountId")
    default_cash_account = os.environ.get("RAAMAT_DEFAULT_CASH_ACCOUNT_ID", "")
    has_tax = float(receipt.get("extractedTaxAmount") or 0) > 0

    description = f"Receipt: {vendor}, {total} {currency} ({date})"

    if suggested_account and default_cash_account and not has_tax:
        from scripts.action_queue import propose  # local import: keep this module import-safe standalone
        return propose(
            description=description,
            skill="raamat",
            tool="raamat_approve_receipt",
            args={
                "receipt_id": receipt_id,
                "tenant_id": tenant_id,
                "debit_account_id": suggested_account,
                "credit_account_id": default_cash_account,
            },
            cls="notify",
        )

    # No safe one-tap default (has VAT to split, or nothing suggested) —
    # plain notice, human picks accounts in the Raamat UI.
    api_url = os.environ.get("RAAMAT_API_URL", "").rstrip("/")
    chat_id = os.environ.get("JARVIS_TELEGRAM_NOTIFY_CHAT_ID", "") or next(
        iter(c.strip() for c in os.environ.get("JARVIS_TELEGRAM_ALLOWED_CHAT_IDS", "").split(",") if c.strip()), "")
    text = f"🧾 New receipt awaiting review: {description}\nReview at {api_url}/receipts"
    if chat_id:
        _telegram_message(chat_id, text)
    return {"ok": True, "status": "plain_notice", "receipt_id": receipt_id}


SKILL_NAME = "raamat"
SKILL_DESCRIPTION = "Bridge to Raamat (accounting platform) — approve/reject receipt drafts via Telegram"
SKILL_VERSION = "1.0.0"
SKILL_AUTHOR = "Sami Porokka"
SKILL_CATEGORY = "accounting"
SKILL_TAGS = ["accounting", "raamat", "receipts", "invoices", "telegram"]
SKILL_REQUIREMENTS = []
SKILL_CAPABILITIES = ["list_pending_receipts", "approve_receipt", "reject_receipt"]

SKILL_META = {
    "name": SKILL_NAME,
    "description": SKILL_DESCRIPTION,
    "version": SKILL_VERSION,
    "author": SKILL_AUTHOR,
    "category": SKILL_CATEGORY,
    "tags": SKILL_TAGS,
    "requirements": SKILL_REQUIREMENTS,
    "capabilities": SKILL_CAPABILITIES,
    "writes_files": False,
    "reads_files": False,
    "network_access": True,
    "entrypoint": "raamat_list_pending_receipts",
    "route": "tools",
    "intent_aliases": [
        "pending receipts",
        "raamat receipts",
        "approve receipt",
        "reject receipt",
    ],
    "keywords": ["raamat", "receipt", "receipts", "accounting", "invoice", "ledger"],
    "direct_match": ["pending receipts", "raamat pending receipts"],
}

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "raamat_list_pending_receipts",
            "description": "List receipts awaiting review in Raamat.",
            "parameters": {
                "type": "object",
                "properties": {
                    "tenant_id": {"type": "string", "description": "Raamat tenant/org id. Defaults to RAAMAT_TENANT_ID."},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "raamat_approve_receipt",
            "description": "Approve a pending Raamat receipt draft, posting a balanced journal entry.",
            "parameters": {
                "type": "object",
                "properties": {
                    "receipt_id": {"type": "string", "description": "Receipt draft id."},
                    "debit_account_id": {"type": "string", "description": "Expense account id."},
                    "credit_account_id": {"type": "string", "description": "Bank/cash/payable account id."},
                    "vat_account_id": {"type": "string", "description": "Input VAT account id, required if the draft has tax."},
                    "party_id": {"type": "string", "description": "Optional vendor party id."},
                    "tenant_id": {"type": "string", "description": "Raamat tenant/org id. Defaults to RAAMAT_TENANT_ID."},
                },
                "required": ["receipt_id", "debit_account_id", "credit_account_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "raamat_reject_receipt",
            "description": "Reject a pending Raamat receipt draft.",
            "parameters": {
                "type": "object",
                "properties": {
                    "receipt_id": {"type": "string", "description": "Receipt draft id."},
                    "tenant_id": {"type": "string", "description": "Raamat tenant/org id. Defaults to RAAMAT_TENANT_ID."},
                },
                "required": ["receipt_id"],
                "additionalProperties": False,
            },
        },
    },
]

TOOL_MAP = {
    "raamat_list_pending_receipts": raamat_list_pending_receipts,
    "raamat_approve_receipt": raamat_approve_receipt,
    "raamat_reject_receipt": raamat_reject_receipt,
    # Not in TOOLS[] (not LLM chat-selectable) — dispatch_task() reads TOOL_MAP
    # directly regardless, so this is reachable via a queued task. That's the
    # trigger path n8n workflows use: POST /api/events with a "task" field
    # queues into jarvis:tasks, which plan_runner executes via this entry.
    "raamat_notify_pending_receipt": notify_pending_receipt,
}

KEYWORDS = {
    "raamat_list_pending_receipts": ["raamat", "pending receipts", "receipts to review"],
    "raamat_approve_receipt": ["approve receipt", "post receipt"],
    "raamat_reject_receipt": ["reject receipt", "decline receipt"],
}
