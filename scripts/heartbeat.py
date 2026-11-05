#!/usr/bin/env python3
"""
JARVIS Heartbeat — shared helper for background daemons to report liveness.

Each daemon calls beat(name, ...) once per loop iteration (success or failure —
this reports the PROCESS is alive and looping, not that the poll succeeded).
scripts/watchdog.py reads these keys and alerts if one goes stale or missing.

Redis key: jarvis:heartbeat:<name> = JSON {ts, iso, ok, detail}
           TTL = max(ttl_secs, 3x interval) so a dead process's key expires on
           its own — "missing" and "stale" both mean the same thing to the
           watchdog, no separate bookkeeping needed.
"""
from __future__ import annotations

import json
import os
import time


def _redis():
    import redis
    url = os.getenv("JARVIS_MEMORY_REDIS_URL", "redis://localhost:6379/0")
    return redis.from_url(url, decode_responses=True)


def beat(name: str, ok: bool = True, detail: str = "", interval: int = 300) -> None:
    """Record a heartbeat. `interval` should be the daemon's own poll interval
    in seconds — the key's TTL is set generously past it (3x) so a couple of
    missed/slow cycles don't false-alarm, but a truly dead process does."""
    try:
        payload = json.dumps({"ts": time.time(), "iso": time.strftime("%Y-%m-%dT%H:%M:%S"),
                              "ok": bool(ok), "detail": str(detail)[:200]})
        _redis().set(f"jarvis:heartbeat:{name}", payload, ex=max(interval * 3, 60))
    except Exception:
        pass  # a heartbeat write failing must never crash the daemon it's reporting for
