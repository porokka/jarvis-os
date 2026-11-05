#!/usr/bin/env python3
"""
reflection_daemon.py — JARVIS OS nightly reflection pass.

Once a day (systemd timer runs `--now`; `daemon()` loop kept as fallback):

  1. Pulls the day's interaction log from Redis
     (list key: jarvis:log:YYYY-MM-DD — pushed by memory_router + plan_runner)
  2. Asks qwen3:14b (via Ollama) to distill durable lessons:
     preferences, recurring failures, reusable plan patterns
  3. Embeds each lesson and upserts into Qdrant ("jarvis_lessons")
     with SEMANTIC dedup — a re-learned lesson boosts the existing one
  4. Applies type-aware decay and prunes lessons that faded to noise

Decay policy:
  - failure_pattern: fast decay (goes stale once the underlying bug is fixed)
  - skill:           slow decay
  - preference:      near-zero decay while unconfirmed (times_seen == 1, so
                     one-off misextractions eventually die), NO decay once
                     reinforced (times_seen >= 2) — confirmed preferences
                     are permanent until contradicted.

memory_router retrieves from "jarvis_lessons" alongside normal memory,
weighting similarity by payload["score"].
"""

import argparse
import hashlib
import json
import logging
import time
from datetime import datetime, timedelta

import redis
import requests
from qdrant_client import QdrantClient
from qdrant_client.models import Distance, VectorParams, PointStruct

# ---------------------------------------------------------------- config ----

REDIS_HOST = "localhost"
REDIS_PORT = 6379
LOG_KEY_FMT = "jarvis:log:{date}"          # list of JSON entries per day

OLLAMA_URL = "http://localhost:11434"
REFLECT_MODEL = "qwen3:14b"
EMBED_MODEL = "nomic-embed-text"
EMBED_DIM = 768

QDRANT_URL = "http://localhost:6333"
COLLECTION = "jarvis_lessons"

MAX_LOG_CHARS = 24_000
SEMANTIC_DUP_THRESHOLD = 0.92              # cosine sim above this = same lesson
PRUNE_BELOW = 0.15
NEW_LESSON_SCORE = 1.0
DUPLICATE_BOOST = 0.25
MAX_SCORE = 2.0

# type-aware nightly decay multipliers
DECAY_BY_TYPE = {
    "failure_pattern": 0.98,    # half-life ~34 days
    "skill": 0.995,             # half-life ~139 days
    "preference": 0.998,        # unconfirmed prefs fade over ~1 year
}
# confirmed preferences (times_seen >= 2) do not decay at all
PREFERENCE_CONFIRMED_SEEN = 2

log = logging.getLogger("reflection")

REFLECT_PROMPT = """You are the nightly reflection process of JARVIS, a local AI assistant.
Below is today's interaction log. Distill it into durable lessons.

Rules:
- Only extract lessons that will still be true tomorrow (preferences, recurring
  failure patterns, successful multi-step plans worth reusing).
- Ignore one-off trivia and anything already obvious from a single exchange.
- 0 to 6 lessons. Zero is a valid answer on a quiet day.
- Respond with ONLY a JSON array, no prose, no markdown fences. Each item:
  {{"type": "preference" | "failure_pattern" | "skill",
    "lesson": "one clear sentence",
    "evidence": "very short pointer to what happened"}}

LOG:
{log_text}
"""

# ---------------------------------------------------------------- clients ---

def get_clients():
    r = redis.Redis(host=REDIS_HOST, port=REDIS_PORT, decode_responses=True)
    q = QdrantClient(url=QDRANT_URL)
    return r, q


def ensure_collection(q: QdrantClient):
    if not q.collection_exists(COLLECTION):
        q.create_collection(
            collection_name=COLLECTION,
            vectors_config=VectorParams(size=EMBED_DIM, distance=Distance.COSINE),
        )
        log.info("created collection %s", COLLECTION)

# ---------------------------------------------------------------- ollama ----

def ollama_generate(prompt: str) -> str:
    resp = requests.post(
        f"{OLLAMA_URL}/api/generate",
        json={"model": REFLECT_MODEL, "prompt": prompt, "stream": False,
              "think": False,
              "options": {"temperature": 0.2}},
        timeout=600,
    )
    resp.raise_for_status()
    return resp.json()["response"]


def embed(text: str) -> list[float]:
    resp = requests.post(
        f"{OLLAMA_URL}/api/embeddings",
        json={"model": EMBED_MODEL, "prompt": text},
        timeout=120,
    )
    resp.raise_for_status()
    return resp.json()["embedding"]

# ---------------------------------------------------------------- steps -----

def fetch_day_log(r: redis.Redis, date: str) -> str:
    key = LOG_KEY_FMT.format(date=date)
    entries = r.lrange(key, 0, -1)
    if not entries:
        return ""
    lines = []
    for raw in entries:
        try:
            e = json.loads(raw)
            lines.append(
                f"[{e.get('ts','?')}] ({e.get('kind','?')}/{e.get('outcome','?')}) "
                f"user: {e.get('user','')} | jarvis: {e.get('action','')} "
                f"| {e.get('detail','')}"
            )
        except json.JSONDecodeError:
            lines.append(raw)
    text = "\n".join(lines)
    return text[-MAX_LOG_CHARS:]


