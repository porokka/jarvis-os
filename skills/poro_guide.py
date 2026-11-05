"""
JARVIS Skill — Poro-Guide demo (self-guided walking-tour app), built on top
of jarvis-os's own local infra rather than new paid APIs/infra.

De-risks the actual product idea (curated POI routes -> geofence-triggered
audio narration, see Projects/PoroGuide in the vault for the full spec)
without needing the React Native client, Google Maps/Routes/Places APIs, or
Postgres+PostGIS yet:
  - Storage:   JSON files in the vault (Projects/PoroGuide/tours/*.json) —
               fine at demo scale (a handful of tours, dozens of POIs).
  - LLM:       jarvis's own Ollama (fast route model), not OpenAI.
  - TTS:       HTTP call to the already-running chatterbox_server.py
               (:5200, jarvis-chatterbox.service) — not ElevenLabs, and NOT
               chatterbox_skill's synthesize()/synthesize_to_file() either:
               those load the model in-process, which duplicates a whole
               second copy of it on the GPU alongside the already-warm
               server. Found live 2026-08-24 — that redundant load ran for
               10+ minutes competing for VRAM before being killed; calling
               the running server's /tts/speak is instant by comparison.
  - Routing:   POIs are given in walking order at tour-creation time and
               triggered by straight-line (haversine) distance to the next
               untriggered POI — not real polyline-snapped route_offset_m
               (needs the Routes API + PostGIS to do properly). Good enough
               to prove out narration quality + trigger timing/pacing on a
               simulated walk; the real client build needs the full spec.

Tools:
  poro_guide_create_tour        — define a tour + its POIs (name, lat, lon)
  poro_guide_generate_narrations — Wikipedia -> LLM script -> TTS audio, per POI
  poro_guide_simulate_walk      — feed a simulated GPS path, see which
                                   narrations would fire and when (the
                                   "walk-test" the original spec calls the
                                   single biggest de-risk step — doable here
                                   without a phone or leaving the desk)
  poro_guide_get_tour           — inspect a tour's current state
"""

from __future__ import annotations

import base64
import json
import math
import os
import re
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import requests
import soundfile as sf

CHATTERBOX_URL = os.environ.get("CHATTERBOX_URL", "http://localhost:5200")

SKILL_NAME = "poro_guide"
SKILL_DESCRIPTION = (
    "Poro-Guide self-guided-tour demo: create a tour with POIs, generate "
    "real narration audio (local LLM + TTS), and simulate walking it to "
    "see which narrations trigger and when."
)

SKILL_META = {
    "route": "tools",
}

VAULT_DIR = Path(os.environ.get("VAULT_DIR", "/mnt/d/Jarvis_vault"))
TOURS_DIR = VAULT_DIR / "Projects" / "PoroGuide" / "tours"
AUDIO_DIR = VAULT_DIR / "Projects" / "PoroGuide" / "audio"

OLLAMA_URL = os.environ.get("JARVIS_OLLAMA_URL", "http://localhost:11434")
NARRATION_MODEL = os.environ.get("PORO_GUIDE_MODEL", "qwen3:14b")

MIN_WORDS = 60
MAX_WORDS = 150

# Same design KAT-Coder proposed when this was spec'd out — kept here
# rather than re-derived, since it already reasoned through the actual
# constraint (30-60s spoken) and the "regenerate per language, don't
# translate" call.
NARRATION_SYSTEM_PROMPT = f"""You are writing a spoken walking-tour narration script for a landmark,
read aloud to someone standing right in front of it.

Constraints:
- Length: {MIN_WORDS}-{MAX_WORDS} words. Count them.
- Tone: warm, specific, conversational — a knowledgeable local guide, not an encyclopedia.
- Avoid: "according to", "it is said", bare dates with no emotional weight, lists,
  direct quotes, Wikipedia lead-paragraph structure.
- Include: what this place is in one clear sentence, one vivid anchor detail
  (a number, a material, a name, a contrast), why it matters to someone standing here now.
- Output ONLY the script text — no title, no labels, no markdown.
"""


