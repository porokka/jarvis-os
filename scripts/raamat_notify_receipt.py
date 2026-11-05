#!/usr/bin/env python3
"""
raamat_notify_receipt.py — trigger a Telegram notification for a new Raamat
receipt draft. Meant to be called by an n8n "Execute Command" node right
after the workflow POSTs the Gemma-extracted draft to Raamat's
/api/receipt-drafts (which returns the created draft as JSON).

Usage (from jarvis-os root, so `skills` is importable):
    python scripts/raamat_notify_receipt.py --receipt-json '{"id": "...", "extractedVendor": "...", ...}'
    echo '{"id": "..."}' | python scripts/raamat_notify_receipt.py --stdin

Exits 0 and prints the action_queue/telegram result as JSON on success;
exits 1 with an error message on failure (so the n8n node can flag it).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from skills.raamat import notify_pending_receipt  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--receipt-json", help="The receipt draft JSON (Raamat's POST /api/receipt-drafts response `data`)")
    ap.add_argument("--stdin", action="store_true", help="Read the receipt JSON from stdin instead")
    ap.add_argument("--tenant-id", default="", help="Override RAAMAT_TENANT_ID")
    args = ap.parse_args()

    raw = sys.stdin.read() if args.stdin else args.receipt_json
    if not raw:
        print("ERROR: provide --receipt-json or --stdin", file=sys.stderr)
        return 1

    try:
        receipt = json.loads(raw)
    except json.JSONDecodeError as e:
        print(f"ERROR: invalid JSON: {e}", file=sys.stderr)
        return 1

    try:
        result = notify_pending_receipt(receipt, tenant_id=args.tenant_id)
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
