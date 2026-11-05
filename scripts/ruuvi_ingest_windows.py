#!/usr/bin/env python3
"""
ruuvi_ingest_windows.py — RuuviTag BLE listener for JARVIS.

Runs on the WINDOWS side (WSL2 has no Bluetooth stack). Scans for RuuviTag
RAWv2 (data format 5) advertisements with bleak, decodes them, and publishes
to the Redis that WSL exposes on localhost:6379:

  jarvis:sensors:{mac}            hash  — latest reading (+name/batch)
  jarvis:sensors:{mac}:hourly     list  — hourly rollups, 7 days retained
  jarvis:sensors:index            set   — known tag MACs

Alerts: config/ruuvi_tags.json binds tags to batches and defines min/max
rules; breaches go to the Telegram user chat with a per-rule cooldown.

Setup (Windows):
  %LOCALAPPDATA%\\Programs\\Python\\Python312\\python.exe -m pip install bleak redis
  python ruuvi_ingest_windows.py            # scan + publish forever
  python ruuvi_ingest_windows.py --scan 20  # 20s discovery scan, then exit

Auto-start: create a .vbs in shell:startup like the WSL keep-alive, running
this script hidden with the Windows python.
"""

import argparse
import asyncio
import json
import struct
import sys
import time
from datetime import datetime
from pathlib import Path

try:
    import redis as redis_lib
    from bleak import BleakScanner
except ImportError:
    sys.exit("pip install bleak redis  (Windows python)")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_FILE = PROJECT_ROOT / "config" / "ruuvi_tags.json"
ENV_FILE = PROJECT_ROOT / ".env"

RUUVI_MFR_ID = 0x0499          # Ruuvi Innovations
PUBLISH_MIN_INTERVAL = 10      # seconds between Redis writes per tag
ROLLUP_INTERVAL = 3600         # hourly
ROLLUP_KEEP = 24 * 7           # 7 days of hourly rollups
ALERT_COOLDOWN = 30 * 60       # 30 min between repeats of the same alert


def load_env():
    """Minimal .env loader (token + chat ids for alerts)."""
    if not ENV_FILE.exists():
        return {}
    out = {}
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


ENV = load_env()


def load_config() -> dict:
    """{"tags": {"AA:BB:...": {"name": "...", "batch": "...",
    "alerts": [{"metric": "temperature", "min": 18, "max": 24}]}}}"""
    try:
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"tags": {}}


def decode_rawv2(data: bytes) -> dict | None:
    """Decode Ruuvi data format 5 (RAWv2) manufacturer payload."""
    if len(data) < 24 or data[0] != 5:
        return None
    temp_raw, hum_raw, pres_raw = struct.unpack(">hHH", data[1:7])
    ax, ay, az = struct.unpack(">hhh", data[7:13])
    power = struct.unpack(">H", data[13:15])[0]
    movement = data[15]
    seq = struct.unpack(">H", data[16:18])[0]

    if temp_raw == -32768:  # invalid marker
        return None
    return {
        "temperature": round(temp_raw * 0.005, 2),
        "humidity": round(hum_raw * 0.0025, 2) if hum_raw != 65535 else None,
        "pressure": round((pres_raw + 50000) / 100, 2) if pres_raw != 65535 else None,
        "battery_mv": (power >> 5) + 1600,
        "tx_power": (power & 0x1F) * 2 - 40,
        "movement_count": movement,
        "sequence": seq,
        "accel": {"x": ax / 1000, "y": ay / 1000, "z": az / 1000},
    }


