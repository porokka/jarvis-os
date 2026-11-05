# printer_report.py
"""Analyse a pushed TAZ5 print-end / error report and send it to Telegram.

The OctoPrint plugin "TAZ5 Helper" (e:/coding/octoprint-taz5-helper) POSTs to
`/api/printer-event` when a print finishes, fails, is cancelled, or errors. The
payload carries the current bed mesh, the live M206/M851 offsets, and the
decisions the plugin made during the print (skipped soak, skipped or ran G34,
bypass state).

This turns that into one Telegram message with a webcam snapshot, and flags the
mesh problems that are worth knowing about rather than dumping 225 numbers.

Reuses skills/monitor_printer.py for the snapshot and Telegram transport, so
the OctoPrint key stays in KeePass and the bot token stays in .env.

Follows the runtime loader contract (SKILL_NAME / SKILL_DESCRIPTION / TOOLS /
TOOL_MAP / KEYWORDS).
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

SKILL_NAME = "printer_report"
SKILL_DESCRIPTION = (
    "Analyse a bed mesh and print-end status pushed by the TAZ5 OctoPrint "
    "plugin, and report it to Telegram with a snapshot."
)

# A spike is a cell that disagrees with the CURVATURE AROUND IT - not one with
# curvature. The discrete Laplacian of a perfectly smooth dome is not zero, it
# is curvature x spacing^2, so a fixed threshold flags the bed's real shape as
# noise and does it worse the finer the grid: this bed's edge curvature of
# ~0.00036/mm^2 gives 0.077 at the 15x15's 14.6mm spacing and 0.80 at the 6x6's
# 47mm. A fixed 0.10 therefore called 41 of 169 cells spikes on a mesh measured
# to be smooth and repeatable.
#
# So judge each Laplacian against the SPREAD of the others, using median and
# MAD, which a handful of genuine outliers cannot drag. Scale-free: it adapts
# to grid spacing and bed shape on its own.
_MAD_K = 5.0        # robust sigmas before a cell counts as a spike
_LAP_FLOOR = 0.08   # absolute floor, so a flat bed's rounding is not "spikes"

# A negative cell is NOT automatically unreachable. The nozzle lays the first
# layer at Z = layer height, so a cell of -0.10 still commands Z +0.125, which
# is fine. It only prints in air once layer_h + mesh_z drops below zero: there
# the soft endstop clamps Z at 0 and the nozzle stays up off the bed. So the
# test is mesh_z < -layer_h, not mesh_z < 0.
_LAYER_H = 0.225

_STATUS_ICON = {
    "print ready": "✅",
    "error": "🔴",
    "cancelled": "🚫",
    "mesh": "🗺️",
}


def _median(xs: List[float]) -> float:
    ys = sorted(xs)
    n = len(ys)
    if not n:
        return 0.0
    return ys[n // 2] if n % 2 else (ys[n // 2 - 1] + ys[n // 2]) / 2.0


def _laplacian_outliers(grid: List[List[float]]) -> List[Dict[str, Any]]:
    """Interior cells whose curvature disagrees with the curvature around them.

    Comparing a cell to the MEAN of its neighbours flags every edge column on a
    domed bed, because the inward neighbour is naturally higher - a gradient,
    not a defect. The second difference removes any smooth SLOPE, but not a
    smooth CURVE, so it still fires on a dome. Comparing each second difference
    against the median and MAD of all the others removes the curve too, and
    leaves only cells that genuinely disagree with their surroundings.

    Edge cells have no second difference and are skipped: out there a defect is
    indistinguishable from the bed falling away.
    """
    rows, cols = len(grid), len(grid[0])
    laps: List[Dict[str, Any]] = []
    for r in range(1, rows - 1):
        for c in range(1, cols - 1):
            lap = (grid[r][c - 1] - 2 * grid[r][c] + grid[r][c + 1]
                   + grid[r - 1][c] - 2 * grid[r][c] + grid[r + 1][c])
            laps.append({"row": r, "col": c, "value": grid[r][c], "lap": round(lap, 3)})
    if not laps:
        return []

    mags = [abs(d["lap"]) for d in laps]
    med = _median(mags)
    mad = _median([abs(m - med) for m in mags])
    sigma = 1.4826 * mad                      # MAD -> standard-deviation scale
    threshold = max(_LAP_FLOOR, med + _MAD_K * sigma)

    out = [d for d in laps if abs(d["lap"]) > threshold]
    out.sort(key=lambda d: -abs(d["lap"]))
    return out


def analyse_mesh(mesh: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Turn a raw grid into the few facts worth putting in a message."""
    if not mesh or not mesh.get("grid"):
        return {"available": False, "lines": ["no mesh in payload"]}

    grid = mesh["grid"]
    flat = [v for row in grid for v in row]
    layer_h = mesh.get("layer_h") or _LAYER_H
    unreachable = [v for v in flat if v < -layer_h]
    outliers = _laplacian_outliers(grid)
    noisy = len(outliers)
    interior = max(1, (len(grid) - 2) * (len(grid[0]) - 2))

    lines = [
        "mesh %dx%d  span %.3f  (min %+.3f / max %+.3f)"
        % (len(grid), len(grid[0]), max(flat) - min(flat), min(flat), max(flat)),
    ]
    if unreachable:
        lines.append(
            "⚠️ %d cells below -%.3f (first layer) - Z clamps at 0, prints in air"
            % (len(unreachable), layer_h)
        )
    if noisy:
        pct = 100.0 * noisy / interior
        lines.append(
            "%d of %d interior cells are spikes (%.0f%%)%s"
            % (noisy, interior, pct,
               " - mesh is noisy, re-probe with MULTIPLE_PROBING on" if pct > 10 else "")
        )
    for o in outliers[:3]:
        lines.append(
            "  %srow %d col %d = %+.3f (lap %+.3f, %s)"
            % ("worst: " if o is outliers[0] else "       ", o["row"], o["col"], o["value"], o["lap"],
               "low spot -> over-squished" if o["lap"] > 0 else "high spot -> gap")
        )
    return {
        "available": True,
        "span": round(max(flat) - min(flat), 3),
        "unreachable": len(unreachable),
        "layer_h": layer_h,
        "outliers": noisy,
        "lines": lines,
    }


