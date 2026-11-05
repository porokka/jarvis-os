"""
JARVIS Skill — Flight search via the Duffel API (api.duffel.com).

Replaces Amadeus Self-Service (decommissioned 2026-07-17). Duffel is
self-serve, no IATA/ARC accreditation needed. Search is effectively free
for this use case: charged only past a 1,500-searches-per-confirmed-order
ratio, and JARVIS never books — so real cost stays a few cents/month at
most even polling every few hours.

Env (config in .env):
  DUFFEL_ACCESS_TOKEN — from dashboard.duffel.com (duffel_test_... or
                         duffel_live_... — test tokens return real schedule/
                         price data from a sandbox airline set, not mock data)
  RELAY_BASE_URL       — for create_links_session's redirect URLs, default
                         https://api.poro-it.com
  DUFFEL_WORKSPACE_ID  — from app.duffel.com/<id>/... URLs, for building
                         order-specific dashboard links
  TRAVELER_GIVEN_NAME / TRAVELER_FAMILY_NAME / TRAVELER_BORN_ON /
  TRAVELER_GENDER / TRAVELER_TITLE / TRAVELER_EMAIL / TRAVELER_PHONE
                       — required only for create_hold_order (real booking)

Used two ways:
  - ad-hoc: "search flights Helsinki to Bangkok on 2026-10-05"
  - by task_loop's flight_monitor action (see monitor skill)
"""

from __future__ import annotations

import json
import os
import re
import urllib.request
from typing import Any, Dict, List, Optional

SKILL_NAME = "flights"
SKILL_DESCRIPTION = (
    "Search real flight prices via the Duffel API. Use for: 'search flights X to Y', "
    "'how much is a flight to Z', 'cheapest flight to X in October'."
)

KEYWORDS = {
    "flight_search": [
        "flight", "flights", "fly", "airfare", "plane ticket", "cheap flight",
        "lento", "lennot",
    ],
}

SKILL_META = {
    "route": "tools",
}

API_BASE = "https://api.duffel.com"
API_VERSION = "v2"

# The fast classify model picks these tools via the "direct_tool" fast path
# in react_server.py's handle_live_router — unlike a real function-calling
# API, that path doesn't validate the guessed argument keys against the
# tool's JSON schema before calling straight into here, so a plausible-but-
# wrong key name silently looks like a missing argument. Found live
# 2026-08-19: classifier sent "departure_date" for a real query where a date
# WAS given, args had "depart_date": "" and the tool reported it as missing.
_ARG_ALIASES = {
    "departure_date": "depart_date",
    "departing": "depart_date",
    "date": "depart_date",
    "arrival_date": "return_date",
    "returning": "return_date",
    "from": "origin",
    "to": "destination",
}


def _normalize_flight_args(args: Dict[str, Any]) -> Dict[str, Any]:
    normalized = dict(args)
    for alias, canonical in _ARG_ALIASES.items():
        if alias in normalized and canonical not in normalized:
            normalized[canonical] = normalized.pop(alias)
    return normalized


def _token() -> str:
    token = os.environ.get("DUFFEL_ACCESS_TOKEN", "").strip()
    if not token:
        raise RuntimeError(
            "Duffel API key missing — set DUFFEL_ACCESS_TOKEN in .env "
            "(create one free at dashboard.duffel.com)."
        )
    return token


