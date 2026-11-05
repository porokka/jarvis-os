"""
JARVIS Skill — Qwen-Image-2.1 local image generation and editing.

Replaces the ComfyUI/FLUX skill (flux.py, now disabled in
config/skills.json): a single diffusers pipeline (QwenImage21Pipeline)
handles both text-to-image generation and image editing, so there's
no ComfyUI process or workflow JSON to manage. Inference runs in an
isolated venv (qwen_image_env, its own torch/diffusers) as a one-shot
subprocess via scripts/qwen_image_infer.py, keeping those heavy deps
out of jarvis-os's main Python env.
"""

import base64
import json
import os
import subprocess
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Optional

SKILL_NAME = "qwen_image"
SKILL_DESCRIPTION = "Qwen-Image-2.1 local image generation and editing — text to image, and edit an existing photo by prompt"

VAULT_DIR = Path("/mnt/d/Jarvis_vault") if os.name != "nt" else Path("D:/Jarvis_vault")
IMAGES_DIR = VAULT_DIR / "Daily" / "images"
JARVIS_DIR = Path(__file__).parent.parent
VENV_PYTHON = JARVIS_DIR / "qwen_image_env" / "bin" / "python"
INFER_SCRIPT = JARVIS_DIR / "scripts" / "qwen_image_infer.py"
OLLAMA_HOST = "http://localhost:11434"
MODEL_CONFIG_FILE = JARVIS_DIR / "config" / "models-config.json"

# Must match the HF_HOME redirect used elsewhere off the WSL virtual disk
# (see vault note on the WSL disk-full crash) — set here too since a
# subprocess launched outside a systemd --user session won't inherit
# ~/.config/environment.d automatically.
HF_HOME = os.environ.get("JARVIS_HF_HOME", "/mnt/e/hf_cache")