def send_alert(text: str) -> None:
    import urllib.parse
    import urllib.request
    token = ENV.get("JARVIS_TELEGRAM_BOT_TOKEN", "")
    chat = ENV.get("JARVIS_TELEGRAM_NOTIFY_CHAT_ID") or \
        (ENV.get("JARVIS_TELEGRAM_ALLOWED_CHAT_IDS", "").split(",")[0].strip())
    if not token or not chat:
        print(f"ALERT (telegram unconfigured): {text}")
        return
    try:
        payload = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
        urllib.request.urlopen(urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage", data=payload,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        ), timeout=10)
    except Exception as e:
        print(f"alert send failed: {e}")


class Ingest:
    def __init__(self):
        self.r = redis_lib.Redis(host="localhost", port=6379, decode_responses=True)
        self.r.ping()
        self.cfg = load_config()
        self.last_pub: dict[str, float] = {}
        self.last_alert: dict[str, float] = {}
        self.hour_acc: dict[str, list] = {}
        self.hour_started = time.time()

    def tag_meta(self, mac: str) -> dict:
        return self.cfg.get("tags", {}).get(mac.upper(), {})

    def check_alerts(self, mac: str, reading: dict) -> None:
        meta = self.tag_meta(mac)
        name = meta.get("name", mac)
        for rule in meta.get("alerts", []):
            metric = rule.get("metric", "temperature")
            value = reading.get(metric)
            if value is None:
                continue
            breach = None
            if "min" in rule and value < rule["min"]:
                breach = f"below {rule['min']}"
            elif "max" in rule and value > rule["max"]:
                breach = f"above {rule['max']}"
            if not breach:
                continue
            rule_key = f"{mac}:{metric}:{breach}"
            if time.time() - self.last_alert.get(rule_key, 0) < ALERT_COOLDOWN:
                continue
            self.last_alert[rule_key] = time.time()
            batch = f" (batch: {meta['batch']})" if meta.get("batch") else ""
            send_alert(f"🌡 {name}{batch}: {metric} {value} is {breach} "
                       f"({rule.get('message', 'check the batch')})")

    def _reconnect(self) -> None:
        """WSL restarts drop the localhost tunnel — recreate the client."""
        try:
            self.r = redis_lib.Redis(host="localhost", port=6379, decode_responses=True)
            self.r.ping()
            print("redis reconnected")
        except Exception as e:
            print(f"redis reconnect failed: {e}")

    def publish(self, mac: str, reading: dict) -> None:
        now = time.time()
        if now - self.last_pub.get(mac, 0) < PUBLISH_MIN_INTERVAL:
            return
        self.last_pub[mac] = now

        meta = self.tag_meta(mac)
        flat = {
            "mac": mac,
            "name": meta.get("name", ""),
            "batch": meta.get("batch", ""),
            "ts": datetime.now().isoformat(timespec="seconds"),
            **{k: json.dumps(v) if isinstance(v, dict) else str(v)
               for k, v in reading.items() if v is not None},
        }
        self.r.hset(f"jarvis:sensors:{mac}", mapping=flat)
        self.r.expire(f"jarvis:sensors:{mac}", 3600)      # stale after 1h silence
        self.r.sadd("jarvis:sensors:index", mac)

        self.hour_acc.setdefault(mac, []).append(reading.get("temperature"))
        self.check_alerts(mac, reading)
        print(f"{flat['ts']}  {meta.get('name', mac)}  "
              f"{reading['temperature']}°C  {reading.get('humidity', '?')}%")

        if now - self.hour_started >= ROLLUP_INTERVAL:
            self.rollup()

    def rollup(self) -> None:
        for mac, temps in self.hour_acc.items():
            vals = [t for t in temps if t is not None]
            if not vals:
                continue
            entry = json.dumps({
                "ts": datetime.now().isoformat(timespec="seconds"),
                "avg": round(sum(vals) / len(vals), 2),
                "min": min(vals), "max": max(vals), "n": len(vals),
            })
            key = f"jarvis:sensors:{mac}:hourly"
            self.r.rpush(key, entry)
            self.r.ltrim(key, -ROLLUP_KEEP, -1)
        self.hour_acc.clear()
        self.hour_started = time.time()

    def on_advert(self, device, adv) -> None:
        data = (adv.manufacturer_data or {}).get(RUUVI_MFR_ID)
        if not data:
            return
        reading = decode_rawv2(bytes(data))
        if not reading:
            return
        try:
            self.publish(device.address.upper(), reading)
        except redis_lib.exceptions.ConnectionError:
            self._reconnect()
        except Exception as e:
            print(f"publish error: {e}")


async def run(scan_seconds: int = 0):
    ingest = Ingest()
    tags = ingest.cfg.get("tags", {})
    print(f"RuuviTag ingest up — {len(tags)} configured tag(s), "
          f"publishing to redis localhost:6379")
    scanner = BleakScanner(detection_callback=ingest.on_advert)
    await scanner.start()
    try:
        if scan_seconds:
            await asyncio.sleep(scan_seconds)
            found = ingest.r.smembers("jarvis:sensors:index")
            print(f"\nDiscovery done. Tags seen: {sorted(found) or 'none'}")
        else:
            while True:
                await asyncio.sleep(60)
    finally:
        await scanner.stop()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--scan", type=int, default=0, metavar="SEC",
                    help="discovery scan for SEC seconds, then exit")
    args = ap.parse_args()
    asyncio.run(run(args.scan))
