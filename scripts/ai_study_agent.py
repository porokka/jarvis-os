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
    # Added 2026-09-28: every topic above is framed around this specific
    # stack, and SYNTHESIS_PROMPT used to grade each finding against it —
    # most nights that produced "doesn't apply to our ReAct/Ollama/Qdrant
    # setup" filler instead of actual news. These two are plain AI-industry
    # news with no stack angle, so there's always real content to report.
    "new AI model releases and major product launches this week",
    "AI industry news funding acquisitions and regulation",
]
TOPICS = [
    t.strip() for t in os.environ.get("STUDY_TOPICS", ",".join(DEFAULT_TOPICS)).split(",")
    if t.strip()
]
# Raised 5 -> 7 alongside the two new general-news topics so nothing gets
# silently dropped (TOPICS[:MAX_TOPICS] takes the first N in list order, no
# rotation). Still comfortably bounded — runs at 02:00, hours before 07:30.
MAX_TOPICS = int(os.environ.get("STUDY_MAX_TOPICS", "7"))

VAULT_DIR = Path(os.environ.get("VAULT_DIR", "/mnt/d/Jarvis_vault"))
STUDY_DIR = VAULT_DIR / "Daily" / "AIStudy"

log = logging.getLogger("ai_study")

SYNTHESIS_PROMPT = """You are JARVIS's nightly research pass. Below are raw web search
results for one topic. Write a substantive news summary — 6-9 sentences of
concrete facts (who, what, when, names, numbers) — like a news briefing, not
a status check.

Rules:
- Lead with what actually happened/was announced/was found — the news itself,
  in detail. This is the point of the summary, not a preamble to the next rule.
- Only state things actually supported by the search results below, no invention.
- Only if something is genuinely, specifically applicable to a local self-hosted
  AI agent stack (Python ReAct tool-calling loop, Ollama/llama.cpp, Qdrant,
  Telegram), add ONE sentence at the end noting it. If nothing is applicable,
  say NOTHING about relevance at all — do not write a sentence stating that
  it doesn't apply. Absence of that sentence already means "not applicable."
- If the results are thin, low-quality, or not actually about the topic, say so
  plainly instead of padding with generic AI commentary.
- No markdown, no headers, plain prose.

Topic: {topic}

Search results:
{results}
"""

SUGGESTION_PROMPT = """You are JARVIS comparing tonight's AI research against your own real
implementation, hunting for gaps and enhancements — not confirming what you already do well.

Your current implementation, in detail:
- Agent loop: Python ReAct-style tool-calling loop (PLAN/ACT/FINAL, agent_loop_core.py),
  extended thinking enabled on reasoning steps, a Plan Runner for multi-step plans, ~30
  modular skill files dynamically loaded (skills/*.py) and routed by keyword/intent-alias
  matching plus an LLM tool-selection pass.
- Models: multi-tier local routing — a small model (qwen3:14b/gemma4:e4b) for fast/live/tool
  selection, a larger model (qwen3.6:27b) for reasoning/code/deep routes, all via Ollama;
  llama.cpp separately serves a vision model (gemma4 + mmproj). GPU-pinned across two cards.
- Memory: Qdrant for vector/semantic memory, Redis for session state and task queues, a
  classify() router (memory_router.py) that scores chat_confidence/execute_confidence to
  decide chat-only vs. tool-call vs. escalate-to-agent-loop.
- Interface: Telegram (text, photos, inline buttons), a local voice pipeline (Whisper STT,
  Orpheus/Kokoro TTS), a Next.js HUD.
- No RAG re-ranking, no structured/grammar-constrained decoding, no speculative decoding, no
  prompt-caching layer of its own, no eval/regression harness for skill or routing changes.

Task: read tonight's findings below. For each one, ask "does this describe a technique,
architecture, or tool that we do NOT already have, and that would concretely change something
in the list above?" Only findings that pass that test become a suggestion.

Rules:
- Do NOT write anything for a finding that just validates or resembles what's already listed
  above — skip it silently, do not mention that it confirms current practice.
- Do NOT propose generic advice ("use better prompts", "add more tests") — only specific
  techniques/tools the findings actually named.
- Actively look for gaps rather than defaulting to zero — genuinely try each finding against
  the "what would concretely change" test before giving up on it. That said, a finding that
  fails the test gets skipped, not stretched into a suggestion.
- Suggest 0-5 items. Each: the specific change, the file/component it would touch if you can
  tell, and why — 2-3 sentences, grounded in a named finding below. These are proposals for
  Sami to review, never instructions to act on — write them that way.
- No markdown, no headers, plain prose, one suggestion per paragraph.

Findings:
{findings}
"""


def _redis():
    import redis
    return redis.Redis(host=REDIS_HOST, port=6379, decode_responses=True)


def _ollama_chat(prompt: str, timeout: int = 300, num_predict: int = 700) -> str:
    resp = requests.post(
        f"{OLLAMA_URL}/api/chat",
        json={
            "model": STUDY_MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
            "think": False,
            "options": {"temperature": 0.3, "num_predict": num_predict},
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
        summary = _ollama_chat(SYNTHESIS_PROMPT.format(topic=topic, results=raw_results[:6000]))
    except Exception as e:
        log.warning("synthesis failed for %r: %s", topic, e)
        return None

    if not summary:
        return None

    return {"topic": topic, "summary": summary, "raw": raw_results[:2000]}


def generate_suggestions(findings: list[dict]) -> str:
    """Self-improvement suggestions grounded in tonight's findings — proposals
    for Sami to review, never auto-applied."""
    combined = "\n\n".join(f"{f['topic']}:\n{f['summary']}" for f in findings)
    # 6000 chars was sized for the original 5 topics at ~500 tokens each; with
    # 7 topics now at up to 700 tokens each, combined regularly ran past that
    # and silently dropped the later topics from ever reaching this step —
    # they could never produce a suggestion no matter how good the finding.
    # qwen3.6:27b runs a 256K context locally, so there's no real reason to
    # cap this tight. num_predict raised too: up to 5 grounded 2-3 sentence
    # suggestions needs more room than the 700 default used for a single
    # topic summary.
    try:
        return _ollama_chat(SUGGESTION_PROMPT.format(findings=combined[:20000]), num_predict=1400)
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