def _post(path: str, body: Dict[str, Any], timeout: int = 60) -> Dict[str, Any]:
    req = urllib.request.Request(
        f"{API_BASE}{path}",
        data=json.dumps({"data": body}).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Duffel-Version": API_VERSION,
            "Authorization": f"Bearer {_token()}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"Duffel API error {e.code}: {detail}") from e


def _slice_body(origin: str, destination: str, depart_date: str) -> Dict[str, str]:
    return {
        "origin": origin.strip().upper(),
        "destination": destination.strip().upper(),
        "departure_date": depart_date,
    }


def _parse_iso_duration(duration: str) -> str:
    """PT9H35M -> '9h35m'."""
    if not duration:
        return ""
    return duration.replace("PT", "").replace("H", "h").replace("M", "m").lower()


def _iso_duration_minutes(duration: str) -> int:
    """PT9H35M -> 575. Used for sorting by duration."""
    if not duration:
        return 0
    m = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?", duration)
    if not m:
        return 0
    hours, minutes = m.group(1), m.group(2)
    return int(hours or 0) * 60 + int(minutes or 0)


def _time_of_day(iso_datetime: str) -> str:
    """'2026-09-25T18:34:00' -> '18:34'. Local airport time, no tz math needed."""
    return iso_datetime[11:16] if iso_datetime and len(iso_datetime) >= 16 else ""


CABIN_CLASSES = {"economy", "premium_economy", "business", "first"}


def search_flights(
    origin: str,
    destination: str,
    depart_date: str,
    return_date: Optional[str] = None,
    adults: int = 1,
    max_results: int = 5,
    sort: str = "price",
    max_stops: Optional[int] = None,
    airline: Optional[str] = None,
    depart_after: Optional[str] = None,
    depart_before: Optional[str] = None,
    arrive_after: Optional[str] = None,
    arrive_before: Optional[str] = None,
    cabin_class: str = "economy",
) -> List[Dict[str, Any]]:
    """Return offers: [{price, currency, carrier, stops, duration, depart_time,
    arrive_time, ...}], filtered and sorted per the args below, truncated to
    max_results LAST (filtering/sorting before truncating — truncating the raw
    API order first would silently drop cheaper offers Duffel didn't happen to
    list first).

    sort          — "price" (default), "duration", or either prefixed with
                    "-" for descending (e.g. "-price")
    max_stops     — drop offers with more than this many stops on the outbound slice
    airline       — carrier name or IATA code substring, case-insensitive
    depart_after / depart_before / arrive_after / arrive_before
                  — "HH:MM" local time-of-day bounds on the outbound slice's
                    first departure / last arrival
    cabin_class   — "economy" (default), "premium_economy", "business", "first"
    """
    if cabin_class not in CABIN_CLASSES:
        raise ValueError(f"cabin_class must be one of {sorted(CABIN_CLASSES)}, got {cabin_class!r}")

    slices = [_slice_body(origin, destination, depart_date)]
    if return_date:
        slices.append(_slice_body(destination, origin, return_date))

    body = {
        "slices": slices,
        "passengers": [{"type": "adult"} for _ in range(max(1, int(adults)))],
        "cabin_class": cabin_class,
    }

    payload = _post("/air/offer_requests?return_offers=true", body)
    request_data = payload.get("data") or {}
    offers = request_data.get("offers", [])
    passenger_ids = [p.get("id") for p in request_data.get("passengers", []) if p.get("id")]

    parsed = []
    for offer in offers:
        first_slice = (offer.get("slices") or [{}])[0]
        segments = first_slice.get("segments", [])
        carrier_name, carrier_code = "", ""
        depart_time, arrive_time = "", ""
        if segments:
            operating = segments[0].get("operating_carrier") or {}
            carrier_name = operating.get("name", "")
            carrier_code = operating.get("iata_code", "")
            depart_time = _time_of_day(segments[0].get("departing_at", ""))
            arrive_time = _time_of_day(segments[-1].get("arriving_at", ""))

        requires_instant_payment = (offer.get("payment_requirements") or {}).get(
            "requires_instant_payment", True
        )

        parsed.append({
            "price": float(offer.get("total_amount", 0) or 0),
            "currency": offer.get("total_currency", "EUR"),
            "carrier": carrier_name or "Unknown",
            "carrier_code": carrier_code,
            "stops": max(0, len(segments) - 1),
            "duration": _parse_iso_duration(first_slice.get("duration", "")),
            "duration_minutes": _iso_duration_minutes(first_slice.get("duration", "")),
            "depart_time": depart_time,
            "arrive_time": arrive_time,
            "offer_id": offer.get("id"),
            "passenger_ids": passenger_ids,
            "expires_at": offer.get("expires_at"),
            "holdable": not requires_instant_payment,
        })

    if max_stops is not None:
        parsed = [o for o in parsed if o["stops"] <= max_stops]
    if airline:
        needle = airline.strip().lower()
        if len(needle) <= 2:
            # IATA-code-shaped input ("AY") — exact code match only. A
            # substring check here would false-positive on airline NAMES
            # that happen to contain those two letters (e.g. "ay" matches
            # "British Airways" and "Duffel Airways", not just Finnair "AY").
            parsed = [o for o in parsed if needle == o["carrier_code"].lower()]
        else:
            parsed = [
                o for o in parsed
                if needle in o["carrier"].lower() or needle == o["carrier_code"].lower()
            ]
    if depart_after:
        parsed = [o for o in parsed if o["depart_time"] and o["depart_time"] >= depart_after]
    if depart_before:
        parsed = [o for o in parsed if o["depart_time"] and o["depart_time"] <= depart_before]
    if arrive_after:
        parsed = [o for o in parsed if o["arrive_time"] and o["arrive_time"] >= arrive_after]
    if arrive_before:
        parsed = [o for o in parsed if o["arrive_time"] and o["arrive_time"] <= arrive_before]

    sort_key = sort.lstrip("-")
    reverse = sort.startswith("-")
    if sort_key == "duration":
        parsed.sort(key=lambda o: o["duration_minutes"], reverse=reverse)
    else:
        parsed.sort(key=lambda o: o["price"], reverse=reverse)

    return parsed[:max_results]


def cheapest_offer(
    origin: str,
    destination: str,
    depart_date: str,
    return_date: Optional[str] = None,
    max_stops: Optional[int] = None,
    airline: Optional[str] = None,
    cabin_class: str = "economy",
) -> Optional[Dict[str, Any]]:
    offers = search_flights(
        origin, destination, depart_date, return_date=return_date, max_results=5,
        max_stops=max_stops, airline=airline, cabin_class=cabin_class,
    )
    return offers[0] if offers else None


# Major US airports with plausible transatlantic long-haul service. Not a
# curated route map for any specific airline — deliberately broad; a search
# to an airport an airline doesn't serve just returns no offers for it, which
# find_cheapest_combo silently skips. Cheaper and more robust than trying to
# maintain an accurate per-airline route list ourselves.
DEFAULT_US_GATEWAYS = [
    "JFK", "EWR", "BOS", "IAD", "ATL", "MCO", "MIA", "TPA", "LAX", "SFO",
    "SEA", "LAS", "MSP", "DTW", "ORD", "DFW", "IAH", "DEN", "PHX",
]


def find_cheapest_combo(
    origin: str,
    depart_date: str,
    return_date: str,
    destinations: Optional[List[str]] = None,
    airline: Optional[str] = None,
    cabin_class: str = "economy",
    max_stops: Optional[int] = None,
) -> Dict[str, Any]:
    """For each candidate destination, compare a single round-trip fare
    against the outbound and return booked as two independent one-ways
    (sometimes cheaper, especially in business/first — Duffel prices each
    direction separately, a round-trip offer is not just outbound+return
    added together). Returns every viable destination's best option, sorted
    cheapest first, and separately the overall best.

    A "combo" (split one-ways) result means booking it takes TWO independent
    hold orders — Duffel books per-offer, and outbound/return here are two
    different offers, possibly two different fares/cabins even.
    """
    candidates = destinations or DEFAULT_US_GATEWAYS
    results: List[Dict[str, Any]] = []

    for dest in candidates:
        try:
            rt_offers = search_flights(
                origin, dest, depart_date, return_date=return_date,
                airline=airline, cabin_class=cabin_class, max_stops=max_stops, max_results=1,
            )
        except Exception:
            rt_offers = []
        try:
            out_offers = search_flights(
                origin, dest, depart_date,
                airline=airline, cabin_class=cabin_class, max_stops=max_stops, max_results=1,
            )
        except Exception:
            out_offers = []
        try:
            ret_offers = search_flights(
                dest, origin, return_date,
                airline=airline, cabin_class=cabin_class, max_stops=max_stops, max_results=1,
            )
        except Exception:
            ret_offers = []

        rt = rt_offers[0] if rt_offers else None
        out = out_offers[0] if out_offers else None
        ret = ret_offers[0] if ret_offers else None

        combo_price = None
        if out and ret and out["currency"] == ret["currency"]:
            combo_price = out["price"] + ret["price"]

        if rt is None and combo_price is None:
            continue  # no viable option to this destination at all with these filters

        if rt is not None and (combo_price is None or rt["price"] <= combo_price):
            results.append({
                "type": "round_trip",
                "destination": dest,
                "price": rt["price"],
                "currency": rt["currency"],
                "carrier": rt["carrier"],
                "offer": rt,
            })
        else:
            results.append({
                "type": "combo",
                "destination": dest,
                "price": combo_price,
                "currency": out["currency"],
                "carrier": f"{out['carrier']} / {ret['carrier']}",
                "outbound_offer": out,
                "return_offer": ret,
                "round_trip_price": rt["price"] if rt else None,
            })

    results.sort(key=lambda r: r["price"])
    return {
        "best": results[0] if results else None,
        "all": results,
    }


def _format_combo_results(origin: str, depart_date: str, return_date: str, result: Dict[str, Any]) -> str:
    best = result.get("best")
    if not best:
        return f"No offers found from {origin} for {depart_date}/{return_date} to any candidate destination."

    lines = [f"Cheapest options {origin} → (multiple) {depart_date}/{return_date}:"]
    for r in result["all"][:8]:
        if r["type"] == "round_trip":
            lines.append(f"  {r['destination']}: {r['price']:.0f} {r['currency']} round-trip — {r['carrier']}")
        else:
            saved = (r["round_trip_price"] - r["price"]) if r.get("round_trip_price") else None
            saved_note = f", saves {saved:.0f} {r['currency']} vs round-trip" if saved else ""
            lines.append(
                f"  {r['destination']}: {r['price']:.0f} {r['currency']} as TWO separate one-ways "
                f"({r['carrier']}){saved_note} — needs two bookings"
            )

    best_line = (
        f"\nBest: {best['destination']} at {best['price']:.0f} {best['currency']} "
        f"({'round-trip' if best['type'] == 'round_trip' else 'combo — two separate bookings'})"
    )
    return "\n".join(lines) + best_line


def exec_flight_combo_search(args: Dict[str, Any] | None = None, **kwargs: Any) -> Dict[str, Any]:
    args = _normalize_flight_args({**(args or {}), **kwargs})
    origin = str(args.get("origin", "")).strip()
    depart_date = str(args.get("depart_date", "")).strip()
    return_date = str(args.get("return_date", "")).strip()
    destinations = args.get("destinations")
    airline = str(args.get("airline", "")).strip() or None
    cabin_class = str(args.get("cabin_class", "economy")).strip() or "economy"
    max_stops = args.get("max_stops")
    notify_chat_id = str(args.get("notify_chat_id") or os.environ.get("JARVIS_TELEGRAM_CHAT_ID", "6987301428"))

    if not (origin and depart_date and return_date):
        return {
            "ok": False,
            "speech": "I need origin, depart_date and return_date (YYYY-MM-DD).",
            "error": "missing_args",
        }
    if cabin_class not in CABIN_CLASSES:
        return {"ok": False, "speech": f"cabin_class must be one of {sorted(CABIN_CLASSES)}.", "error": "bad_cabin_class"}
    if isinstance(destinations, list):
        destinations = [str(d).strip().upper() for d in destinations if str(d).strip()]
    else:
        destinations = None

    try:
        result = find_cheapest_combo(
            origin, depart_date, return_date, destinations=destinations,
            airline=airline, cabin_class=cabin_class,
            max_stops=int(max_stops) if max_stops is not None else None,
        )
    except Exception as e:
        return {"ok": False, "speech": f"Combo search failed: {e}", "error": str(e)}

    text = _format_combo_results(origin, depart_date, return_date, result)
    best = result.get("best")

    if best:
        try:
            status = _send_combo_booking_option(origin, depart_date, return_date, best, notify_chat_id, cabin_class=cabin_class)
            text += f"\n\n{status}"
        except Exception as e:
            text += f"\n\n(Couldn't send Telegram booking option: {e})"

    return {"ok": True, "speech": text, "data": result, "error": None}


def _write_pending_hold_task(task_type: str, legs: List[Dict[str, Any]]) -> str:
    """Write a disabled task carrying pending_hold (one leg per booking
    needed) so the SAME 'book:<id>' Telegram callback flow flight_monitor
    alerts use can hold it — no new callback plumbing needed, just a
    pending_hold shape services/telegram_gateway.py's _resolve_book_now
    already knows how to walk. Returns the task_id."""
    import time
    import uuid
    from pathlib import Path

    vault = Path(os.environ.get("JARVIS_VAULT", "/mnt/d/Jarvis_vault"))
    tasks_path = vault / ".jarvis" / "tasks" / "tasks.json"
    tasks_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        tasks = json.loads(tasks_path.read_text(encoding="utf-8")) if tasks_path.exists() else []
    except Exception:
        tasks = []

    task_id = f"{task_type}_{uuid.uuid4().hex[:8]}"
    tasks.append({
        "id": task_id,
        "type": task_type,
        "enabled": False,  # never picked up by task_loop's polling
        "interval_seconds": 0,
        "action": "none",
        "args": {},
        "state": {"pending_hold": {"legs": legs}},
        "created": time.strftime("%Y-%m-%d %H:%M:%S"),
        "last_run": 0,
    })
    tmp = tasks_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(tasks, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(tasks_path)
    return task_id


def _send_booking_option(
    task_type: str, legs: List[Dict[str, Any]], all_holdable: bool,
    trip: str, price_note: str, kind: str, carrier: str, chat_id: str,
) -> str:
    """Book Now button when every leg is holdable; otherwise falls back to a
    Duffel Links (hosted checkout) URL instead of silently offering nothing.
    Found live 2026-08-19: create_links_session() existed but was never
    actually called anywhere, and this whole function was combo-search-only
    — a plain flight_search result offered neither a button nor a link.
    Returns a short status string to append to the tool's speech output."""
    from pathlib import Path
    from services.telegram_gateway import TelegramGateway

    vault = Path(os.environ.get("JARVIS_VAULT", "/mnt/d/Jarvis_vault"))
    message = f"✈️ Best option: {trip}\n{price_note} — {kind} ({carrier})"

    if all_holdable and legs:
        task_id = _write_pending_hold_task(task_type, legs)
        TelegramGateway(vault).send_message_with_buttons(
            chat_id, message,
            [[{"text": "✅ Book Now", "callback_data": f"book:{task_id}"}]],
        )
        return "Sent a Book Now button to Telegram."

    url = create_links_session(reference=trip)
    if url:
        TelegramGateway(vault).send_message(chat_id, f"{message}\n\nThis fare needs manual checkout — book here: {url}")
        return "Sent a booking link to Telegram (this fare requires instant payment, no Book Now button)."

    TelegramGateway(vault).send_message(chat_id, message)
    return "Couldn't get a booking link either — sent the fare details only."


def _send_combo_booking_option(
    origin: str, depart_date: str, return_date: str, best: Dict[str, Any], chat_id: str,
    cabin_class: str = "economy",
) -> str:
    trip = f"{origin}→{best['destination']} {depart_date}/{return_date}"
    price_note = f"{best['price']:.0f} {best['currency']}"
    kind = "round-trip" if best["type"] == "round_trip" else "combo (2 separate bookings)"
    destination = best["destination"]

    if best["type"] == "round_trip":
        offer = best["offer"]
        holdable = bool(offer.get("holdable") and offer.get("offer_id") and offer.get("passenger_ids"))
        legs = [{
            "offer_id": offer.get("offer_id"), "passenger_ids": offer.get("passenger_ids"),
            "expires_at": offer.get("expires_at"), "trip": trip,
            "origin": origin, "destination": destination,
            "depart_date": depart_date, "return_date": return_date, "cabin_class": cabin_class,
        }] if holdable else []
    else:
        out, ret = best["outbound_offer"], best["return_offer"]
        holdable = bool(out.get("holdable") and ret.get("holdable"))
        legs = [
            {"offer_id": out["offer_id"], "passenger_ids": out["passenger_ids"],
             "expires_at": out.get("expires_at"),
             "trip": f"{origin}→{destination} {depart_date} (outbound)",
             "origin": origin, "destination": destination,
             "depart_date": depart_date, "return_date": None, "cabin_class": cabin_class},
            {"offer_id": ret["offer_id"], "passenger_ids": ret["passenger_ids"],
             "expires_at": ret.get("expires_at"),
             "trip": f"{destination}→{origin} {return_date} (return)",
             "origin": destination, "destination": origin,
             "depart_date": return_date, "return_date": None, "cabin_class": cabin_class},
        ] if holdable else []

    return _send_booking_option("combo_search", legs, holdable, trip, price_note, kind, best["carrier"], chat_id)


def _traveler_profile() -> Dict[str, str]:
    required = [
        "TRAVELER_GIVEN_NAME", "TRAVELER_FAMILY_NAME", "TRAVELER_BORN_ON",
        "TRAVELER_GENDER", "TRAVELER_TITLE", "TRAVELER_EMAIL", "TRAVELER_PHONE",
    ]
    profile = {k: os.environ.get(k, "").strip() for k in required}
    missing = [k for k, v in profile.items() if not v]
    if missing:
        raise RuntimeError(f"Traveler profile incomplete in .env — missing: {', '.join(missing)}")
    return profile


def create_hold_order(offer_id: str, passenger_ids: List[str]) -> Dict[str, Any]:
    """Book a hold order (no payment collected) — locks price/seat until
    payment_required_by. Raises on failure (expired offer, no longer
    holdable, etc.) so the caller can report the real reason."""
    profile = _traveler_profile()

    passengers = [
        {
            "id": pid,
            "given_name": profile["TRAVELER_GIVEN_NAME"],
            "family_name": profile["TRAVELER_FAMILY_NAME"],
            "type": "adult",
            "title": profile["TRAVELER_TITLE"],
            "gender": profile["TRAVELER_GENDER"],
            "born_on": profile["TRAVELER_BORN_ON"],
            "email": profile["TRAVELER_EMAIL"],
            "phone_number": profile["TRAVELER_PHONE"],
        }
        for pid in passenger_ids
    ]

    payload = _post("/air/orders", {
        "type": "hold",
        "selected_offers": [offer_id],
        "passengers": passengers,
    })
    data = payload.get("data", {})
    order_id = data.get("id")
    live_mode = bool(data.get("live_mode"))
    workspace_id = os.environ.get("DUFFEL_WORKSPACE_ID", "").strip()
    dashboard_url = (
        f"https://app.duffel.com/{workspace_id}/{'orders' if live_mode else 'test/orders'}/{order_id}"
        if order_id and workspace_id else None
    )
    return {
        "order_id": order_id,
        "dashboard_url": dashboard_url,
        "booking_reference": data.get("booking_reference"),
        "payment_required_by": (data.get("payment_status") or {}).get("payment_required_by"),
        "total_amount": data.get("total_amount"),
        "total_currency": data.get("total_currency"),
    }


def create_links_session(reference: str) -> str:
    """Create a Duffel Links (Duffel-hosted search+checkout) session and
    return its URL. Not deep-linkable to a specific route/date — Links
    always starts a fresh search, which also sidesteps offer-expiry issues."""
    base = os.environ.get("RELAY_BASE_URL", "https://api.poro-it.com").rstrip("/")
    payload = _post("/links/sessions", {
        "reference": reference,
        "success_url": f"{base}/links/success",
        "failure_url": f"{base}/links/failure",
        "abandonment_url": f"{base}/links/abandonment",
        "flights": {"enabled": "true"},
        "stays": {"enabled": "false"},
    })
    return payload.get("data", {}).get("url", "")


def _format_offers(origin: str, destination: str, depart_date: str,
                   return_date: Optional[str], offers: List[Dict[str, Any]]) -> str:
    trip = f"{origin.upper()} → {destination.upper()} {depart_date}"
    if return_date:
        trip += f" (return {return_date})"
    if not offers:
        return f"No flights found for {trip}."
    lines = [f"Flights {trip}:"]
    for o in offers[:5]:
        stops = "direct" if o["stops"] == 0 else f"{o['stops']} stop(s)"
        lines.append(
            f"  {o['price']:.0f} {o['currency']} — {o['carrier']}, {stops}, {o['duration']}"
            f" ({o['depart_time']}→{o['arrive_time']})"
        )
    return "\n".join(lines)


def exec_flight_search(args: Dict[str, Any] | None = None, **kwargs: Any) -> Dict[str, Any]:
    args = _normalize_flight_args({**(args or {}), **kwargs})
    origin = str(args.get("origin", "")).strip()
    destination = str(args.get("destination", "")).strip()
    depart_date = str(args.get("depart_date", "")).strip()
    return_date = str(args.get("return_date", "")).strip() or None
    sort = str(args.get("sort", "price")).strip() or "price"
    max_stops = args.get("max_stops")
    airline = str(args.get("airline", "")).strip() or None
    depart_after = str(args.get("depart_after", "")).strip() or None
    depart_before = str(args.get("depart_before", "")).strip() or None
    arrive_after = str(args.get("arrive_after", "")).strip() or None
    arrive_before = str(args.get("arrive_before", "")).strip() or None
    cabin_class = str(args.get("cabin_class", "economy")).strip() or "economy"

    if not (origin and destination and depart_date):
        return {
            "ok": False,
            "speech": "I need origin, destination (IATA codes) and a departure date (YYYY-MM-DD).",
            "error": "missing_args",
        }
    if cabin_class not in CABIN_CLASSES:
        return {
            "ok": False,
            "speech": f"cabin_class must be one of {sorted(CABIN_CLASSES)}.",
            "error": "bad_cabin_class",
        }

    notify_chat_id = str(args.get("notify_chat_id") or os.environ.get("JARVIS_TELEGRAM_CHAT_ID", "6987301428"))

    try:
        offers = search_flights(
            origin, destination, depart_date, return_date=return_date,
            sort=sort,
            max_stops=int(max_stops) if max_stops is not None else None,
            airline=airline,
            depart_after=depart_after, depart_before=depart_before,
            arrive_after=arrive_after, arrive_before=arrive_before,
            cabin_class=cabin_class,
        )
        text = _format_offers(origin, destination, depart_date, return_date, offers)

        # Offer a way to actually book the top result — Book Now button if
        # Duffel can hold it, a Duffel Links checkout URL otherwise. Found
        # live 2026-08-19: this only existed for flight_combo_search; plain
        # flight_search (what most single-destination searches actually use)
        # offered neither, so a found flight was a dead end.
        if offers:
            top = offers[0]
            trip = f"{origin.upper()}→{destination.upper()} {depart_date}" + (f"/{return_date}" if return_date else "")
            price_note = f"{top['price']:.0f} {top['currency']}"
            holdable = bool(top.get("holdable") and top.get("offer_id") and top.get("passenger_ids"))
            legs = [{
                "offer_id": top.get("offer_id"), "passenger_ids": top.get("passenger_ids"),
                "expires_at": top.get("expires_at"), "trip": trip,
                "origin": origin, "destination": destination,
                "depart_date": depart_date, "return_date": return_date, "cabin_class": cabin_class,
            }] if holdable else []
            try:
                status = _send_booking_option(
                    "flight_search", legs, holdable, trip, price_note,
                    "one-way" if not return_date else "round-trip", top["carrier"], notify_chat_id,
                )
                text += f"\n\n{status}"
            except Exception as e:
                text += f"\n\n(Couldn't send Telegram booking option: {e})"

        return {"ok": True, "speech": text, "data": {"offers": offers}, "error": None}
    except Exception as e:
        return {"ok": False, "speech": f"Flight search failed: {e}", "error": str(e)}


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "flight_search",
            "description": (
                "Search flight prices. Requires IATA airport codes "
                "(Helsinki=HEL, Bangkok=BKK, Tallinn=TLL) and dates as YYYY-MM-DD. "
                "Supports sorting and filtering like a normal flight search UI: "
                "cheapest/fastest first, direct-only or max stops, a specific "
                "airline, and departure/arrival time windows."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "origin": {"type": "string", "description": "IATA code, e.g. HEL"},
                    "destination": {"type": "string", "description": "IATA code, e.g. BKK"},
                    "depart_date": {"type": "string", "description": "YYYY-MM-DD"},
                    "return_date": {"type": "string", "description": "YYYY-MM-DD, omit for one-way"},
                    "sort": {
                        "type": "string",
                        "enum": ["price", "-price", "duration", "-duration"],
                        "description": "Default price (cheapest first). '-' prefix reverses.",
                    },
                    "max_stops": {"type": "integer", "description": "0 = direct only, 1 = at most one stop, etc."},
                    "airline": {"type": "string", "description": "Airline name or IATA code, e.g. 'Finnair' or 'AY'"},
                    "depart_after": {"type": "string", "description": "HH:MM, earliest local departure time"},
                    "depart_before": {"type": "string", "description": "HH:MM, latest local departure time"},
                    "arrive_after": {"type": "string", "description": "HH:MM, earliest local arrival time"},
                    "arrive_before": {"type": "string", "description": "HH:MM, latest local arrival time"},
                    "cabin_class": {
                        "type": "string",
                        "enum": ["economy", "premium_economy", "business", "first"],
                        "description": "Default economy",
                    },
                },
                "required": ["origin", "destination", "depart_date"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "flight_combo_search",
            "description": (
                "Find the cheapest way to fly round-trip to ANY of several candidate "
                "destinations, comparing a single round-trip fare against booking the "
                "outbound and return as two independent one-way fares (which can be "
                "cheaper, especially in business/first — but means two separate hold "
                "orders/bookings, one per leg, when it wins). Use for requests like "
                "'cheapest business class to the US' where the destination is a region, "
                "not one airport, and for 'find the cheapest combination' requests."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "origin": {"type": "string", "description": "IATA code, e.g. LHR"},
                    "depart_date": {"type": "string", "description": "YYYY-MM-DD"},
                    "return_date": {"type": "string", "description": "YYYY-MM-DD"},
                    "destinations": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "IATA codes to check, e.g. ['JFK','BOS','IAD']. Omit to "
                            "auto-check a default list of major US gateway airports."
                        ),
                    },
                    "airline": {"type": "string", "description": "Airline name or IATA code, e.g. 'Virgin Atlantic' or 'VS'"},
                    "cabin_class": {
                        "type": "string",
                        "enum": ["economy", "premium_economy", "business", "first"],
                        "description": "Default economy",
                    },
                    "max_stops": {"type": "integer", "description": "0 = direct only"},
                },
                "required": ["origin", "depart_date", "return_date"],
            },
        },
    },
]

TOOL_MAP = {
    "flight_search": exec_flight_search,
    "flight_combo_search": exec_flight_combo_search,
}
