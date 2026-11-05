#!/usr/bin/env python3
"""
JARVIS GPU Broker — single source of truth for VRAM eviction/restore.

The RTX 3090 (24 GB) holds gemma4-E4B vision (llama.cpp, ~10 GB, :8091) plus
whatever Ollama has resident. Loading a big model (26B/30B/coder) alongside
both can OOM ("llama runner process has terminated", Ollama HTTP 500). This
module was previously copy-pasted in agent_loop.py, plan_runner.py, and
skill_builder.py — consolidated here 2026-07-21 so there is exactly one place
to fix a bug or flip the switch off once a second GPU makes eviction obsolete.

Usage:
    from gpu_broker import recover_for_model, restore_after

    try:
        result = call_ollama(...)
    except Exception:
        freed = recover_for_model("gemma4:26B")   # unload others + maybe stop vision
        result = call_ollama(..., timeout=600)     # retry with a cold-load timeout
    finally:
        restore_after(freed)                       # always bring vision back

Env knobs:
    JARVIS_OLLAMA_URL     default http://localhost:11434
    JARVIS_VISION_UNIT    default jarvis-llama   (systemd --user unit for gemma vision)
    JARVIS_GPU_BIG_MODELS default 26b,30b,32b,coder (comma list of substrings)
    JARVIS_CODER_FREE_VRAM  "0" disables recovery entirely (no unloads, no
                            vision-stop)
    JARVIS_VISION_STOP      "0" keeps the Ollama-model unloads but never stops the
                            vision server — set automatically by gpu_assign.py once
                            vision lives on its own GPU, so a big coder loading on
                            the 3090 no longer needs to kill vision. Defaults "1".
"""
from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

OLLAMA_URL = os.getenv("JARVIS_OLLAMA_URL", "http://localhost:11434")
VISION_UNIT = os.getenv("JARVIS_VISION_UNIT", "jarvis-llama")
BIG_MODEL_MARKERS = tuple(
    s.strip().lower() for s in os.getenv("JARVIS_GPU_BIG_MODELS", "26b,30b,32b,coder").split(",")
    if s.strip()
)
EVICTION_ENABLED = os.getenv("JARVIS_CODER_FREE_VRAM", "1").strip() not in ("0", "false", "no")
# Vision-stop is a separate, finer switch: when vision has its own GPU we still
# want to unload other Ollama models to fit the coder, but must NOT stop vision.
VISION_STOP_ENABLED = os.getenv("JARVIS_VISION_STOP", "1").strip() not in ("0", "false", "no")


@dataclass
class RecoveryResult:
    unloaded: list[str] = field(default_factory=list)
    vision_stopped: bool = False

    def __bool__(self) -> bool:
        return bool(self.unloaded) or self.vision_stopped


def is_big_model(model_name: str) -> bool:
    return any(k in (model_name or "").lower() for k in BIG_MODEL_MARKERS)


def _run_systemctl_user(action: str, unit: str, timeout: int = 30) -> bool:
    env = os.environ.copy()
    env.setdefault("XDG_RUNTIME_DIR", "/run/user/%d" % os.getuid())
    try:
        return subprocess.run(["systemctl", "--user", action, unit],
                              capture_output=True, timeout=timeout, env=env).returncode == 0
    except Exception:
        return False


def ollama_ps() -> list[str]:
    """Names of models currently resident in Ollama."""
    try:
        with urllib.request.urlopen(f"{OLLAMA_URL}/api/ps", timeout=10) as r:
            return [m.get("name", "") for m in json.loads(r.read()).get("models", []) if m.get("name")]
    except Exception:
        return []


def ollama_unload(model: str, timeout: int = 30) -> bool:
    """Evict a single model immediately (keep_alive: 0)."""
    try:
        payload = json.dumps({"model": model, "keep_alive": 0}).encode()
        urllib.request.urlopen(urllib.request.Request(
            f"{OLLAMA_URL}/api/generate", data=payload,
            headers={"Content-Type": "application/json"}, method="POST"), timeout=timeout)
        return True
    except Exception:
        return False


def stop_vision(settle_secs: float = 2.0) -> bool:
    ok = _run_systemctl_user("stop", VISION_UNIT)
    if ok:
        time.sleep(settle_secs)
    return ok


def start_vision() -> bool:
    return _run_systemctl_user("start", VISION_UNIT)


def recover_for_model(target_model: str, log_prefix: str = "gpu_broker") -> RecoveryResult:
    """Free VRAM so target_model can load: unload every other resident Ollama
    model, and if the target itself is 'big' (see BIG_MODEL_MARKERS), also stop
    the gemma vision server. No-ops entirely if JARVIS_CODER_FREE_VRAM=0."""
    result = RecoveryResult()
    if not EVICTION_ENABLED:
        return result

    target_prefix = (target_model or "").split(":")[0]
    for m in ollama_ps():
        if m and not m.startswith(target_prefix):
            if ollama_unload(m):
                result.unloaded.append(m)

    if is_big_model(target_model) and VISION_STOP_ENABLED:
        result.vision_stopped = stop_vision()

    print(f"[{log_prefix}] recovery for '{target_model}': "
          f"unloaded={result.unloaded or 'none'} vision_stopped={result.vision_stopped}", flush=True)
    return result


def restore_after(result: RecoveryResult | bool, unload_model: str | None = None) -> None:
    """Always call this in a finally: block after recover_for_model().

    Pass unload_model (e.g. the coder model) when the caller is done with it for
    now and wants VRAM handed entirely back to vision — a one-off job like
    skill_builder's autobuild, as opposed to a router/coder kept warm for the
    next call."""
    stopped = result.vision_stopped if isinstance(result, RecoveryResult) else bool(result)
    if not stopped:
        return
    if unload_model:
        ollama_unload(unload_model)
        time.sleep(1)
    start_vision()