def _load_model_config() -> dict:
    try:
        return json.loads(MODEL_CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _get_small_runtime_model() -> str:
    cfg = _load_model_config()
    models = cfg.get("models", {}) if isinstance(cfg, dict) else {}
    return models.get("live") or models.get("fast") or "gemma4:e4b"


def _ollama_model(model: str, keep_alive: int = -1):
    try:
        payload = json.dumps({"model": model, "prompt": "", "keep_alive": keep_alive}).encode("utf-8")
        req = urllib.request.Request(
            f"{OLLAMA_HOST}/api/generate", data=payload,
            headers={"Content-Type": "application/json"},
        )
        urllib.request.urlopen(req, timeout=30)
    except Exception:
        pass


def _swap_to_mini():
    """Unload the big Ollama models sharing the 3090 so the diffusion
    pipeline has room to load. Next real chat request reloads them lazily
    — same pattern flux.py used for ComfyUI."""
    small_model = _get_small_runtime_model()
    print("[QWEN_IMAGE] Swapping to small runtime model...")
    for model in ["qwen3.6:27b", "qwen3:14b"]:
        if model != small_model:
            _ollama_model(model, keep_alive=0)
    time.sleep(2)
    _ollama_model(small_model, keep_alive=-1)
    print(f"[QWEN_IMAGE] Small runtime model loaded: {small_model}")


def _enhance_prompt(user_prompt: str) -> str:
    import re
    system = (
        "You are an expert image prompt engineer for Qwen-Image AI generation. "
        "Rewrite the user's rough description into a detailed, high-quality prompt. "
        "Include: subject, art style, lighting, composition, camera angle, color palette, mood. "
        "Under 150 words. Output ONLY the enhanced prompt, nothing else."
    )
    payload = json.dumps({
        "model": "qwen3.6:27b", "prompt": user_prompt, "system": system,
        "stream": False, "options": {"num_predict": 500},
    }).encode("utf-8")
    try:
        req = urllib.request.Request(
            f"{OLLAMA_HOST}/api/generate", data=payload,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        enhanced = data.get("response", "").strip()
        if "<think>" in enhanced:
            enhanced = re.sub(r"<think>.*?</think>", "", enhanced, flags=re.DOTALL).strip()
        return enhanced or user_prompt
    except Exception as e:
        print(f"[QWEN_IMAGE] Prompt enhancement failed: {e}")
        return user_prompt


def _run_infer(mode: str, prompt: str, output_path: Path, input_paths=None,
               width: int = 1664, height: int = 1664, steps: int = 40,
               timeout: int = 900) -> Optional[str]:
    """Run the isolated-venv inference script. Returns an error string on
    failure, or None on success."""
    args = [
        str(VENV_PYTHON), str(INFER_SCRIPT),
        "--mode", mode,
        "--prompt", prompt,
        "--output", str(output_path),
        "--width", str(width),
        "--height", str(height),
        "--steps", str(steps),
    ]
    if input_paths:
        args += ["--input"] + [str(p) for p in input_paths]

    env = dict(os.environ)
    env["HF_HOME"] = HF_HOME

    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return "Generation timed out."
    if result.returncode != 0:
        print(f"[QWEN_IMAGE] infer stderr: {result.stderr[-2000:]}")
        return f"Qwen-Image error: {result.stderr.strip()[-300:] or 'unknown failure'}"
    return None


def exec_generate_image(prompt: str, enhance: str = "yes", width: int = 1664, height: int = 1664) -> str:
    enhanced = _enhance_prompt(prompt) if enhance.lower() in ("yes", "true", "1", "") else prompt

    _swap_to_mini()

    IMAGES_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = IMAGES_DIR / f"jarvis_qwen_{ts}.png"

    err = _run_infer("generate", enhanced, out_path, width=width, height=height)
    if err:
        return err
    return f"Image generated: {out_path.name}\nPath: {out_path}\nPrompt: {enhanced[:100]}..."


def exec_edit_image(image_path: str, prompt: str) -> Optional[str]:
    """Edit an existing image with a prompt. Returns the output image path,
    or None on failure."""
    _swap_to_mini()
    IMAGES_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = IMAGES_DIR / f"jarvis_qwen_edit_{ts}.png"

    err = _run_infer("edit", prompt, out_path, input_paths=[image_path])
    if err:
        print(f"[QWEN_IMAGE] edit failed: {err}")
        return None
    return str(out_path)


# Trigger phrases that mark a Telegram photo caption as an edit instruction
# rather than a plain "what is this" question — kept simple/keyword-based,
# same philosophy as raamat_receipt_capture.py's looks_like_receipt_request.
_EDIT_KEYWORDS = (
    "edit this", "edit the image", "edit photo", "change the", "change this",
    "make the", "make this", "replace the", "remove the", "add a", "add an",
    "turn this into", "turn it into", "put a", "recolor", "colorize",
    "convert to", "make it look like", "photoshop", "retouch",
)


def looks_like_edit_request(user_text: str) -> bool:
    lowered = (user_text or "").lower()
    return any(kw in lowered for kw in _EDIT_KEYWORDS)


def try_edit_image(image_b64: str, user_text: str = "") -> Optional[str]:
    """Given a Telegram photo + caption, edit it if the caption reads as an
    edit instruction. Returns the local output image path on success, or
    None if this wasn't an edit request or the edit failed — callers should
    fall back to their normal photo handling (vision-describe) in that
    case, same contract as try_capture_receipt."""
    if not looks_like_edit_request(user_text):
        return None

    tmp_dir = Path("/tmp/jarvis_qwen_edit")
    tmp_dir.mkdir(parents=True, exist_ok=True)
    in_path = tmp_dir / f"in_{int(time.time() * 1000)}.png"
    in_path.write_bytes(base64.b64decode(image_b64))

    return exec_edit_image(str(in_path), user_text)


def exec_qwen_image(action: str, prompt: str = "", enhance: str = "yes",
                     width: int = 1664, height: int = 1664, async_mode: str = "no") -> str:
    action = action.lower().strip()
    if action in ("generate", "create", "make"):
        if not prompt:
            return "Please provide a prompt."
        if async_mode.lower() in ("yes", "true", "1"):
            threading.Thread(
                target=exec_generate_image, args=(prompt, enhance, width, height), daemon=True
            ).start()
            return json.dumps({
                "status": "started",
                "message": "Image generation started.",
                "prompt": prompt,
            }, ensure_ascii=False)
        return exec_generate_image(prompt, enhance, width, height)
    return f"Unknown action: {action}"


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "qwen_image",
            "description": (
                "Generate images locally using Qwen-Image-2.1 (text to image). "
                "To edit an existing photo, send it in Telegram with the edit "
                "instruction as the caption instead of calling this tool."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "description": "Action: generate"},
                    "prompt": {"type": "string", "description": "Image description for generation"},
                    "enhance": {"type": "string", "description": "Enhance prompt with AI? 'yes' (default) or 'no'"},
                    "width": {"type": "integer", "description": "Image width (default 1664)"},
                    "height": {"type": "integer", "description": "Image height (default 1664)"},
                    "async_mode": {"type": "string", "description": "Run generation in background? yes or no"},
                },
                "required": ["action"],
            },
        },
    },
]

TOOL_MAP = {"qwen_image": exec_qwen_image}

KEYWORDS = {
    "qwen_image": [
        "generate image", "create image", "make image", "draw", "picture",
        "photo", "illustration", "render", "image", "cartoon", "artwork",
    ],
}

# Bare, single-word signals kept deliberately broad ("image", "cartoon",
# "artwork") so natural phrasing with words in between the verb and noun
# ("create a cartoon image of X", "make me an image showing X") still
# matches — the old phrase-only list ("create image", "draw image", ...)
# required an exact contiguous substring and missed these, letting the
# request fall through to the code-plan pipeline instead. See the
# direct_tools_for_text guard in react_server.py for the other half of
# this fix (2026-09-23, "create cartoon image of roger rabbit" incident).
SKILL_META = {
    "intent_aliases": [
        "image generation", "generate image", "create image", "make image",
        "draw image", "picture", "illustration", "render", "edit image",
        "edit photo", "image", "cartoon",
    ],
    "keywords": [
        "generate image", "create image", "make image", "draw", "draw image",
        "picture", "photo", "illustration", "render", "image generator",
        "text to image", "edit image", "edit photo", "image", "cartoon", "artwork",
    ],
    "route": "reason",
    "tools": {
        "qwen_image": {
            "intent_aliases": [
                "generate image", "create image", "make image", "draw image",
                "image", "cartoon",
            ],
            "keywords": [
                "generate image", "create image", "make image", "draw",
                "draw image", "picture", "photo", "illustration", "render",
                "text to image", "image", "cartoon", "artwork",
            ],
            "direct_match": ["generate image", "create image", "make image", "draw image", "text to image"],
            "route": "reason",
        }
    },
}
