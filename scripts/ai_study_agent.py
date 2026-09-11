#!/usr/bin/env python3
"""
ai_study_agent.py — JARVIS OS nightly AI-research pass.

Runs via systemd timer (jarvis-ai-study.timer, 02:00) or `--now`. Uses the
2-8am window — genuinely idle GPU time, no interactive chat, no gaming —
to read up on a bounded set of AI topics with the deep model that would
otherwise sit cold until morning, and remember what it found.

Per topic:
  1. web_search (skills/web.py) for recent material
  2. STUDY_MODEL synthesizes a short, grounded summary — what's actually
     relevant to this stack (jarvis-os's own agent loop, local inference,
     StockWatch's ML) gets called out explicitly, not just "AI news"
  3. Summary is embedded + upserted into Qdrant ("jarvis_ai_study") so
     memory_router picks it up in normal conversation search, and appended
     to a dated vault note

Deliberately does NOT send Telegram messages at night — nobody should get
buzzed at 3am for this. Findings surface at the next 07:30 briefing instead
(see briefing_agent.py's section_ai_study).

Config (env, all optional):
  STUDY_TOPICS        comma list, default below
  STUDY_MAX_TOPICS    cap per night, default 3 — keep bounded so this
                       reliably finishes before the 07:30 briefing
  STUDY_MODEL          default qwen3.6:27b — the same deep model used for
                       the agent loop; running this in its natural idle
                       window keeps it warm for free, no separate keep-alive
                       ping needed
"""

import argparse
import hashlib
import json
import logging
import os
import sys
from datetime import datetime
from pathlib import Path

import requests
from qdrant_client import QdrantClient
from qdrant_client.models import Distance, VectorParams, PointStruct

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
from skills.web import exec_web_search  # noqa: E402

REDIS_HOST = "localhost"
OLLAMA_URL = os.environ.get("JARVIS_OLLAMA_URL", "http://localhost:11434")
STUDY_MODEL = os.environ.get("STUDY_MODEL", "qwen3.6:27b")
EMBED_MODEL = "nomic-embed-text"
EMBED_DIM = 768

QDRANT_URL = "http://localhost:6333"
COLLECTION = "jarvis_ai_study"

DEFAULT_TOPICS = [
    "local LLM agent loop architectures ReAct planning",
    "open source LLM inference engines llama.cpp vLLM Ollama updates",
    "AI coding assistant techniques agentic workflows",
    # Added 2026-09-11: the original 4 topics have no memory/retrieval term at
    # all, so a new vector-memory system (the prompting example that started
    # this) had no topic likely to surface it — "AI science breakthroughs"
    # is broad enough to occasionally catch it by luck, not by design.
    "new vector memory RAG embedding and long-term memory systems for LLM agents",
    "AI science breakthroughs and research innovations",
]
TOPICS = [
    t.strip() for t in os.environ.get("STUDY_TOPICS", ",".join(DEFAULT_TOPICS)).split(",")
    if t.strip()
]
# Raised 4 -> 5 alongside the new topic so nothing gets silently dropped
# (TOPICS[:MAX_TOPICS] takes the first N in list order, no rotation).
MAX_TOPICS = int(os.environ.get("STUDY_MAX_TOPICS", "5"))

VAULT_DIR = Path(os.environ.get("VAULT_DIR", "/mnt/d/Jarvis_vault"))
STUDY_DIR = VAULT_DIR / "Daily" / "AIStudy"

log = logging.getLogger("ai_study")

SYNTHESIS_PROMPT = """You are JARVIS's nightly research pass. Below are raw web search
results for one topic. Write a short, grounded summary — 4-6 sentences.

Rules:
- Only state things actually supported by the search results below, no invention.
- Call out anything specifically relevant to a local, self-hosted AI agent stack
  (a Python ReAct-style tool-calling loop, Ollama/llama.cpp local inference,
  Qdrant memory, Telegram-based interaction) — flag it explicitly if present.
- If the results are thin, low-quality, or not actually about the topic, say so
  plainly instead of padding with generic AI commentary.
- No markdown, no headers, plain prose.

Topic: {topic}

Search results:
{results}
"""

SUGGESTION_PROMPT = """You are JARVIS reflecting on tonight's research to find concrete ways to
improve your own implementation. You already run: a Python ReAct-style tool-calling agent loop
(PLAN/ACT/FINAL, agent_loop_core.py) with extended thinking enabled on its reasoning steps, local
inference via Ollama + llama.cpp (a small model for fast routing, qwen3.6:27b for deep reasoning),
Qdrant for vector memory, Redis for state, Telegram as the interface, all on WSL2/systemd.

Below are tonight's research findings. Suggest 0-3 concrete, specific improvements to this stack
that these findings actually support — not generic advice, and nothing already listed above as
already in place. Each suggestion: what would change and why, in 1-2 sentences, grounded in a
specific finding below. These are proposals for a human to review, not instructions to act on —
write them that way. If nothing found tonight genuinely supports a real suggestion, say so
plainly — zero is a valid, expected answer most nights.

Findings:
{findings}
"""


def _redis():
    import redis
    return redis.Redis(host=REDIS_HOST, port=6379, decode_responses=True)


def _ollama_chat(prompt: str, timeout: int = 300) -> str:
    resp = requests.post(
        f"{OLLAMA_URL}/api/chat",
        json={
            "model": STUDY_MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
            "think": False,
            "options": {"temperature": 0.3, "num_predict": 500},
        },
        timeout=timeout,
    )
    resp.raise_for_status()
    return resp.json().get("message", {}).get("content", "").strip()


