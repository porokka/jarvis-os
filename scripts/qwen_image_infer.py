#!/usr/bin/env python3
"""
Standalone Qwen-Image-2.1 inference script — runs inside the isolated
qwen_image_env venv (torch + diffusers only live there, kept out of
jarvis-os's main Python env). Invoked as a one-shot subprocess by
skills/qwen_image.py: model loads, generates one image, exits — VRAM
is fully released when the process exits, no persistent server to
manage.
"""
import argparse
import sys
from pathlib import Path

import torch
from PIL import Image
from diffusers import QwenImage21Pipeline

MODEL_ID = "Qwen/Qwen-Image-2.1"


def load_pipeline() -> QwenImage21Pipeline:
    pipe = QwenImage21Pipeline.from_pretrained(MODEL_ID, torch_dtype=torch.bfloat16)
    try:
        pipe = pipe.to("cuda")
    except torch.cuda.OutOfMemoryError:
        print("[qwen_image_infer] CUDA OOM on full load, falling back to CPU offload", file=sys.stderr)
        pipe.enable_model_cpu_offload()
    return pipe


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", required=True, choices=["generate", "edit"])
    ap.add_argument("--prompt", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--input", nargs="*", default=[])
    ap.add_argument("--width", type=int, default=1664)
    ap.add_argument("--height", type=int, default=1664)
    ap.add_argument("--steps", type=int, default=40)
    ap.add_argument("--seed", type=int, default=None)
    args = ap.parse_args()

    pipe = load_pipeline()
    generator = torch.Generator("cuda").manual_seed(args.seed) if args.seed is not None else None

    if args.mode == "generate":
        result = pipe(
            prompt=args.prompt,
            width=args.width,
            height=args.height,
            num_inference_steps=args.steps,
            generator=generator,
        )
    else:
        if not args.input:
            print("edit mode requires --input", file=sys.stderr)
            sys.exit(1)
        images = [Image.open(p).convert("RGB") for p in args.input]
        result = pipe(
            prompt=args.prompt,
            image=images if len(images) > 1 else images[0],
            num_inference_steps=args.steps,
            generator=generator,
        )

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    result.images[0].save(out_path)
    print(f"OK {out_path}")


if __name__ == "__main__":
    main()
