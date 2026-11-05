# skills/raamat_receipt_capture.py
#
# The half of the Raamat receipt pipeline that skills/raamat.py doesn't cover:
# turning an inbound photo into a NEW receipt draft in Raamat. skills/raamat.py
# only lists/approves/rejects drafts that already exist; this module is what
# actually creates one.
#
# Flow: services/telegram_gateway.py's _handle_photo() already downloads the
# photo and base64-encodes it (for its own generic "describe this image" reply).
# When the caption/message looks like a receipt, it also calls
# try_capture_receipt(image_b64, ...) here, which:
#   1. Sends the image to the local llama.cpp vision server with a dedicated
#      structured-extraction prompt (JSON: vendor/date/total/currency/tax),
#      NOT the generic "describe what you see" prompt used elsewhere.
#   2. Parses the JSON and POSTs it to Raamat's POST /api/receipt-drafts
#      (X-Receipt-Ingest-Key header — a different, narrower-scoped secret
#      than RAAMAT_AUTOMATION_KEY, which is for approve/reject only).
#   3. Returns a human-readable confirmation string on success, or None if
#      this doesn't look like a receipt / extraction failed / the post
#      failed — telegram_gateway falls back to its normal generic-photo
#      handling in that case, so this never breaks existing behavior.
#
# Required env vars (jarvis-os's root .env):
#   RAAMAT_API_URL              same var skills/raamat.py uses
#   RAAMAT_TENANT_ID             same var skills/raamat.py uses
#   RAAMAT_RECEIPT_INGEST_KEY    must match Raamat's RECEIPT_INGEST_API_KEY

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from typing import Any, Dict, Optional

_JSON_BLOCK_RE = re.compile(r"\{.*\}", re.DOTALL)


def _vision_extract(image_b64: str) -> Optional[Dict[str, Any]]:
    """Ask the local Gemma vision model for structured receipt fields.
    Returns None if the model is unreachable or didn't return usable JSON."""
    llama = os.environ.get("LLAMA_CPP_HOST", "http://127.0.0.1:8091").rstrip("/")
    prompt = (
        "This image is a purchase receipt or invoice. Extract these fields and "
        "respond with ONLY a JSON object, no other text, no markdown fences:\n"
        '{"vendor": string or null, "date": "YYYY-MM-DD" or null, '
        '"total": number or null, "currency": 3-letter code (default EUR), '
        '"tax_amount": number or null, "tax_rate_percent": number or null}\n'
        "If a field isn't visible or legible, use null for it. Do not guess."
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
        print(f"[RAAMAT_RECEIPT] vision extraction failed: {e}", flush=True)
        return None

    match = _JSON_BLOCK_RE.search(content)
    if not match:
        print(f"[RAAMAT_RECEIPT] vision response had no JSON block: {content[:200]!r}", flush=True)
        return None
    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError as e:
        print(f"[RAAMAT_RECEIPT] vision JSON parse failed: {e} — {content[:200]!r}", flush=True)
        return None


def _post_receipt_draft(fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    api_url = os.environ.get("RAAMAT_API_URL", "").rstrip("/")
    tenant_id = os.environ.get("RAAMAT_TENANT_ID", "")
    key = os.environ.get("RAAMAT_RECEIPT_INGEST_KEY", "")
    if not api_url or not tenant_id or not key:
        print("[RAAMAT_RECEIPT] RAAMAT_API_URL / RAAMAT_TENANT_ID / RAAMAT_RECEIPT_INGEST_KEY not fully set", flush=True)
        return None

    body: Dict[str, Any] = {
        "tenantId": tenant_id,
        "sourceChannel": "telegram",
        "extractedCurrency": fields.get("currency") or "EUR",
    }
    if fields.get("vendor"):
        body["extractedVendor"] = str(fields["vendor"])
    if fields.get("date"):
        body["extractedDate"] = str(fields["date"])
    if fields.get("total") is not None:
        body["extractedTotal"] = str(fields["total"])
    if fields.get("tax_amount") is not None:
        body["extractedTaxAmount"] = str(fields["tax_amount"])
    if fields.get("tax_rate_percent") is not None:
        body["extractedTaxRatePercent"] = str(fields["tax_rate_percent"])
    body["extractedRaw"] = fields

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
        print(f"[RAAMAT_RECEIPT] POST /api/receipt-drafts -> {e.code}: {detail}", flush=True)
        return None
    except Exception as e:
        print(f"[RAAMAT_RECEIPT] POST /api/receipt-drafts failed: {e}", flush=True)
        return None


# Keywords that trigger receipt capture, kept deliberately simple — English/
# Estonian/Finnish since Raamat is EE-first but Sami also works in FI. Add to
# this list rather than trying to route on/off the image content itself.
_RECEIPT_KEYWORDS = ("receipt", "kviitung", "kuitti", "raamat", "poro-it", "poro it")


def looks_like_receipt_request(user_text: str) -> bool:
    lowered = (user_text or "").lower()
    return any(kw in lowered for kw in _RECEIPT_KEYWORDS)


def try_capture_receipt(image_b64: str, user_text: str = "") -> Optional[str]:
    """Attempt to log an inbound photo as a Raamat receipt draft.
    Returns a confirmation string on success, or None if this wasn't
    attempted / extraction failed / posting failed — callers should fall
    back to their normal photo handling in that case."""
    if not looks_like_receipt_request(user_text):
        return None

    fields = _vision_extract(image_b64)
    if not fields or fields.get("total") is None:
        print(f"[RAAMAT_RECEIPT] extraction produced no usable total: {fields}", flush=True)
        return None

    result = _post_receipt_draft(fields)
    if not result:
        return None

    vendor = fields.get("vendor") or "unknown vendor"
    total = fields.get("total")
    currency = fields.get("currency") or "EUR"
    return (
        f"🧾 Receipt logged in Raamat: {vendor}, {total} {currency}. "
        f"Pending your review at {os.environ.get('RAAMAT_API_URL', '').rstrip('/')}/receipts"
    )
