# JARVIS — Printer Monitor (n8n)

Recurring watch on the TAZ 5 via OctoPrint. Replaces the daemon thread that
`monitor_printer.py` originally started for itself.

## Shape

n8n is **only the clock**. Two nodes:

```
[Schedule 5 min] -> POST http://host.containers.internal:7900/api/tool
                    { tool: "monitor_printer", args: { action: "check" } }
```

Everything else happens inside JARVIS, because that is where the secrets live:
the skill resolves the OctoPrint API key from KeePass at
`jarvis/TAZ5/"octoprint api"` and sends Telegram with the token from `.env`.
**No credential is stored in n8n**, and the key never enters the container
environment or this repo.

## Alerts on state change, not on a timer

Same rule as `scripts/watchdog.py`: remember the last state, alert on the
transition, debounce the flappy one. State persists to
`data/printer_monitor_state.json` (atomic write), so it survives restarts.

| Transition | Message |
|---|---|
| idle → printing | 🖨️ Print started: `<file>` |
| printing → idle | ✅ Print finished: `<file>` |
| → paused | ⏸️ Print paused at N% |
| → cancelled | 🚫 Print cancelled at N% |
| printing → offline | 🔴 Printer went offline **MID-PRINT** at N% |
| → offline (idle) | 🔴 Printer offline — `<state>` |
| offline → back | 🟢 Printer back online |

Everything else is silence. Measured over a simulated 20-poll sequence covering
every transition: **10 messages**. The original 5-minute design would have sent
20 — and 288 a day in steady state.

`offline` is debounced by 540s (two missed checks) because the serial link drops
briefly on its own; `JARVIS_PRINTER_OFFLINE_DEBOUNCE` overrides it.

## Setup

1. Import the workflow. There are no credentials to fill in.
2. Make sure the react server is up on :7900 (`watchdog.py` already checks it).
3. Set the workflow **Active**.

`POST /api/tool` is allowlisted server-side — `HTTP_TOOL_ALLOWLIST` in
`scripts/react_server.py`, default `monitor_printer`, extendable via
`JARVIS_HTTP_TOOL_ALLOWLIST`. It runs the named tool verbatim and deliberately
bypasses the ReAct loop: a scheduled check should be cheap and deterministic,
not an LLM turn.

## Notes on OctoPrint's API

Verified against OctoPrint 1.11.8 at `http://192.168.0.246` (port 80, not 5000):

- `/api/printer` returns **409** with `{"error": "Printer is not operational"}`
  whenever the serial link is down. Normal state, not a transport failure.
- `/api/job` answers **200** even when the printer is off, with every
  `progress.*` field `null`. `.get("completion", 0)` returns `None`, not `0`.
- Temperatures are at the **top level** of `/api/printer`, not under `state`.
- There is **no `/api/snapshot`** (404). The webcam is at
  `/webcam/?action=snapshot`, unauthenticated, `image/jpeg`.
- KeePass holds two TAZ5 entries. `jarvis/TAZ5/octoprint` is the **web UI login**
  for user `sami` and returns 403 on `/api/*`. The API key is the separate
  `jarvis/TAZ5/octoprint api` entry.

Snapshots are deliberately not sent by the scheduled path. They belong to the
on-demand `action: "snapshot"`, where you ask to see the print.
