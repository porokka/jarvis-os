# bed_texture.py
"""Render a bed mesh as an OrcaSlicer bed texture.

The OctoPrint plugin already pushes the mesh to /api/printer-event, so the
texture can be regenerated from that payload directly - no database round trip
and nothing to schedule. Every time a print ends, Orca's plate picks up the
bed as it was actually measured.

Coordinates: Orca maps the texture onto printable_area, so the mesh must be
drawn in PLATE (gcode) coordinates. On the TAZ5 `M206 X30`, so plate X =
native X + 30. Getting this wrong puts the whole picture 30mm off, which would
be worse than no texture at all - it would look authoritative and be a lie.

Mirrors the palette and centring of 3dprinthive's MeshHeatmap: diverging, two
hues, neutral grey midpoint, centred on the MEAN so a uniformly high bed reads
as flat and SHAPE is what you see.
"""
from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

# Orca printable_area for the Lulzbot Taz 4/5 preset.
BED_W, BED_H = 280.0, 280.0
# M206 X30. Override if the home offset changes (it disappears on Klipper).
PLATE_DX = float(os.environ.get("JARVIS_BED_PLATE_DX", "30"))
PLATE_DY = float(os.environ.get("JARVIS_BED_PLATE_DY", "0"))

DEFAULT_PATH = os.environ.get(
    "JARVIS_BED_TEXTURE_PATH", "/mnt/e/coding/3dprinter/bed-mesh-texture.svg")

# Probed region under the current firmware (probe.h limits with
# PROBING_MARGIN_LEFT 36 / BACK 20 and NOZZLE_TO_PROBE_OFFSET {-52,18}).
# Only used when the payload does not carry its own extents.
FALLBACK_EXTENTS = {"min_x": 36.0, "max_x": 240.1, "min_y": 18.0, "max_y": 265.0}

_LOW = ["#2b3f5c", "#1c5cab", "#2a78d6", "#5598e7", "#9ec5f4"]
_MID = "#4a4a48"
_HIGH = ["#6b3a3a", "#a52f2f", "#d04c4c", "#e66767", "#f09090"]


def _colour(dev: float, max_abs: float) -> str:
    if max_abs < 1e-9:
        return _MID
    t = min(1.0, abs(dev) / max_abs)
    if t < 0.1:
        return _MID
    arm = _LOW if dev < 0 else _HIGH
    return arm[min(len(arm) - 1, int(t * len(arm)))]


def render(grid: List[List[float]], extents: Optional[Dict[str, float]] = None,
           ts: str = "") -> str:
    """SVG string, sized to the Orca plate, mesh drawn at its true position."""
    rows_n, cols = len(grid), len(grid[0])
    e = dict(FALLBACK_EXTENTS)
    for k in e:
        if extents and extents.get(k) is not None:
            e[k] = float(extents[k])

    step_x = (e["max_x"] - e["min_x"]) / (cols - 1) if cols > 1 else 10.0
    step_y = (e["max_y"] - e["min_y"]) / (rows_n - 1) if rows_n > 1 else 10.0

    flat = [v for row in grid for v in row]
    mean = sum(flat) / len(flat)
    max_abs = max(abs(v - mean) for v in flat)
    lo, hi = min(flat), max(flat)

    out = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="%g" height="%g" '
        'viewBox="0 0 %g %g">' % (BED_W, BED_H, BED_W, BED_H),
        '<rect width="%g" height="%g" fill="#1b1d21"/>' % (BED_W, BED_H),
    ]

    # Mesh row 0 is the FRONT of the bed and SVG y grows downward, so flip y.
    for r in range(rows_n):
        for c in range(cols):
            cx = e["min_x"] + c * step_x + PLATE_DX
            cy = e["min_y"] + r * step_y + PLATE_DY
            out.append(
                '<rect x="%.2f" y="%.2f" width="%.2f" height="%.2f" fill="%s" opacity="0.85"/>'
                % (cx - step_x / 2, BED_H - (cy + step_y / 2), step_x, step_y,
                   _colour(grid[r][c] - mean, max_abs)))

    for x in range(0, int(BED_W) + 1, 50):
        out.append('<line x1="%d" y1="0" x2="%d" y2="%g" stroke="#fff" '
                   'stroke-opacity="0.18" stroke-width="0.4"/>' % (x, x, BED_H))
    for y in range(0, int(BED_H) + 1, 50):
        out.append('<line x1="0" y1="%d" x2="%g" y2="%d" stroke="#fff" '
                   'stroke-opacity="0.18" stroke-width="0.4"/>' % (y, BED_W, y))

    # Outline the probed region: outside it nothing was measured, and the
    # slicer should not imply otherwise.
    out.append(
        '<rect x="%.2f" y="%.2f" width="%.2f" height="%.2f" fill="none" stroke="#fff" '
        'stroke-opacity="0.5" stroke-width="0.8" stroke-dasharray="3 2"/>'
        % (e["min_x"] - step_x / 2 + PLATE_DX,
           BED_H - (e["max_y"] + step_y / 2 + PLATE_DY),
           (e["max_x"] - e["min_x"]) + step_x,
           (e["max_y"] - e["min_y"]) + step_y))

    out.append('<text x="4" y="10" font-family="sans-serif" font-size="7" fill="#e8edf5">'
               'bed mesh %dx%d%s - span %.3fmm (blue low / red high, vs mean)</text>'
               % (cols, rows_n, (" - " + ts[:10]) if ts else "", hi - lo))
    out.append('<text x="4" y="%g" font-family="sans-serif" font-size="6" fill="#9aa3b2">'
               'dashed = probed region, plate X%.0f-%.0f Y%.0f-%.0f; outside it nothing was measured</text>'
               % (BED_H - 4, e["min_x"] + PLATE_DX, e["max_x"] + PLATE_DX,
                  e["min_y"] + PLATE_DY, e["max_y"] + PLATE_DY))
    out.append("</svg>")
    return "\n".join(out)


def update_from_payload(mesh: Optional[Dict[str, Any]], path: str = "") -> Optional[str]:
    """Write the texture for a pushed mesh. Returns the path, or None.

    Never raises: a texture is a convenience, and failing to write one must not
    turn a successful print report into an error.
    """
    if not mesh or not mesh.get("grid"):
        return None
    dest = path or DEFAULT_PATH
    try:
        svg = render(mesh["grid"], mesh, mesh.get("ts", ""))
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        tmp = dest + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(svg)
        os.replace(tmp, dest)   # atomic: Orca never sees a half-written file
        return dest
    except Exception as exc:  # noqa: BLE001
        print("[bed_texture] could not write %s: %s" % (dest, exc), flush=True)
        return None
