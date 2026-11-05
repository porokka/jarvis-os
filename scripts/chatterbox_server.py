#!/usr/bin/env python3
"""
chatterbox_server.py — JARVIS Chatterbox Multilingual TTS server (:5200).

Same request/response contract as kokoro_server.py so react_server's
speak_via_kokoro() can point at either backend — needed for Finnish (and
21 other languages) since Kokoro is effectively English-only.

POST /tts/speak  {"text": "...", "language": "fi", "voice_ref": "" }
  -> {"status":"ok", "chunks":[{"audio": base64_int16_pcm, "sample_rate": N}, ...],
      "sample_rate": N, "format": "int16_pcm_base64"}

Text is split into sentences and synthesized one at a time so the FIRST
chunk (and therefore first audio) is ready well before the whole reply is
— matters for turn-taking latency on a full paragraph.

Env:
  CHATTERBOX_PORT       default 5200
  TTS_DEVICE            default cuda
  TTS_LANGUAGE          default en (per-request "language" overrides)
"""

from __future__ import annotations

import base64
import json
import os
import re
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import numpy as np

PORT = int(os.environ.get("CHATTERBOX_PORT", "5200"))
DEVICE = os.environ.get("TTS_DEVICE", "cuda")
DEFAULT_LANGUAGE = os.environ.get("TTS_LANGUAGE", "en")

_model = None
_sample_rate = 24000


def _load_model():
    global _model, _sample_rate
    if _model is not None:
        return _model
    import torch
    from chatterbox.mtl_tts import ChatterboxMultilingualTTS
    print(f"[CHATTERBOX] loading multilingual model on {DEVICE}...", flush=True)
    _model = ChatterboxMultilingualTTS.from_pretrained(device=torch.device(DEVICE))
    _sample_rate = getattr(_model, "sr", 24000)
    print(f"[CHATTERBOX] ready (sample_rate={_sample_rate})", flush=True)
    return _model


_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")

# Common abbreviations the naive split above would otherwise treat as a
# sentence end — found live 2026-08-24: "St. Olaf's Church..." split into
# "St." as its own one-word chunk, which crashed the model's generate() call
# with "max(): Expected reduction dim 1 to have non-zero size" (a near-empty
# token sequence) and took the whole request (and once, the whole service —
# core-dumped under concurrent load) down with it.
_ABBREVIATIONS = {
    "st", "mr", "mrs", "ms", "dr", "prof", "sr", "jr", "vs", "etc",
    "e.g", "i.e", "no", "vol", "fig", "approx", "ca",
}


def _split_sentences(text: str, min_words: int = 2) -> list[str]:
    raw = [s.strip() for s in _SENTENCE_SPLIT.split(text.strip()) if s.strip()]
    if not raw:
        return [text.strip()]

    # Merge forward any piece that's just an abbreviation, or any stray
    # fragment shorter than min_words for whatever other reason — the
    # abbreviation list can never be exhaustive, so this catches the rest.
    merged: list[str] = []
    pending = ""
    for part in raw:
        candidate = f"{pending} {part}".strip() if pending else part
        bare = candidate.rstrip(".!?").lower()
        is_abbrev = bare in _ABBREVIATIONS or (len(bare) <= 3 and bare.isalpha())
        if is_abbrev or len(candidate.split()) < min_words:
            pending = candidate
            continue
        merged.append(candidate)
        pending = ""
    if pending:
        if merged:
            merged[-1] = f"{merged[-1]} {pending}".strip()
        else:
            merged.append(pending)

    return merged or [text.strip()]


def _float_to_int16_b64(audio: np.ndarray) -> str:
    clipped = np.clip(audio, -1.0, 1.0)
    pcm16 = (clipped * 32767).astype(np.int16)
    return base64.b64encode(pcm16.tobytes()).decode("ascii")


def synthesize_chunks(text: str, language: str, voice_ref: str = "") -> list[dict]:
    model = _load_model()
    kwargs = {}
    if voice_ref and os.path.exists(voice_ref):
        kwargs["audio_prompt_path"] = voice_ref

    chunks = []
    for sentence in _split_sentences(text):
        try:
            wav = model.generate(sentence, language_id=language, **kwargs)
            audio = wav.squeeze().detach().cpu().numpy() if hasattr(wav, "detach") else np.asarray(wav).squeeze()
            chunks.append({"audio": _float_to_int16_b64(audio), "sample_rate": _sample_rate})
        except Exception as e:
            # One malformed sentence (the abbreviation-split case above is
            # the known one, but the split heuristic can't catch everything)
            # shouldn't lose the entire narration — skip it, keep going.
            print(f"[CHATTERBOX] sentence synthesis failed, skipping: {sentence!r} — {e}", flush=True)
    return chunks


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print(f"[CHATTERBOX] {fmt % args}", flush=True)

    def _json(self, obj: dict, code: int = 200) -> None:
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/health", "/"):
            self._json({"status": "ok", "loaded": _model is not None,
                       "sample_rate": _sample_rate, "device": DEVICE})
        else:
            self._json({"status": "error", "error": "not_found"}, 404)

    def do_POST(self):
        path = urlparse(self.path).path
        if path not in ("/speak", "/tts/speak"):
            self._json({"status": "error", "error": "not_found", "path": path}, 404)
            return
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            text = str(body.get("text") or "").strip()
            language = str(body.get("language") or DEFAULT_LANGUAGE).strip().lower()
            voice_ref = str(body.get("voice_ref") or "")

            if not text:
                self._json({"status": "error", "error": "missing text"}, 400)
                return

            chunks = synthesize_chunks(text, language, voice_ref)
            if not chunks:
                self._json({"status": "error", "error": "No audio chunks generated"}, 500)
                return

            self._json({
                "status": "ok",
                "text": text,
                "language": language,
                "chunks": chunks,
                "total_chunks": len(chunks),
                "sample_rate": chunks[0]["sample_rate"],
                "format": "int16_pcm_base64",
            })
        except Exception as e:
            self._json({"status": "error", "error": str(e),
                       "traceback": traceback.format_exc(limit=10)}, 500)


if __name__ == "__main__":
    print(f"[CHATTERBOX] starting on :{PORT} (device={DEVICE}, default_lang={DEFAULT_LANGUAGE})")
    print("  POST /tts/speak  {\"text\":\"...\", \"language\":\"fi\"}")
    _load_model()  # load at boot, not on first request
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
