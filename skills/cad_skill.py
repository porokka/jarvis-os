# skills/cad_skill.py
"""
JARVIS Skill — Parametric CAD via OpenSCAD.

Turns a text description (optionally seeded by a photo) into an OpenSCAD
model, renders preview images from a few fixed angles, and exports an STL.

Photo -> STL here is NOT 3D reconstruction -- OpenSCAD can't do that, and
neither can this skill. Instead the local vision model (llama.cpp gemma, the
same server skills/raamat_receipt_capture.py hits) looks at the photo and
writes a geometric description -- rough shape, mm dimensions, symmetry,
features -- which then goes through the same text-to-OpenSCAD path as a
typed description. Good for boxy/mechanical parts (brackets, mounts,
housings); poor for organic/freeform shapes, since it's still primitive-
based parametric CAD, not a mesh reconstruction. Say so if asked for the
latter -- that needs a different tool (photogrammetry / image-to-3D ML),
not this skill.

Follows the runtime loader contract (SKILL_NAME / SKILL_DESCRIPTION / TOOLS /
TOOL_MAP / KEYWORDS / SKILL_META) used by scripts/plan_runner.py and the
ReAct server -- see skills/skill_builder.py's CONTRACT for the rules.

Prerequisite: `sudo apt install openscad` in WSL2 (not verified installed by
this change -- this was written from another machine with no WSL access;
check `openscad --version` before relying on it, and treat the CAMERA_VIEWS
angles below as a first guess to confirm against a real render).
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional

SKILL_NAME = "cad"
SKILL_DESCRIPTION = (
    "Generate 3D-printable parts with OpenSCAD: describe a shape (optionally from "
    "a photo) and get back preview renders plus an STL. Use for: 'model a bracket', "
    "'make an STL of this part', 'design a mount', 'turn this photo into a 3D model'."
)

PROJECT_ROOT = Path(os.getenv("JARVIS_ROOT", "/mnt/e/coding/jarvis-os"))
OUTPUT_DIR = PROJECT_ROOT / "outputs" / "cad"

LLAMA_CPP_HOST = os.environ.get("LLAMA_CPP_HOST", "http://127.0.0.1:8091").rstrip("/")
OLLAMA_HOST = os.environ.get("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
MODELS_CONFIG_FILE = PROJECT_ROOT / "config" / "models-config.json"
CLOUD_LLM_CONFIG_FILE = PROJECT_ROOT / "config" / "cloud_llm.json"

# OpenSCAD's own startup default view is rotx=55, rotz=25 -- that's "iso"
# below and is documented/reliable. front/top are a best-effort guess at the
# gimbal convention; confirm on the first real render and tweak here if a
# view looks off -- this is the one knob meant to be hand-tuned later.
CAMERA_VIEWS = {
    "iso": "0,0,0,55,0,25,0",
    "front": "0,0,0,90,0,0,0",
    "top": "0,0,0,0,0,0,0",
}

_SCAD_FENCE_RE = re.compile(r"```(?:scad|openscad)?\s*(.*?)```", re.DOTALL)


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")
    return (s or "model")[:40]


def _code_model() -> str:
    try:
        cfg = json.loads(MODELS_CONFIG_FILE.read_text(encoding="utf-8"))
        return cfg.get("models", {}).get("code") or "qwen3.6:27b"
    except Exception:
        return "qwen3.6:27b"


def _ollama_generate(prompt: str, system: str, model: str) -> str:
    payload = json.dumps({
        "model": model,
        "prompt": prompt,
        "system": system,
        "stream": False,
        "options": {"num_predict": 2000, "temperature": 0.2},
    }).encode("utf-8")
    req = urllib.request.Request(
        f"{OLLAMA_HOST}/api/generate",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=180) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data.get("response", "").strip()


def _cloud_generate(prompt: str, system: str) -> Optional[str]:
    """Explicit cloud path via config/cloud_llm.json's anthropic key. Returns
    None only if no key is configured there -- callers surface that as an
    error rather than silently rerouting to local, since provider='cloud' is
    an explicit choice."""
    try:
        cfg = json.loads(CLOUD_LLM_CONFIG_FILE.read_text(encoding="utf-8"))
        api_key = cfg.get("anthropic", {}).get("api_key", "")
    except Exception:
        api_key = ""
    if not api_key:
        return None

    model = cfg.get("anthropic", {}).get("model") or "claude-sonnet-4-20250514"
    body = json.dumps({
        "model": model,
        "max_tokens": 4000,
        "system": system,
        "messages": [{"role": "user", "content": prompt}],
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=body,
        headers={
            "Content-Type": "application/json",
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
        },
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data["content"][0]["text"]


def _generate_scad(spec: str, provider: str) -> str:
    system = (
        "You are a CAD engineer writing OpenSCAD code. Model exactly what is "
        "described, in millimetres, centered at the origin, using named "
        "variables at the top for every dimension so it stays easy to tweak. "
        "Respond with ONLY valid OpenSCAD code -- no markdown fences, no "
        "explanation before or after the code."
    )
    prompt = f"Model this part in OpenSCAD:\n\n{spec}"

    if provider == "cloud":
        text = _cloud_generate(prompt, system)
        if text is None:
            raise RuntimeError(
                "provider=cloud requested but config/cloud_llm.json has no anthropic api_key"
            )
    else:
        text = _ollama_generate(prompt, system, _code_model())

    match = _SCAD_FENCE_RE.search(text)
    code = match.group(1).strip() if match else text.strip()
    if not code:
        raise RuntimeError("code model returned no OpenSCAD code")
    return code


def _vision_describe(image_b64: str, hint: str = "") -> str:
    """Ask the local vision model for a CAD-oriented geometric description of
    a photographed object -- shape, approximate mm dimensions, symmetry,
    features, holes. This is feature extraction, not 3D reconstruction: the
    result feeds the same text-to-OpenSCAD path a typed description would."""
    prompt = (
        "This photo shows a physical object to model as a parametric 3D part. "
        "Describe it precisely enough for a CAD engineer to reproduce in OpenSCAD: "
        "overall shape (decompose into boxes/cylinders/spheres and boolean ops if "
        "helpful), estimated dimensions in millimetres, symmetry, holes, fillets, "
        "wall thickness. If no scale reference is visible, give proportions and "
        "flag that absolute size is a guess. Plain text, no markdown."
    )
    if hint:
        prompt += f"\n\nAdditional context from the user: {hint}"

    payload = json.dumps({
        "model": "gemma",
        "messages": [{
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"}},
                {"type": "text", "text": prompt},
            ],
        }],
        "temperature": 0.2,
        "stream": False,
    }).encode("utf-8")

    req = urllib.request.Request(
        f"{LLAMA_CPP_HOST}/v1/chat/completions",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=90) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return (data.get("choices") or [{}])[0].get("message", {}).get("content", "").strip()


def _run_openscad(args: List[str], timeout: int = 120) -> None:
    r = subprocess.run(["openscad", *args], capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f"openscad failed: {r.stderr.strip()[:500]}")


def _render(scad_path: Path, out_dir: Path) -> Dict[str, str]:
    """Export STL + a fixed set of preview PNGs. Raises if the openscad CLI
    isn't installed or the generated code doesn't compile -- callers should
    surface that message as-is, it names the OpenSCAD syntax error directly."""
    result: Dict[str, str] = {}

    stl_path = out_dir / "model.stl"
    _run_openscad(["-o", str(stl_path), str(scad_path)])
    result["stl"] = str(stl_path)

    for view, camera in CAMERA_VIEWS.items():
        png_path = out_dir / f"preview_{view}.png"
        _run_openscad([
            "-o", str(png_path),
            "--imgsize=1024,768",
            "--autocenter", "--viewall",
            f"--camera={camera}",
            "--render",
            str(scad_path),
        ])
        result[f"preview_{view}"] = str(png_path)

    return result


def exec_cad_generate(
    description: str = "",
    image_path: str = "",
    name: str = "",
    provider: str = "auto",
    refine: str = "no",
) -> str:
    """Generate an OpenSCAD model from a text description and/or a photo,
    render preview images, and export an STL."""
    if not description and not image_path:
        return "Give either a description or an image_path (or both)."

    spec = description
    if image_path:
        img_file = Path(image_path)
        if not img_file.exists():
            return f"Image not found: {image_path}"
        image_b64 = base64.b64encode(img_file.read_bytes()).decode("ascii")
        try:
            vision_desc = _vision_describe(image_b64, hint=description)
        except Exception as e:
            return f"Vision extraction failed ({e}) -- is the llama.cpp server up at {LLAMA_CPP_HOST}?"
        spec = f"{vision_desc}\n\nUser notes: {description}" if description else vision_desc

    if name:
        base = name
    elif description:
        base = description
    elif image_path:
        base = Path(image_path).stem
    else:
        base = "model"

    slug = _slug(base)
    ts = time.strftime("%Y%m%d_%H%M%S")
    out_dir = OUTPUT_DIR / f"{slug}_{ts}"
    out_dir.mkdir(parents=True, exist_ok=True)

    try:
        code = _generate_scad(spec, provider)
    except Exception as e:
        return f"OpenSCAD code generation failed: {e}"

    scad_path = out_dir / "model.scad"
    scad_path.write_text(code, encoding="utf-8")

    try:
        rendered = _render(scad_path, out_dir)
    except Exception as e:
        return (
            f"Generated {scad_path} but rendering failed: {e}\n"
            f"Fix the .scad by hand, or re-run cad_generate after adjusting the description."
        )

    if refine.lower() in ("yes", "true", "1") and image_path:
        try:
            compare_b64 = base64.b64encode(Path(rendered["preview_iso"]).read_bytes()).decode("ascii")
            feedback = _vision_describe(
                compare_b64,
                hint=(
                    "This is a render of an attempt to model the object from the original "
                    f"photo. Original spec: {spec}\nCompare the render to that spec -- what's "
                    "wrong or missing? If it's close enough, reply exactly MATCH."
                ),
            )
            if "MATCH" not in feedback.upper():
                code2 = _generate_scad(f"{spec}\n\nPrevious attempt feedback: {feedback}", provider)
                scad_path.write_text(code2, encoding="utf-8")
                rendered = _render(scad_path, out_dir)
                rendered["refine_feedback"] = feedback
        except Exception as e:
            rendered["refine_error"] = str(e)

    lines = [f"Model generated in {out_dir}:"]
    for key, path in rendered.items():
        lines.append(f"  {key}: {path}")
    return "\n".join(lines)


def exec_cad_render(scad_code: str, name: str = "") -> str:
    """Render+export an existing OpenSCAD snippet directly, skipping generation."""
    if not scad_code.strip():
        return "scad_code is empty."

    slug = _slug(name or "model")
    ts = time.strftime("%Y%m%d_%H%M%S")
    out_dir = OUTPUT_DIR / f"{slug}_{ts}"
    out_dir.mkdir(parents=True, exist_ok=True)

    scad_path = out_dir / "model.scad"
    scad_path.write_text(scad_code, encoding="utf-8")

    try:
        rendered = _render(scad_path, out_dir)
    except Exception as e:
        return f"Wrote {scad_path} but rendering failed: {e}"

    lines = [f"Rendered in {out_dir}:"]
    for key, path in rendered.items():
        lines.append(f"  {key}: {path}")
    return "\n".join(lines)


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "cad_generate",
            "description": (
                "Generate a 3D-printable part from a text description and/or a photo. "
                "Writes OpenSCAD code, renders preview PNGs (iso/front/top), and exports "
                "an STL. For a photo, a local vision model first writes a geometric "
                "description (shape, mm dimensions, features) which then drives the same "
                "text-to-CAD path -- this reconstructs primitive/mechanical shapes, not "
                "organic/freeform ones."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "description": {
                        "type": "string",
                        "description": "What to model, in plain English (dimensions, features, etc.)",
                    },
                    "image_path": {
                        "type": "string",
                        "description": "Path to a photo of the object to model (optional)",
                    },
                    "name": {
                        "type": "string",
                        "description": "Short name for the output folder (optional, derived otherwise)",
                    },
                    "provider": {
                        "type": "string",
                        "enum": ["auto", "local", "cloud"],
                        "description": "Code-gen backend: local Ollama coder model (auto/local) or cloud Claude via config/cloud_llm.json (cloud)",
                    },
                    "refine": {
                        "type": "string",
                        "description": "yes/no -- after the first render, ask the vision model to compare against the photo and try one more pass (only useful with image_path)",
                    },
                },
                "required": [],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cad_render",
            "description": "Render an existing OpenSCAD code snippet directly: exports preview PNGs and an STL without any AI generation step.",
            "parameters": {
                "type": "object",
                "properties": {
                    "scad_code": {"type": "string", "description": "Full OpenSCAD source code"},
                    "name": {"type": "string", "description": "Short name for the output folder"},
                },
                "required": ["scad_code"],
                "additionalProperties": False,
            },
        },
    },
]

TOOL_MAP = {
    "cad_generate": exec_cad_generate,
    "cad_render": exec_cad_render,
}

KEYWORDS = {
    "cad_generate": [
        "model this", "make an stl", "3d model", "openscad", "design a part",
        "make a bracket", "cad model", "stl from photo", "photo to stl",
        "3d print this", "design a mount",
    ],
    "cad_render": ["render scad", "render openscad", "export stl", "compile scad"],
}

SKILL_META = {
    "intent_aliases": ["cad", "openscad", "3d model", "stl"],
    "keywords": ["cad", "openscad", "stl", "3d model", "3d print", "bracket", "mount"],
    "route": "reason",
    "tools": {
        "cad_generate": {
            "intent_aliases": ["model this", "make an stl", "photo to stl", "design a part"],
            "direct_match": ["make an stl of", "model this in openscad", "turn this photo into a 3d model"],
            "route": "reason",
        },
        "cad_render": {
            "intent_aliases": ["render this scad", "export stl"],
            "route": "reason",
        },
    },
}