def _slugify(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _tour_path(slug: str) -> Path:
    return TOURS_DIR / f"{slug}.json"


def _load_tour(slug: str) -> Optional[Dict[str, Any]]:
    path = _tour_path(slug)
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _save_tour(tour: Dict[str, Any]) -> None:
    TOURS_DIR.mkdir(parents=True, exist_ok=True)
    _tour_path(tour["slug"]).write_text(
        json.dumps(tour, indent=2, ensure_ascii=False), encoding="utf-8"
    )


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlambda / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def _wikipedia_summary(title: str, lang: str = "en") -> Optional[str]:
    try:
        url = f"https://{lang}.wikipedia.org/api/rest_v1/page/summary/{requests.utils.quote(title)}"
        resp = requests.get(url, timeout=10, headers={"User-Agent": "PoroGuideDemo/1.0 (jarvis-os)"})
        if resp.status_code != 200:
            return None
        return resp.json().get("extract")
    except Exception:
        return None


def _ollama_chat(system: str, user: str, timeout: int = 60) -> str:
    resp = requests.post(
        f"{OLLAMA_URL}/api/chat",
        json={
            "model": NARRATION_MODEL,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "stream": False,
            "think": False,
            "options": {"temperature": 0.7},
        },
        timeout=timeout,
    )
    resp.raise_for_status()
    return (resp.json().get("message", {}) or {}).get("content", "").strip()


def _synthesize_to_file(text: str, output_path: str, language: str = "en") -> float:
    """Call the already-running chatterbox_server.py (:5200) rather than
    loading the TTS model a second time in-process. Returns duration_s."""
    resp = requests.post(
        f"{CHATTERBOX_URL}/tts/speak",
        json={"text": text, "language": language},
        timeout=120,
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("status") != "ok" or not data.get("chunks"):
        raise RuntimeError(f"chatterbox server error: {data.get('error', data)}")

    sample_rate = data["sample_rate"]
    parts = [np.frombuffer(base64.b64decode(c["audio"]), dtype=np.int16) for c in data["chunks"]]
    audio = np.concatenate(parts) if len(parts) > 1 else parts[0]
    sf.write(output_path, audio, sample_rate)
    return round(len(audio) / sample_rate, 1)


def _generate_script(name: str, source_text: str) -> str:
    user = f"Landmark: {name}\n\nSource material:\n{source_text or 'No source text available — write from general knowledge, staying factual and brief.'}"
    script = _ollama_chat(NARRATION_SYSTEM_PROMPT, user)
    word_count = len(script.split())
    # One correction pass if badly out of range — mirrors the retry loop
    # KAT-Coder's pipeline design used, minus the multi-attempt loop (demo
    # scale doesn't need it).
    if word_count < MIN_WORDS or word_count > MAX_WORDS * 1.3:
        user += f"\n\nYour script was {word_count} words. Rewrite to be {MIN_WORDS}-{MAX_WORDS} words, same content."
        script = _ollama_chat(NARRATION_SYSTEM_PROMPT, user)
    return script


def exec_poro_guide_create_tour(args: Dict[str, Any] | None = None, **kwargs: Any) -> Dict[str, Any]:
    args = {**(args or {}), **kwargs}
    title = str(args.get("title", "")).strip()
    pois = args.get("pois") or []
    if not title or not isinstance(pois, list) or len(pois) < 1:
        return {"ok": False, "speech": "Need a title and at least one POI ({name, lat, lon}).", "error": "missing_args"}

    slug = str(args.get("slug") or _slugify(title))
    tour_pois = []
    for i, p in enumerate(pois):
        if "name" not in p or "lat" not in p or "lon" not in p:
            return {"ok": False, "speech": f"POI {i} needs name, lat, lon.", "error": "bad_poi"}
        tour_pois.append({
            "seq": i,
            "name": p["name"],
            "lat": float(p["lat"]),
            "lon": float(p["lon"]),
            "wikipedia_title": p.get("wikipedia_title", p["name"]),
            "radius_m": float(p.get("radius_m", 60)),  # generous default — old-town GPS drift
            "script": None,
            "audio_path": None,
            "duration_s": None,
        })

    tour = {"slug": slug, "title": title, "pois": tour_pois}
    _save_tour(tour)
    return {"ok": True, "speech": f"Created tour '{title}' ({slug}) with {len(tour_pois)} POIs. Run poro_guide_generate_narrations next.", "data": tour, "error": None}


def exec_poro_guide_generate_narrations(args: Dict[str, Any] | None = None, **kwargs: Any) -> Dict[str, Any]:
    args = {**(args or {}), **kwargs}
    slug = str(args.get("slug", "")).strip()
    tour = _load_tour(slug)
    if not tour:
        return {"ok": False, "speech": f"No tour '{slug}'.", "error": "not_found"}

    AUDIO_DIR.mkdir(parents=True, exist_ok=True)

    results = []
    for poi in tour["pois"]:
        if poi.get("script") and poi.get("audio_path") and Path(poi["audio_path"]).exists():
            results.append(f"- {poi['name']}: cached, skipped")
            continue
        try:
            source = _wikipedia_summary(poi["wikipedia_title"])
            script = _generate_script(poi["name"], source)
            audio_path = str(AUDIO_DIR / f"{slug}_{poi['seq']}_{_slugify(poi['name'])}.wav")
            duration_s = _synthesize_to_file(script, audio_path)
            poi["script"] = script
            poi["audio_path"] = audio_path
            poi["duration_s"] = duration_s
            results.append(f"- {poi['name']}: {len(script.split())} words, {duration_s}s audio")
        except Exception as e:
            results.append(f"- {poi['name']}: FAILED — {e}")

    _save_tour(tour)
    return {"ok": True, "speech": f"Narrations for '{tour['title']}':\n" + "\n".join(results), "data": tour, "error": None}


def exec_poro_guide_simulate_walk(args: Dict[str, Any] | None = None, **kwargs: Any) -> Dict[str, Any]:
    """Feed a simulated GPS path (list of {lat, lon}) and replay the trigger
    engine — debounce (2 consecutive in-fence fixes), per-POI radius,
    monotonic progress (won't re-trigger something already played), skip
    if the path passes a POI without ever entering its fence. This is the
    walk-test from the original spec, run offline against a path you
    type out instead of an actual phone/route."""
    args = {**(args or {}), **kwargs}
    slug = str(args.get("slug", "")).strip()
    path = args.get("path") or []
    tour = _load_tour(slug)
    if not tour:
        return {"ok": False, "speech": f"No tour '{slug}'.", "error": "not_found"}
    if not isinstance(path, list) or len(path) < 2:
        return {"ok": False, "speech": "Need a path: list of {lat, lon} points.", "error": "bad_path"}

    pending = [dict(p, state="PENDING", in_fence_count=0) for p in tour["pois"]]
    events = []

    for step, fix in enumerate(path):
        for poi in pending:
            if poi["state"] != "PENDING":
                continue
            d = _haversine_m(fix["lat"], fix["lon"], poi["lat"], poi["lon"])
            if d <= poi["radius_m"]:
                poi["in_fence_count"] += 1
                if poi["in_fence_count"] >= 2:
                    poi["state"] = "TRIGGERED"
                    events.append({
                        "step": step, "poi": poi["name"], "distance_m": round(d, 1),
                        "script_preview": (poi.get("script") or "(no narration generated yet)")[:200],
                        "duration_s": poi.get("duration_s"),
                    })
            else:
                poi["in_fence_count"] = 0

    skipped = [p["name"] for p in pending if p["state"] == "PENDING"]
    lines = [f"Walk simulated: {len(path)} GPS fixes, {len(events)}/{len(tour['pois'])} narrations triggered."]
    for e in events:
        lines.append(f"  [{e['step']}] {e['poi']} ({e['distance_m']}m) — {e['script_preview']}")
    if skipped:
        lines.append(f"Never triggered (path didn't enter their fence): {', '.join(skipped)}")

    return {"ok": True, "speech": "\n".join(lines), "data": {"events": events, "skipped": skipped}, "error": None}


def exec_poro_guide_get_tour(args: Dict[str, Any] | None = None, **kwargs: Any) -> Dict[str, Any]:
    args = {**(args or {}), **kwargs}
    slug = str(args.get("slug", "")).strip()
    tour = _load_tour(slug)
    if not tour:
        return {"ok": False, "speech": f"No tour '{slug}'.", "error": "not_found"}
    return {"ok": True, "speech": f"Tour '{tour['title']}': {len(tour['pois'])} POIs.", "data": tour, "error": None}


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "poro_guide_create_tour",
            "description": "Create a Poro-Guide demo tour with an ordered list of POIs (landmarks).",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "slug": {"type": "string", "description": "Optional — derived from title if omitted"},
                    "pois": {
                        "type": "array",
                        "description": "Ordered list of {name, lat, lon, wikipedia_title?, radius_m?}",
                        "items": {"type": "object"},
                    },
                },
                "required": ["title", "pois"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "poro_guide_generate_narrations",
            "description": "Generate real narration scripts + TTS audio for every POI in a tour that doesn't have one yet.",
            "parameters": {
                "type": "object",
                "properties": {"slug": {"type": "string"}},
                "required": ["slug"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "poro_guide_simulate_walk",
            "description": "Simulate walking a Poro-Guide tour along a GPS path and see which narrations would trigger.",
            "parameters": {
                "type": "object",
                "properties": {
                    "slug": {"type": "string"},
                    "path": {"type": "array", "description": "List of {lat, lon} GPS fixes in walking order", "items": {"type": "object"}},
                },
                "required": ["slug", "path"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "poro_guide_get_tour",
            "description": "Inspect a Poro-Guide tour's current state (POIs, narrations generated so far).",
            "parameters": {
                "type": "object",
                "properties": {"slug": {"type": "string"}},
                "required": ["slug"],
                "additionalProperties": False,
            },
        },
    },
]

TOOL_MAP = {
    "poro_guide_create_tour": exec_poro_guide_create_tour,
    "poro_guide_generate_narrations": exec_poro_guide_generate_narrations,
    "poro_guide_simulate_walk": exec_poro_guide_simulate_walk,
    "poro_guide_get_tour": exec_poro_guide_get_tour,
}

KEYWORDS = {
    "poro_guide_create_tour": ["poro guide", "walking tour", "self guided tour", "create tour"],
    "poro_guide_generate_narrations": ["generate narration", "narration audio", "poro guide audio"],
    "poro_guide_simulate_walk": ["simulate walk", "walk test", "poro guide walk"],
    "poro_guide_get_tour": ["poro guide tour", "show tour"],
}
