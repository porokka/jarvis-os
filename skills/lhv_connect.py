# skills/lhv_connect.py
#
# Thin client for the LHV Connect integration — the actual mTLS + ISO 20022
# XML work happens on api.poro-it.com (see relay app.py), not here. LHV
# whitelists that box's IP specifically (212.147.237.234); calls from
# jarvis-os's home network time out at the TCP level before TLS is even
# attempted, confirmed live 2026-08-13. This module just calls the relay's
# bearer-authenticated /lhv/* endpoints and returns the parsed JSON.
#
# Env (jarvis-os/.env):
#   RELAY_BASE_URL       — default https://api.poro-it.com (shared with
#                           the Duffel webhook pull / task_loop.py)
#   RELAY_SHARED_SECRET   — same bearer token as the Duffel /events pull
#   RAAMAT_API_URL, RAAMAT_TENANT_ID     — shared with skills/raamat.py
#   RAAMAT_BANK_FEED_KEY                  — shared with skills/raamat_reconcile.py's
#                                            ingest path (X-Bank-Feed-Key)

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any, Dict, List


def _relay_url() -> str:
    return os.environ.get("RELAY_BASE_URL", "https://api.poro-it.com").rstrip("/")


def _relay_secret() -> str:
    secret = os.environ.get("RELAY_SHARED_SECRET", "").strip()
    if not secret:
        raise RuntimeError("RELAY_SHARED_SECRET not set")
    return secret


def _relay_post(path: str, body: Dict[str, Any] | None = None, timeout: int = 75) -> Dict[str, Any]:
    req = urllib.request.Request(
        f"{_relay_url()}{path}",
        data=json.dumps(body or {}).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {_relay_secret()}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Relay {path} -> {e.code}: {detail}") from e


def lhv_heartbeat() -> Dict[str, Any]:
    """Confirms the relay's mTLS connection to LHV Connect still works."""
    req = urllib.request.Request(
        f"{_relay_url()}/lhv/heartbeat",
        headers={"Authorization": f"Bearer {_relay_secret()}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return {"ok": True, "response": resp.read().decode("utf-8")}


def get_statement_transactions(iban: str, from_date: str, to_date: str) -> List[Dict[str, Any]]:
    """Full LHV request/poll/ack cycle happens on the relay; this just gets
    back the parsed transaction list (already shaped for Raamat's
    bank-transactions ingest schema — externalTransactionId, bookingDate,
    amount, currency, counterpartyName, description, rawPayload)."""
    result = _relay_post("/lhv/statement", {"iban": iban, "from_date": from_date, "to_date": to_date})
    return result.get("transactions", [])


def ingest_statement_to_raamat(
    iban: str,
    bank_account_id: str,
    from_date: str,
    to_date: str,
    tenant_id: str = "",
) -> Dict[str, Any]:
    """Fetch a statement via the relay, POST every transaction into Raamat's
    bank-transactions ingest (dedup'd server-side on externalTransactionId)."""
    transactions = get_statement_transactions(iban, from_date, to_date)

    api_url = os.environ.get("RAAMAT_API_URL", "").rstrip("/")
    key = os.environ.get("RAAMAT_BANK_FEED_KEY", "")
    tenant_id = tenant_id or os.environ.get("RAAMAT_TENANT_ID", "")
    if not (api_url and key and tenant_id):
        raise RuntimeError("RAAMAT_API_URL / RAAMAT_BANK_FEED_KEY / RAAMAT_TENANT_ID not fully set")

    created, duplicates, failed = 0, 0, 0
    for txn in transactions:
        body = {"tenantId": tenant_id, "bankAccountId": bank_account_id, **txn}
        req = urllib.request.Request(
            f"{api_url}/api/bank-transactions",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Bank-Feed-Key": key},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                result = json.loads(resp.read().decode("utf-8"))
            if result.get("data") is None:
                duplicates += 1
            else:
                created += 1
        except urllib.error.HTTPError as e:
            print(f"[LHV_CONNECT] ingest failed for txn {txn.get('externalTransactionId')}: {e.code} {e.read()[:200]}", flush=True)
            failed += 1

    return {
        "ok": True,
        "transactions_in_statement": len(transactions),
        "created": created,
        "duplicates_skipped": duplicates,
        "failed": failed,
    }


def _list_lhv_bank_accounts(tenant_id: str = "") -> List[Dict[str, Any]]:
    """Active Raamat bank_accounts with provider='lhv' and an IBAN on file —
    reuses skills/raamat.py's automation-key client rather than duplicating
    it. Local import to keep this module's own import surface minimal."""
    from skills.raamat import _request, _tenant_id

    result = _request("GET", "/api/bank-accounts", params={"tenantId": _tenant_id(tenant_id)})
    rows = result.get("data", [])
    return [r for r in rows if r.get("provider") == "lhv" and r.get("isActive") and r.get("accountRef")]


def ingest_all_lhv_statements(from_date: str, to_date: str, tenant_id: str = "") -> Dict[str, Any]:
    """Statement-sync step for the monthly reconciliation flow — every
    active LHV bank_accounts row in Raamat gets its statement pulled and
    ingested (dedup'd server-side, so re-running with an overlapping range
    is safe). Runs before raamat_reconcile.reconcile_bank_transactions()
    picks up the resulting unmatched transactions."""
    accounts = _list_lhv_bank_accounts(tenant_id)
    results = []
    for account in accounts:
        try:
            outcome = ingest_statement_to_raamat(
                iban=account["accountRef"], bank_account_id=account["id"],
                from_date=from_date, to_date=to_date, tenant_id=tenant_id,
            )
            results.append({"bank_account_id": account["id"], "name": account.get("name"), **outcome})
        except Exception as e:
            results.append({"bank_account_id": account["id"], "name": account.get("name"), "ok": False, "error": str(e)})
    return {"ok": True, "accounts_synced": len(accounts), "results": results}


SKILL_NAME = "lhv_connect"
SKILL_DESCRIPTION = "LHV Connect bank API (via the api.poro-it.com relay) — pulls account statements and feeds them into Raamat as bank transactions."

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "lhv_connect_heartbeat",
            "description": "Check LHV Connect API connectivity (test call, no data change).",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "lhv_connect_ingest_statement",
            "description": "Fetch an LHV account statement for a date range and ingest transactions into Raamat.",
            "parameters": {
                "type": "object",
                "properties": {
                    "iban": {"type": "string", "description": "LHV account IBAN"},
                    "bank_account_id": {"type": "string", "description": "Raamat bank_accounts.id for this IBAN"},
                    "from_date": {"type": "string", "description": "YYYY-MM-DD"},
                    "to_date": {"type": "string", "description": "YYYY-MM-DD"},
                },
                "required": ["iban", "bank_account_id", "from_date", "to_date"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "lhv_connect_ingest_all_statements",
            "description": "Fetch statements for every active LHV bank account in Raamat and ingest transactions — the sync step ahead of a bank reconciliation run.",
            "parameters": {
                "type": "object",
                "properties": {
                    "from_date": {"type": "string", "description": "YYYY-MM-DD"},
                    "to_date": {"type": "string", "description": "YYYY-MM-DD"},
                },
                "required": ["from_date", "to_date"],
                "additionalProperties": False,
            },
        },
    },
]

TOOL_MAP = {
    "lhv_connect_heartbeat": lhv_heartbeat,
    "lhv_connect_ingest_statement": ingest_statement_to_raamat,
    "lhv_connect_ingest_all_statements": ingest_all_lhv_statements,
}
