"""
core/memory.py — Long-term memory (ChromaDB).

Embeddings: ChromaDB's built-in ONNX all-MiniLM-L6-v2 — the same model the
project used through sentence-transformers, but without importing torch
(~100 MB RAM and ~10 s startup saved). onnxruntime is already loaded for the
wake word. Existing stored memories stay compatible (verified).

Collections:
    jarvis_memory  — episodic turns + explicit facts ("remember that ...")
    routines       — one row per command with weekday/hour, for routine learning
"""

from __future__ import annotations

import logging
import re
import threading
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from core.config import PROJECT_ROOT

log = logging.getLogger(__name__)
PERSIST_DIR = PROJECT_ROOT / "data" / "memory"
RELEVANCE_MAX_DISTANCE = 1.2  # L2 on normalized MiniLM vectors; larger = unrelated


def open_collection(client, name: str, ef):
    """Open a collection; if it was created with a different embedding-function
    name, open it as-is. We always pass embeddings explicitly, so that's safe."""
    try:
        return client.get_or_create_collection(name, embedding_function=ef)
    except ValueError:
        return client.get_collection(name)


class JarvisMemory:
    def __init__(self, persist_dir: str | Path = PERSIST_DIR) -> None:
        import chromadb
        from core.embeddings import get_embedder

        Path(persist_dir).mkdir(parents=True, exist_ok=True)
        self._session_id = str(uuid.uuid4())
        self._ef = get_embedder()
        self._client = chromadb.PersistentClient(path=str(persist_dir))
        self._col = open_collection(self._client, "jarvis_memory", self._ef)
        self._routines = open_collection(self._client, "routines", self._ef)
        self._lock = threading.Lock()
        log.info("Memory loaded — %d memories, %d routine events", self._col.count(), self._routines.count())

    # ── episodic / explicit ───────────────────

    def save(self, role: str, content: str) -> None:
        content = (content or "").strip()
        if len(content) < 4:
            return
        with self._lock:
            self._col.add(documents=[content], embeddings=self._ef([content]), ids=[str(uuid.uuid4())], metadatas=[{
                "role": role, "type": "episodic", "session_id": self._session_id,
                "timestamp": datetime.now(timezone.utc).isoformat()}])

    def save_turn(self, user: str, assistant: str) -> None:
        """Only the user's words are stored. Storing Jarvis's own replies made the model
        parrot old (sometimes wrong) answers back when the same question came up again."""
        if user and len(user.split()) >= 3:
            self.save("user", user)

    def remember(self, key: str, value: str) -> None:
        value = (value or "").strip()
        if not value:
            return
        doc = value if key in (None, "", "fact") else f"{key}: {value}"
        with self._lock:
            self._col.add(documents=[doc], embeddings=self._ef([doc]), ids=[str(uuid.uuid4())], metadatas=[{
                "type": "explicit", "key": (key or "fact").lower(),
                "timestamp": datetime.now(timezone.utc).isoformat(), "session_id": self._session_id}])

    def _query(self, text: str, n: int, where: dict | None = None, min_distance: float = 0.0,
               embedding=None) -> list[str]:
        count = self._col.count()
        if count == 0:
            return []
        emb = embedding if embedding is not None else self._ef([text])
        with self._lock:
            try:
                res = self._col.query(query_embeddings=emb, n_results=min(n, count), where=where,
                                      include=["documents", "distances"])
            except Exception:  # e.g. no rows match the where filter
                return []
        docs, dists = res.get("documents", [[]])[0], res.get("distances", [[]])[0]
        return [d for d, dist in zip(docs, dists) if min_distance <= dist <= RELEVANCE_MAX_DISTANCE]

    def recall(self, query: str, embedding=None) -> str | None:
        try:
            hits = self._query(query, 1, where={"type": "explicit"}, embedding=embedding)
        except Exception:
            return None
        return hits[0] if hits else None

    def search(self, query: str, n: int = 3, embedding=None) -> list[str]:
        # min_distance skips the near-identical earlier copy of this very question
        return self._query(query, n, where={"role": "user"}, min_distance=0.15, embedding=embedding)

    def get_context(self, query: str) -> str:
        parts = []
        emb = self._ef([query])  # embed once, query twice
        fact = self.recall(query, embedding=emb)
        if fact:
            parts.append(f"Fact the user asked you to remember: {fact}")
        related = [m for m in self.search(query, 3, embedding=emb) if m != fact]
        if related:
            parts.append("Things the user said in earlier conversations: " + " | ".join(m[:200] for m in related))
        return "\n".join(parts)

    # ── lessons (core/agent/autonomy.py) ──────

    def save_lesson(self, goal: str, lesson: str, priority: str = "normal") -> None:
        """Store what an autonomous task taught us. Indexed by the goal, so the next similar request
        finds it. A "high" lesson (the user corrected me) replaces normal lessons for the same goal."""
        goal, lesson = (goal or "").strip(), (lesson or "").strip()
        if not goal or not lesson:
            return
        emb = self._ef([goal])
        with self._lock:
            if priority == "high":
                self._supersede(emb)
            self._col.add(documents=[lesson], embeddings=emb, ids=[str(uuid.uuid4())], metadatas=[{
                "type": "lesson", "priority": priority, "goal": goal[:300],
                "timestamp": datetime.now(timezone.utc).isoformat(), "session_id": self._session_id}])

    def _supersede(self, emb, max_distance: float = 0.3) -> None:
        """Drop normal-priority lessons about (nearly) the same goal: the user's correction wins."""
        try:
            res = self._col.query(query_embeddings=emb, n_results=10,
                                  where={"$and": [{"type": "lesson"}, {"priority": "normal"}]},
                                  include=["distances"])
        except Exception:
            return
        ids = [i for i, d in zip(res.get("ids", [[]])[0], res.get("distances", [[]])[0]) if d <= max_distance]
        if ids:
            self._col.delete(ids=ids)

    def lessons_for(self, query: str, n: int = 3, max_distance: float = 0.5) -> list[str]:
        """Lessons from similar earlier tasks, the user's corrections first. Distances are cosine
        (measured: rephrasings of a goal 0.1-0.35, unrelated requests 0.85+)."""
        try:
            emb = self._ef([query])
            with self._lock:
                res = self._col.query(query_embeddings=emb, n_results=min(10, max(1, self._col.count())),
                                      where={"type": "lesson"}, include=["documents", "distances", "metadatas"])
        except Exception:
            return []
        rows = [(m.get("priority") != "high", d, doc) for doc, d, m in zip(
            res.get("documents", [[]])[0], res.get("distances", [[]])[0], res.get("metadatas", [[]])[0])
            if d <= max_distance]
        return [doc for _, _, doc in sorted(rows)[:n]]

    # ── routines ──────────────────────────────

    @staticmethod
    def normalize_command(text: str) -> str:
        t = re.sub(r"[^\w\s]", "", text.lower()).strip()
        return re.sub(r"^(hey |ok |okay )?(jarvis )?(please )?", "", t)

    def log_command(self, text: str, when: datetime | None = None) -> None:
        when = when or datetime.now()
        cmd = self.normalize_command(text)
        if len(cmd) < 4:
            return
        with self._lock:
            self._routines.add(documents=[cmd], embeddings=self._ef([cmd]), ids=[str(uuid.uuid4())], metadatas=[{
                "weekday": when.weekday(), "hour": when.hour, "date": when.date().isoformat()}])

    def routine_suggestion(self, when: datetime | None = None, min_days: int = 3) -> str | None:
        """Return a command the user ran at this hour on >= min_days distinct days
        in the last ~3 weeks, but not yet today."""
        when = when or datetime.now()
        try:
            with self._lock:
                rows = self._routines.get(where={"hour": when.hour}, include=["documents", "metadatas"])
        except Exception:
            return None
        today = when.date().isoformat()
        days_per_cmd: dict[str, set] = {}
        done_today = set()
        for doc, meta in zip(rows.get("documents") or [], rows.get("metadatas") or []):
            if meta.get("date") == today:
                done_today.add(doc)
                continue
            age = (when.date() - datetime.fromisoformat(meta["date"]).date()).days
            if age <= 21:
                days_per_cmd.setdefault(doc, set()).add(meta["date"])
        ranked = Counter({c: len(d) for c, d in days_per_cmd.items() if c not in done_today})
        if not ranked:
            return None
        cmd, n = ranked.most_common(1)[0]
        return cmd if n >= min_days else None