def distill(log_text: str) -> list[dict]:
    raw = ollama_generate(REFLECT_PROMPT.format(log_text=log_text))
    raw = raw.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    if "</think>" in raw:
        raw = raw.split("</think>")[-1].strip()
    try:
        lessons = json.loads(raw)
        assert isinstance(lessons, list)
    except (json.JSONDecodeError, AssertionError):
        log.warning("model returned non-JSON, skipping. head=%r", raw[:200])
        return []
    return [l for l in lessons if isinstance(l, dict) and l.get("lesson")]


def lesson_id(lesson: str) -> int:
    """Stable id from lesson text (fallback identity for exact re-learns)."""
    return int(hashlib.sha256(lesson.lower().encode()).hexdigest()[:15], 16)


def _boost(q: QdrantClient, point_id, payload: dict, date: str, lesson: str):
    payload["score"] = min(MAX_SCORE, payload.get("score", 1.0) + DUPLICATE_BOOST)
    payload["last_seen"] = date
    payload["times_seen"] = payload.get("times_seen", 1) + 1
    q.set_payload(COLLECTION, payload=payload, points=[point_id])
    log.info("boosted lesson (%.2f, seen %dx): %s",
             payload["score"], payload["times_seen"], lesson)


def upsert_lessons(q: QdrantClient, lessons: list[dict], date: str):
    for item in lessons:
        vector = embed(item["lesson"])

        # Semantic dedup: "prefers short answers" and "keep replies brief"
        # must strengthen ONE lesson, not create parallel entries that decay
        # independently. Exact-hash identity alone misses paraphrases.
        similar = []
        try:
            try:
                similar = q.query_points(
                    COLLECTION, query=vector, limit=1, with_payload=True
                ).points
            except AttributeError:
                similar = q.search(COLLECTION, query_vector=vector,
                                   limit=1, with_payload=True)
        except Exception as e:
            log.warning("dup search failed: %s", e)

        if similar and similar[0].score >= SEMANTIC_DUP_THRESHOLD:
            _boost(q, similar[0].id, similar[0].payload, date, item["lesson"])
            continue

        pid = lesson_id(item["lesson"])
        existing = q.retrieve(COLLECTION, ids=[pid], with_payload=True)
        if existing:
            _boost(q, pid, existing[0].payload, date, item["lesson"])
            continue

        q.upsert(
            COLLECTION,
            points=[PointStruct(
                id=pid,
                vector=vector,
                payload={
                    "lesson": item["lesson"],
                    "type": item.get("type", "preference"),
                    "evidence": item.get("evidence", ""),
                    "score": NEW_LESSON_SCORE,
                    "created": date,
                    "last_seen": date,
                    "times_seen": 1,
                    # memory_router reads "text" from qdrant payloads
                    "text": item["lesson"],
                    "source": "reflection",
                },
            )],
        )
        log.info("new lesson [%s]: %s", item.get("type", "?"), item["lesson"])


def decay_and_prune(q: QdrantClient):
    """Nightly type-aware decay; confirmed preferences never decay."""
    offset = None
    to_delete = []
    while True:
        points, offset = q.scroll(COLLECTION, limit=256, offset=offset,
                                  with_payload=True, with_vectors=False)
        for p in points:
            ltype = p.payload.get("type", "preference")
            seen = int(p.payload.get("times_seen", 1))

            if ltype == "preference" and seen >= PREFERENCE_CONFIRMED_SEEN:
                continue    # confirmed preference — permanent

            rate = DECAY_BY_TYPE.get(ltype, 0.99)
            score = p.payload.get("score", 1.0) * rate
            if score < PRUNE_BELOW:
                to_delete.append(p.id)
            else:
                q.set_payload(COLLECTION, payload={"score": round(score, 4)},
                              points=[p.id])
        if offset is None:
            break
    if to_delete:
        q.delete(COLLECTION, points_selector=to_delete)
        log.info("pruned %d faded lessons", len(to_delete))

# ---------------------------------------------------------------- main ------

def reflect(date: str | None = None):
    date = date or datetime.now().strftime("%Y-%m-%d")
    r, q = get_clients()
    ensure_collection(q)

    log_text = fetch_day_log(r, date)
    if not log_text:
        log.info("no log for %s, decay only", date)
    else:
        lessons = distill(log_text)
        log.info("distilled %d lesson(s) from %s", len(lessons), date)
        upsert_lessons(q, lessons, date)

    decay_and_prune(q)
    r.set("jarvis:reflection:last_run", datetime.now().isoformat())


def daemon(hour: int):
    """Fallback self-scheduling loop — prefer the systemd timer
    (jarvis-reflection.timer, Persistent=true survives WSL shutdowns)."""
    log.info("reflection daemon up, firing daily at %02d:00", hour)
    while True:
        now = datetime.now()
        nxt = now.replace(hour=hour, minute=0, second=0, microsecond=0)
        if nxt <= now:
            nxt += timedelta(days=1)
        time.sleep((nxt - now).total_seconds())
        try:
            reflect((datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d"))
        except Exception:
            log.exception("reflection run failed, will retry tomorrow")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--now", action="store_true", help="run one reflection immediately")
    ap.add_argument("--date", help="reflect on a specific YYYY-MM-DD")
    ap.add_argument("--yesterday", action="store_true",
                    help="reflect on yesterday (what the timer uses at 03:00)")
    ap.add_argument("--hour", type=int, default=3, help="daily run hour (default 03:00)")
    args = ap.parse_args()

    if args.yesterday:
        reflect((datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d"))
    elif args.now or args.date:
        reflect(args.date)
    else:
        daemon(args.hour)
