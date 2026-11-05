#!/usr/bin/env python3
"""
JARVIS GPU auto-assigner — decides which GPU each inference service runs on,
at boot, based on live VRAM and each workload's footprint.

Policy: best-fit-decreasing bin-packing. The biggest workload is placed on the
smallest GPU that can still hold it; smaller workloads then fill the remaining
GPUs. In practice this keeps the big Ollama models on the 24 GB card and pushes
the always-on llama.cpp vision model onto a small card — so the 3090 no longer
has to evict/stop vision to fit the coder (see gpu_broker.py).

Two workloads today:
  - "vision"  : the llama.cpp gemma vision server (weights in /mnt/e/models/gemma4-e4b)
  - "ollama"  : the Ollama server, sized by its LARGEST configured model

Pins are emitted as GPU **UUIDs**, not indices — adding/removing a card reshuffles
CUDA indices but never the UUID.

Usage:
    python3 gpu_assign.py            # human-readable table
    python3 gpu_assign.py --shell    # eval-able exports for jarvis.sh
    python3 gpu_assign.py --json     # machine-readable assignment

Emitted shell vars (all safe to eval; empty when we can't/shouldn't pin):
    JARVIS_VISION_GPU_UUID   pin for the vision llama-server (CUDA_VISIBLE_DEVICES)
    JARVIS_OLLAMA_GPU_UUID   pin for `ollama serve`
    JARVIS_VISION_STOP       "0" when vision has its own GPU (broker must NOT stop
                             it), "1" when vision shares the big GPU (keep eviction)
"""
from __future__ import annotations

import glob
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
MODEL_CONFIG = PROJECT_DIR / "config" / "models-config.json"
VISION_MODEL_DIR = os.getenv("JARVIS_VISION_MODEL_DIR", "/mnt/e/models/gemma4-e4b")
VISION_CTX = int(os.getenv("JARVIS_VISION_CTX", "8192"))

MB = 1024 * 1024


def _run(cmd: list[str], timeout: int = 15) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except Exception:
        return ""


def query_gpus() -> list[dict]:
    """[{index, name, total_mb, free_mb, uuid}] sorted by total VRAM ascending."""
    out = _run([
        "nvidia-smi",
        "--query-gpu=index,name,memory.total,memory.free,uuid",
        "--format=csv,noheader,nounits",
    ])
    gpus = []
    for line in out.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 5:
            continue
        try:
            gpus.append({
                "index": int(parts[0]),
                "name": parts[1],
                "total_mb": int(float(parts[2])),
                "free_mb": int(float(parts[3])),
                "uuid": parts[4],
            })
        except ValueError:
            continue
    gpus.sort(key=lambda g: g["total_mb"])
    return gpus


def vision_vram_mb() -> int:
    """Estimate the vision server's VRAM: weights on disk + a KV/compute margin."""
    weights = 0
    for f in glob.glob(os.path.join(VISION_MODEL_DIR, "*.gguf")):
        try:
            weights += os.path.getsize(f)
        except OSError:
            pass
    weights_mb = weights / MB if weights else 6000  # sane fallback
    # KV cache scales with context; ~700 MB at 8192 for this model. Plus compute buffers.
    kv_mb = (VISION_CTX / 8192) * 700
    return int(weights_mb * 1.05 + kv_mb + 512)


def ollama_workload_mb() -> int:
    """Size the Ollama server by its LARGEST configured model (only one big model
    is resident at a time; the broker evicts the rest)."""
    # Names referenced in models-config.json
    wanted: set[str] = set()
    try:
        cfg = json.loads(MODEL_CONFIG.read_text(encoding="utf-8"))
        for v in {**cfg.get("models", {}), **cfg.get("skill_models", {})}.values():
            if v:
                wanted.add(str(v).lower())
        if cfg.get("planner_model"):
            wanted.add(str(cfg["planner_model"]).lower())
    except Exception:
        pass

    # Disk sizes from `ollama list` (≈ weights VRAM); take the max of wanted models.
    biggest = 0
    out = _run(["ollama", "list"])
    for line in out.strip().splitlines()[1:]:
        cols = line.split()
        if len(cols) < 3:
            continue
        name = cols[0].lower()
        # size is like "18 GB" / "9.3 GB" / "274 MB"
        try:
            size_val = float(cols[-3]) if cols[-2].upper() in ("GB", "MB") else 0
            unit = cols[-2].upper()
        except (ValueError, IndexError):
            continue
        size_mb = size_val * 1024 if unit == "GB" else size_val
        if (not wanted) or (name in wanted):
            biggest = max(biggest, size_mb)
    if not biggest:
        biggest = 18 * 1024  # assume a ~30B coder
    # KV cache + compute for a big model at moderate context.
    return int(biggest * 1.05 + 1800)


