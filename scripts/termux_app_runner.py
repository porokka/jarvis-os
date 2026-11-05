#!/usr/bin/env python3
"""
JARVIS Termux App Runner — receive plan apps over Telegram and serve them.

Runs ON THE PHONE inside Termux. Polls a Telegram bot for documents whose
caption is "JARVIS_APP <plan-id>" (sent by plan_runner when a plan finishes,
or via `POST /send-app/{plan_id}` / the send_app_zip tool). Downloads the
zip, unpacks it, serves it with a local web server, and replies with the
link to open in the phone browser.

── Setup (once, in Termux) ─────────────────────────────────────────────────
  pkg install python
  python termux_app_runner.py        # first run writes ~/jarvis-apps/config.json
  nano ~/jarvis-apps/config.json     # fill in bot_token + chat_id
  python termux_app_runner.py        # runs

  Config precedence: env vars > ~/jarvis-apps/config.json > CONFIG below.
  You can also hardcode CONFIG below on the phone copy — just never commit
  a token back into git.

  IMPORTANT: use a SEPARATE bot token (create one via @BotFather and add it
  as admin to the same channel). Telegram allows only ONE getUpdates consumer
  per token — reusing the main Jarvis bot token causes HTTP 409 conflicts.

  Auto-start: put `python ~/termux_app_runner.py &` into ~/.termux/boot/
  (requires the Termux:Boot addon).

── Remote control (works from Jarvis Mobile, desktop Jarvis, or typed) ────
  Send a text message to the channel:
    JARVIS_APPCTL status          → runner replies with state
    JARVIS_APPCTL stop            → stop the web server
    JARVIS_APPCTL start           → serve the most recent app again
    JARVIS_APPCTL serve PLAN-XXX  → serve a specific received app
    JARVIS_APPCTL list            → list received apps
  Any admin bot in the channel can send these (channel_post), so Jarvis
  Mobile and main Jarvis can both switch the server on/off.
"""

import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

# ── Embedded config (lowest precedence — safe to edit on the phone copy) ───
CONFIG = {
    "bot_token": "",          # @BotFather token for the apps bot
    "chat_id": "",            # channel/chat id Jarvis posts to
    "port": 8080,
}

APPS_DIR = Path.home() / "jarvis-apps"
CONFIG_FILE = APPS_DIR / "config.json"
STATE_FILE = APPS_DIR / ".offset"
LAST_APP_FILE = APPS_DIR / ".last_app"


def load_config() -> dict:
    cfg = dict(CONFIG)
    if CONFIG_FILE.exists():
        try:
            cfg.update(json.loads(CONFIG_FILE.read_text()))
        except Exception as e:
            print(f"config.json unreadable: {e}")
    # env vars win
    cfg["bot_token"] = os.environ.get("JARVIS_APPS_BOT_TOKEN", cfg.get("bot_token", "")).strip()
    cfg["chat_id"] = os.environ.get("JARVIS_APPS_CHAT_ID", str(cfg.get("chat_id", ""))).strip()
    cfg["port"] = int(os.environ.get("JARVIS_APPS_PORT", cfg.get("port", 8080)))
    return cfg


def write_config_template() -> None:
    APPS_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(json.dumps(
        {"bot_token": "PASTE-BOT-TOKEN", "chat_id": "PASTE-CHAT-ID", "port": 8080},
        indent=2,
    ))
    print(f"Wrote template {CONFIG_FILE} — fill in bot_token and chat_id, then rerun.")


CFG = load_config()
TOKEN = CFG["bot_token"]
CHAT_ID = CFG["chat_id"]
PORT = CFG["port"]

_server_proc: subprocess.Popen | None = None
_current_app: str = ""


def api(method: str, **params) -> dict:
    url = f"https://api.telegram.org/bot{TOKEN}/{method}"
    data = urllib.parse.urlencode(params).encode() if params else None
    req = urllib.request.Request(url, data=data) if data else url
    with urllib.request.urlopen(req, timeout=40) as r:
        return json.loads(r.read())


def send(text: str) -> None:
    try:
        api("sendMessage", chat_id=CHAT_ID, text=text)
    except Exception as e:
        print(f"send failed: {e}")


def download_file(file_id: str, dest: Path) -> bool:
    try:
        info = api("getFile", file_id=file_id)
        path = info["result"]["file_path"]
        url = f"https://api.telegram.org/file/bot{TOKEN}/{path}"
        with urllib.request.urlopen(url, timeout=120) as r:
            dest.write_bytes(r.read())
        return True
    except Exception as e:
        print(f"download failed: {e}")
        return False


# ── Server control ──────────────────────────────────────────────────────────