def _format(body: Dict[str, Any], mesh_info: Dict[str, Any]) -> str:
    status = body.get("status", "unknown")
    icon = _STATUS_ICON.get(status, "ℹ️")
    parts = ["%s TAZ5 — %s" % (icon, status)]
    # A mesh report has no job attached, so do not invent a "(no file)" line.
    if body.get("file"):
        parts.append(body["file"])
    elif status != "mesh":
        parts.append("(no file)")

    if body.get("error"):
        parts.append("error: %s" % body["error"])

    secs = body.get("time_s")
    if isinstance(secs, (int, float)) and secs > 0:
        parts.append("took %d min" % round(secs / 60.0))

    off = body.get("offsets") or {}
    if off.get("M206") or off.get("M851"):
        m206 = off.get("M206") or []
        m851 = off.get("M851") or []
        parts.append("M206 Z %s   M851 %s" % (
            ("%+.3f" % m206[2]) if len(m206) > 2 else "?",
            ("X%.0f Y%.0f Z%+.2f" % tuple(m851[:3])) if len(m851) > 2 else "?",
        ))

    parts.extend(mesh_info["lines"])

    decisions = body.get("decisions") or []
    if decisions:
        parts.append("")
        parts.append("plugin decisions:")
        # Most recent last is how a log reads; keep the tail, it is the print.
        parts.extend("  %s" % d for d in decisions[-6:])

    return "\n".join(parts)


def handle_event(body: Dict[str, Any]) -> Dict[str, Any]:
    """Entry point from react_server's /api/printer-event.

    Never raises for a delivery failure - a missed notification must not turn
    into a 500 that makes the printer plugin look broken.
    """
    mesh_info = analyse_mesh(body.get("mesh"))
    text = _format(body, mesh_info)

    # Repaint the Orca plate from the mesh that just arrived. Done here rather
    # than on a timer because the only moment the texture can be wrong is right
    # after a G29, and that is exactly when this fires.
    texture = None
    try:
        from skills import bed_texture
        texture = bed_texture.update_from_payload(body.get("mesh"))
        if texture:
            text += "\nOrca bed texture updated"
    except Exception as exc:  # noqa: BLE001 - never fail a report over a picture
        print("[printer_report] bed texture failed: %s" % exc, flush=True)

    sent_photo = False
    sent_text = False
    try:
        from skills import monitor_printer
        image = monitor_printer.get_snapshot_image()
        if image:
            sent_photo = monitor_printer._send_photo(image, text)
        if not sent_photo:
            sent_text = monitor_printer._send_message(text)
    except Exception as exc:  # noqa: BLE001 - report it, do not propagate
        print("[printer_report] telegram delivery failed: %s" % exc, flush=True)

    return {
        "summary": text.split("\n")[0],
        "mesh": {k: v for k, v in mesh_info.items() if k != "lines"},
        "delivered": "photo" if sent_photo else ("text" if sent_text else "none"),
        "texture": texture,
        "text": text,
    }


# -- runtime loader contract ---------------------------------------------------

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "printer_report_analyse",
            "description": (
                "Analyse a TAZ5 bed mesh payload and report print status to "
                "Telegram with a webcam snapshot. Normally invoked by the "
                "OctoPrint plugin via POST /api/printer-event, not directly."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "body": {
                        "type": "object",
                        "description": "the pushed event payload",
                    },
                },
                "required": ["body"],
            },
        },
    },
]

TOOL_MAP = {"printer_report_analyse": lambda body, **_: handle_event(body)}

KEYWORDS = ["printer", "mesh", "bed", "taz5", "print finished", "print failed"]