def assign(gpus: list[dict], workloads: list[tuple[str, int]]) -> dict:
    """Best-fit-decreasing. Returns {workload_name: gpu_dict|None} and over-commit flags."""
    remaining = {g["uuid"]: g["total_mb"] for g in gpus}
    placement: dict[str, dict | None] = {}
    overcommit: dict[str, bool] = {}
    # biggest workload first
    for name, need in sorted(workloads, key=lambda w: w[1], reverse=True):
        chosen = None
        # smallest GPU (gpus already sorted asc) whose remaining capacity fits
        for g in gpus:
            if remaining[g["uuid"]] >= need:
                chosen = g
                break
        if chosen is None:
            # nothing fits cleanly — co-locate on the largest GPU, flag over-commit
            chosen = gpus[-1] if gpus else None
            overcommit[name] = True
        if chosen is not None:
            remaining[chosen["uuid"]] -= need
        placement[name] = chosen
    return {"placement": placement, "overcommit": overcommit}


def compute() -> dict:
    gpus = query_gpus()
    workloads = [("vision", vision_vram_mb()), ("ollama", ollama_workload_mb())]
    needs = dict(workloads)

    if len(gpus) < 2:
        # Single GPU (or none detected): don't pin anything, keep eviction on.
        return {
            "gpus": gpus, "needs": needs, "single_gpu": True,
            "vision_uuid": "", "ollama_uuid": "",
            "vision_stop": "1",
            "placement": {}, "overcommit": {},
        }

    result = assign(gpus, workloads)
    pl = result["placement"]
    vision_gpu = pl.get("vision")
    ollama_gpu = pl.get("ollama")
    same_gpu = bool(vision_gpu and ollama_gpu and vision_gpu["uuid"] == ollama_gpu["uuid"])
    return {
        "gpus": gpus, "needs": needs, "single_gpu": False,
        "vision_uuid": vision_gpu["uuid"] if vision_gpu else "",
        "ollama_uuid": ollama_gpu["uuid"] if ollama_gpu else "",
        # Broker keeps the vision-stop step only if vision shares the big GPU.
        "vision_stop": "1" if (same_gpu or not vision_gpu) else "0",
        "placement": {k: (v["uuid"] if v else None) for k, v in pl.items()},
        "overcommit": result["overcommit"],
    }


def emit_shell(d: dict) -> str:
    lines = [
        f"export JARVIS_VISION_GPU_UUID={shlex.quote(d['vision_uuid'])}",
        f"export JARVIS_OLLAMA_GPU_UUID={shlex.quote(d['ollama_uuid'])}",
        f"export JARVIS_VISION_STOP={shlex.quote(d['vision_stop'])}",
    ]
    return "\n".join(lines)


def emit_table(d: dict) -> str:
    rows = ["JARVIS GPU assignment", "=" * 46]
    for g in d["gpus"]:
        rows.append(f"  GPU{g['index']} {g['name']:<22} {g['total_mb']:>6} MB total  {g['free_mb']:>6} MB free")
    rows.append("-" * 46)
    for wl, need in d["needs"].items():
        uuid = d["placement"].get(wl) if not d["single_gpu"] else None
        gpu = next((g for g in d["gpus"] if g["uuid"] == uuid), None)
        where = f"GPU{gpu['index']} {gpu['name']}" if gpu else ("(unpinned — all GPUs)" if d["single_gpu"] else "(none)")
        flag = "  ⚠ over-commit" if d["overcommit"].get(wl) else ""
        rows.append(f"  {wl:<8} ~{need:>6} MB  ->  {where}{flag}")
    rows.append("-" * 46)
    rows.append(f"  vision-stop eviction: {'ON (shares GPU)' if d['vision_stop'] == '1' else 'OFF (own GPU)'}")
    return "\n".join(rows)


def main(argv: list[str]) -> int:
    d = compute()
    # Persist for status/debug.
    try:
        state = Path("/tmp/jarvis")
        state.mkdir(parents=True, exist_ok=True)
        (state / "gpu_assignment.json").write_text(json.dumps(d, indent=2))
    except Exception:
        pass

    if "--shell" in argv:
        print(emit_shell(d))
    elif "--json" in argv:
        print(json.dumps(d, indent=2))
    else:
        print(emit_table(d))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