def _embed(text: str) -> list[float]:
    resp = requests.post(
        f"{OLLAMA_URL}/api/embeddings",
        json={"model": EMBED_MODEL, "prompt": text},
        timeout=120,
    )
    resp.raise_for_status()
    return resp.json()["embedding"]


def ensure_collection(q: QdrantClient) -> None:
    if not q.collection_exists(COLLECTION):
        q.create_collection(
            collection_name=COLLECTION,
            vectors_config=VectorParams(size=EMBED_DIM, distance=Distance.COSINE),
        )
        log.info("created collection %s", COLLECTION)


def study_topic(topic: str) -> dict | None:
    try:
        raw_results = exec_web_search(topic)
    except Exception as e:
        log.warning("web_search failed for %r: %s", topic, e)
        return None

    if not raw_results or raw_results.startswith("Error") or raw_results == "No results found.":
        log.info("no usable results for %r", topic)
        return None

    try:
        summary = _ollama_chat(SYNTHESIS_PROMPT.format(topic=topic, results=raw_results[:4000]))
    except Exception as e:
        log.warning("synthesis failed for %r: %s", topic, e)
        return None

    if not summary:
        return None

    return {"topic": topic, "summary": summary, "raw": raw_results[:2000]}


def generate_suggestions(findings: list[dict]) -> str:
    """Self-improvement suggestions grounded in tonight's findings — proposals
    for Sami to review, never auto-applied. Empty string is a valid, expected
    result most nights (the prompt explicitly allows "nothing to suggest")."""
    combined = "\n\n".join(f"{f['topic']}:\n{f['summary']}" for f in findings)
    try:
        return _ollama_chat(SUGGESTION_PROMPT.format(findings=combined[:6000]))
    except Exception as e:
        log.warning("suggestion generation failed: %s", e)
        return ""


def save_findings(q: QdrantClient, findings: list[dict], date: str) -> None:
    for f in findings:
        try:
            vector = _embed(f["summary"])
            point_id = int(hashlib.sha256(f["topic"].encode()).hexdigest()[:15], 16)
            q.upsert(
                COLLECTION,
                points=[PointStruct(
                    id=point_id,
                    vector=vector,
                    payload={
                        "text": f["summary"],
                        "topic": f["topic"],
                        "source": "ai_study",
                        "date": date,
                    },
                )],
            )
        except Exception as e:
            log.warning("qdrant save failed for %r: %s", f["topic"], e)


def save_vault_note(findings: list[dict], suggestions: str, date: str) -> str:
    STUDY_DIR.mkdir(parents=True, exist_ok=True)
    lines = [
        "---",
        "type: ai_study",
        f"date: {date}",
        f"updated: {datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "tags: [ai-study, research]",
        "---",
        "",
        f"# AI Study — {date}",
        "",
    ]
    for f in findings:
        lines.append(f"## {f['topic']}")
        lines.append(f["summary"])
        lines.append("")
    if suggestions.strip():
        lines.append("## Suggestions for JARVIS (review, not applied)")
        lines.append(suggestions.strip())
        lines.append("")
    text = "\n".join(lines)
    (STUDY_DIR / f"{date}.md").write_text(text, encoding="utf-8")
    return text


def run_study() -> None:
    date = datetime.now().strftime("%Y-%m-%d")
    q = QdrantClient(url=QDRANT_URL)
    ensure_collection(q)

    findings = []
    for topic in TOPICS[:MAX_TOPICS]:
        result = study_topic(topic)
        if result:
            findings.append(result)
        else:
            log.info("skipped topic (no result): %r", topic)

    if not findings:
        log.info("no findings tonight — nothing saved")
        try:
            r = _redis()
            r.set("jarvis:ai_study:latest", "")
        except Exception:
            pass
        return

    suggestions = generate_suggestions(findings)

    save_findings(q, findings, date)
    note_text = save_vault_note(findings, suggestions, date)

    digest = "\n\n".join(f"{f['topic']}: {f['summary']}" for f in findings)
    if suggestions.strip():
        digest += f"\n\nSuggestions for JARVIS:\n{suggestions.strip()}"

    try:
        r = _redis()
        r.set(f"jarvis:ai_study:{date}", digest)
        r.set("jarvis:ai_study:latest", digest)
        r.set("jarvis:ai_study:last_date", date)
        if suggestions.strip():
            r.set(f"jarvis:ai_study:suggestions:{date}", suggestions.strip())
        key = f"jarvis:log:{date}"
        r.rpush(key, json.dumps({
            "ts": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
            "kind": "tool",
            "user": "(scheduled)",
            "action": f"nightly AI study ({len(findings)} topics, "
                      f"{'with' if suggestions.strip() else 'no'} suggestions)",
            "outcome": "success",
            "detail": ", ".join(f["topic"] for f in findings)[:200],
        }))
        r.expire(key, 7 * 86400)
    except Exception as e:
        log.warning("redis save failed: %s", e)

    log.info("study complete: %d/%d topics, suggestions=%s",
              len(findings), min(len(TOPICS), MAX_TOPICS), bool(suggestions.strip()))
    _ = note_text


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--now", action="store_true", help="run immediately")
    ap.parse_args()
    run_study()