def stop_server(announce: bool = True) -> None:
    global _server_proc, _current_app
    if _server_proc and _server_proc.poll() is None:
        _server_proc.terminate()
        time.sleep(0.5)
        if announce:
            send(f"🛑 App server stopped (was serving {_current_app or 'unknown'}).")
    elif announce:
        send("App server is not running.")
    _server_proc = None
    _current_app = ""


def serve(plan_id: str, announce: bool = True) -> None:
    """(Re)start the local web server for a received app."""
    global _server_proc, _current_app
    app_dir = APPS_DIR / plan_id
    if not app_dir.exists():
        send(f"⚠️ No received app named {plan_id}. Try: JARVIS_APPCTL list")
        return

    stop_server(announce=False)
    _server_proc = subprocess.Popen(
        [sys.executable, "-m", "http.server", str(PORT), "--bind", "127.0.0.1"],
        cwd=str(app_dir),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    _current_app = plan_id
    LAST_APP_FILE.write_text(plan_id)
    entry = "index.html" if (app_dir / "index.html").exists() else ""
    link = f"http://127.0.0.1:{PORT}/{entry}"
    print(f"serving {plan_id} at {link}")
    if announce:
        send(f"📱 App {plan_id} running: {link}\nOpen in the phone browser.")


def server_status() -> str:
    if _server_proc and _server_proc.poll() is None:
        return f"▶️ serving {_current_app} at http://127.0.0.1:{PORT}/"
    return "⏸ server off"


def list_apps() -> str:
    apps = sorted(d.name for d in APPS_DIR.iterdir() if d.is_dir())
    if not apps:
        return "No apps received yet."
    return "Received apps:\n" + "\n".join(f"- {a}" for a in apps)


def handle_control(text: str) -> None:
    """JARVIS_APPCTL <stop|start|status|list|serve PLAN-ID>"""
    parts = text.split()
    cmd = parts[1].lower() if len(parts) > 1 else "status"

    if cmd == "stop":
        stop_server()
    elif cmd in ("start", "on"):
        last = LAST_APP_FILE.read_text().strip() if LAST_APP_FILE.exists() else ""
        if last:
            serve(last)
        else:
            send("No previous app to start. Try: JARVIS_APPCTL list")
    elif cmd == "serve" and len(parts) > 2:
        serve(parts[2])
    elif cmd == "list":
        send(list_apps())
    else:
        send(f"Runner alive. {server_status()}")


# ── Incoming documents ──────────────────────────────────────────────────────

def handle_document(doc: dict, caption: str) -> None:
    plan_id = caption.split(None, 1)[1].strip() if len(caption.split(None, 1)) > 1 else "app"
    APPS_DIR.mkdir(parents=True, exist_ok=True)
    zip_path = APPS_DIR / f"{plan_id}.zip"
    app_dir = APPS_DIR / plan_id

    print(f"receiving {plan_id} ({doc.get('file_size', '?')} bytes)")
    if not download_file(doc["file_id"], zip_path):
        send(f"⚠️ App {plan_id}: download failed")
        return

    try:
        app_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zip_path) as z:
            z.extractall(app_dir)
        zip_path.unlink(missing_ok=True)
    except Exception as e:
        send(f"⚠️ App {plan_id}: unzip failed — {e}")
        return

    serve(plan_id)


def main() -> None:
    if not TOKEN or not CHAT_ID or "PASTE" in TOKEN:
        if not CONFIG_FILE.exists():
            write_config_template()
        else:
            print(f"Fill in bot_token and chat_id in {CONFIG_FILE} (or set env vars).")
        sys.exit(1)

    APPS_DIR.mkdir(parents=True, exist_ok=True)
    offset = 0
    try:
        offset = int(STATE_FILE.read_text().strip())
    except Exception:
        pass

    print(f"JARVIS app runner polling (chat {CHAT_ID}, port {PORT})")
    while True:
        try:
            updates = api("getUpdates", offset=offset, timeout=30,
                          allowed_updates='["message","channel_post"]')
            for u in updates.get("result", []):
                offset = u["update_id"] + 1
                STATE_FILE.write_text(str(offset))
                msg = u.get("message") or u.get("channel_post") or {}
                if str(msg.get("chat", {}).get("id")) != str(CHAT_ID):
                    continue

                text = msg.get("text", "") or msg.get("caption", "")
                doc = msg.get("document")

                if doc and text.startswith("JARVIS_APP "):
                    handle_document(doc, text)
                elif text.startswith("JARVIS_APPCTL"):
                    handle_control(text)
        except KeyboardInterrupt:
            break
        except Exception as e:
            print(f"poll error: {e}")
            time.sleep(5)


if __name__ == "__main__":
    main()
