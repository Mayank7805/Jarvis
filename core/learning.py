"""
core/learning.py — Jarvis learns what is good and what is bad from rewards (reinforcement learning from
feedback).

The language model's weights can't be retrained (it runs at Groq / Google), so the learning lives here,
in the policy around it:

  experience   every turn: the request, the strategy used (route + tools, e.g. "local:open_app" or
               "agent:web_lookup>show_in_monitor"), the reply, and a value Q
  reward       r in [-1, 1], from
                 the user:  praise ("good job", "perfect", "shabash") +1, thanks +0.5,
                            criticism ("wrong", "galat") -1, a correction -1, "undo" -0.8,
                            the stop button -0.7, asking the same thing again right away -0.5
                 outcomes:  tools worked +0.1, failed -0.3, task stopped by a limit -0.4
  update       Q <- Q + alpha * (r - Q)                      (alpha 0.6: one clear signal counts)
  policy       for a new request, similar past requests (embedding distance) give each strategy a value,
               weighted by similarity and recency (half-life 30 days). Then:
                 * the agent is told what earned praise (repeat it) and what the user disliked (avoid it,
                   with the user's own words), and
                 * an instant local shortcut that keeps earning bad rewards for this kind of request is
                   skipped, so the agent thinks it through instead.

Safety: rewards never skip a confirmation or a safety check; they only change which approach is tried.
"""

from __future__ import annotations

import logging
import math
import re
import threading
import time
import uuid
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

ALPHA = 0.6                 # learning rate
HALF_LIFE_DAYS = 30         # older experience counts less
SIMILAR = 0.35              # cosine distance: rephrasings of a request are 0.1-0.35, unrelated 0.85+
FEEDBACK_WINDOW_S = 10 * 60  # "good job" refers to a turn at most this old
REPEAT_WINDOW_S = 90         # asking the same thing again this soon means the answer didn't satisfy
_SKIP_ROUTES = {"feedback", "kill", "ui", "reset", "undo", "explain", "skill_keep", "skill_discard", "learned",
                "confirm", "agent"}
OUTCOME_REWARD = {"done": 0.1, "partial": -0.1, "failed": -0.3, "cancelled": -0.7, "limit": -0.4}

_PRAISE = re.compile(
    r"^(good|great|nice|perfect|excellent|awesome|brilliant|superb|amazing|well done|good job|great job|nice work|"
    r"good work|nice job|exactly|correct|that'?s (right|correct|perfect|great|it|exactly it)|you got it|spot on|"
    r"bilkul sahi|sahi hai|ekdam sahi|shabash|badhiya|bahut (badhiya|accha|achha|badiya)|accha kiya|achha kiya|"
    r"mast|zabardast)\b", re.I)
_THANKS = re.compile(r"^(thanks|thank you|thank u|thx|shukriya|dhanyavaad)\b", re.I)
_CRITICISM = re.compile(
    r"^(wrong|bad|bad job|not good|terrible|useless|incorrect|that'?s (wrong|bad|not (right|correct|it|good))|"
    r"that is (wrong|not right)|you (messed|screwed) (it )?up|you got (it|that) wrong|"
    r"(that'?s |that is )?not what i (asked|wanted|meant)( for)?|"
    r"galat( hai)?|ye galat hai|bekar|bakwas|sahi nahi( hai)?)\b", re.I)
_BUT = re.compile(r"\b(but|lekin|par|however|except|instead|not)\b", re.I)


def feedback_kind(text: str) -> str | None:
    """'praise' / 'thanks' / 'criticism' for short feedback utterances, None for anything else (a request,
    or praise with a request attached: "good, now open notepad")."""
    t = (text or "").lower().strip(" .!?,")
    t = re.sub(r"^(hey |ok |okay )?(jarvis[, ]*)?", "", t).rstrip(" ,") + " "
    t = re.sub(r"\s*(,? ?(jarvis|sir|buddy|man|yaar|bro))\s*$", "", t.strip())
    words = len(t.split())
    if not t or words > 7:
        return None
    if _CRITICISM.match(t):
        return "criticism"
    if _BUT.search(t):
        return None
    if _PRAISE.match(t):
        return "praise"
    if _THANKS.match(t) and words <= 4:
        return "thanks"
    return None


FEEDBACK_REWARD = {"praise": 1.0, "thanks": 0.5, "criticism": -1.0}


# ── stores ────────────────────────────────────────────────────────────────

class MemoryStore:
    """In-process store (tests, or when long-term memory is off): word-overlap similarity."""

    def __init__(self) -> None:
        self.rows: dict[str, tuple[str, dict]] = {}

    @staticmethod
    def _words(t: str) -> set[str]:
        return set(re.findall(r"[a-z0-9]+", t.lower()))

    def distance(self, a: str, b: str) -> float:
        wa, wb = self._words(a), self._words(b)
        return 1.0 - (len(wa & wb) / len(wa | wb) if wa | wb else 0.0)

    def add(self, doc: str, meta: dict) -> str:
        i = str(uuid.uuid4())
        self.rows[i] = (doc, dict(meta))
        return i

    def update(self, i: str, meta: dict) -> None:
        if i in self.rows:
            self.rows[i] = (self.rows[i][0], dict(meta))

    def similar(self, doc: str, n: int = 20) -> list[tuple[str, float, dict, str]]:
        rows = [(i, self.distance(doc, d), m, d) for i, (d, m) in self.rows.items()]
        return sorted(rows, key=lambda r: r[1])[:n]

    def all(self) -> list[tuple[str, dict, str]]:
        return [(i, m, d) for i, (d, m) in self.rows.items()]


class ChromaStore:
    """Experiences in Jarvis's long-term memory (ChromaDB, MiniLM embeddings), type 'experience'."""

    def __init__(self, memory) -> None:
        self.m = memory

    def distance(self, a: str, b: str) -> float:
        ea, eb = self.m._ef([a, b])
        dot = sum(x * y for x, y in zip(ea, eb))
        na, nb = math.sqrt(sum(x * x for x in ea)), math.sqrt(sum(y * y for y in eb))
        return 1.0 - dot / (na * nb or 1.0)

    def add(self, doc: str, meta: dict) -> str:
        i = str(uuid.uuid4())
        with self.m._lock:
            self.m._col.add(documents=[doc], embeddings=self.m._ef([doc]), ids=[i], metadatas=[{**meta, "type": "experience"}])
        return i

    def update(self, i: str, meta: dict) -> None:
        with self.m._lock:
            self.m._col.update(ids=[i], metadatas=[{**meta, "type": "experience"}])

    def similar(self, doc: str, n: int = 20) -> list[tuple[str, float, dict, str]]:
        with self.m._lock:
            count = self.m._col.count()
            if not count:
                return []
            res = self.m._col.query(query_embeddings=self.m._ef([doc]), n_results=min(n, count),
                                    where={"type": "experience"}, include=["documents", "distances", "metadatas"])
        return list(zip(res["ids"][0], res["distances"][0], res["metadatas"][0], res["documents"][0]))

    def all(self) -> list[tuple[str, dict, str]]:
        with self.m._lock:
            res = self.m._col.get(where={"type": "experience"}, include=["documents", "metadatas"])
        return list(zip(res["ids"], res["metadatas"], res["documents"]))


# ── learner ───────────────────────────────────────────────────────────────

@dataclass
class _Turn:
    id: str
    text: str
    strategy: str
    route: str
    meta: dict
    at: float = field(default_factory=time.time)


def strategy_of(route: str, tools: list[str] | None) -> str:
    kind = "local" if route in ("local_plan", "gemini_plan") else "chat" if route in ("chat", "agent_chat") else \
        "agent" if route.startswith("agent") else route.split(":")[0]
    tools = list(dict.fromkeys(tools or []))
    return f"{kind}:{'>'.join(tools)[:150]}" if tools else kind


def describe_strategy(strategy: str) -> str:
    kind, _, tools = strategy.partition(":")
    what = {"local": "the instant shortcut", "agent": "working it out", "chat": "answering directly"}.get(kind, kind)
    return f"{what} with {tools.replace('>', ', ')}" if tools else what


class Learner:
    def __init__(self, store) -> None:
        self.store = store
        self.last: _Turn | None = None
        self.awaiting_note: _Turn | None = None   # after "wrong": the next words say what was wanted
        self._lock = threading.Lock()

    @classmethod
    def from_memory(cls, memory) -> "Learner":
        store = ChromaStore(memory) if memory is not None and hasattr(memory, "_col") else MemoryStore()
        return cls(store)

    # ── recording ─────────────────────────────

    def record(self, text: str, route: str, tools: list[str] | None = None, outcome: str | None = None,
               reply: str = "") -> str | None:
        """Store this turn as an experience with its outcome reward; punish the previous turn if this one
        repeats it. Returns the experience id."""
        if not text or route in _SKIP_ROUTES:
            return None
        now = time.time()
        with self._lock:
            try:
                if self.awaiting_note is not None and now - self.awaiting_note.at < FEEDBACK_WINDOW_S:
                    self._update(self.awaiting_note, None, note=text)          # what the user wanted instead
                self.awaiting_note = None
                prev = self.last
                if prev is not None and now - prev.at < REPEAT_WINDOW_S and \
                        self.store.distance(text, prev.text) <= 0.25 and prev.route not in ("chat", "agent_chat"):
                    self._update(prev, -0.5, note="the user had to ask again")
                strategy = strategy_of(route, tools)
                q = OUTCOME_REWARD.get(outcome or "", 0.0)
                meta = {"strategy": strategy, "route": route, "q": round(q, 3), "n": 0, "ts": now,
                        "reply": (reply or "")[:200], "note": ""}
                i = self.store.add(text[:400], meta)
                self.last = _Turn(i, text, strategy, route, meta, now)
                return i
            except Exception as e:  # noqa: BLE001 - learning must never break a turn
                log.debug("experience not recorded: %s", e)
                return None

    def reward_last(self, r: float, note: str = "", window_s: float = FEEDBACK_WINDOW_S) -> bool:
        with self._lock:
            t = self.last
            if t is None or time.time() - t.at > window_s:
                return False
            self._update(t, r, note=note)
            log.info("Reward %+.1f for %r (%s) -> Q=%.2f", r, t.text[:60], t.strategy, t.meta["q"])
            return True

    def feedback(self, kind: str, said: str) -> bool:
        ok = self.reward_last(FEEDBACK_REWARD[kind], note=said if kind == "criticism" else "")
        if ok and kind == "criticism":
            self.awaiting_note = self.last
        return ok

    def _update(self, t: _Turn, r: float | None, note: str = "") -> None:
        m = t.meta
        if r is not None:
            m["q"] = round(m["q"] + ALPHA * (r - m["q"]), 3)
            m["n"] = int(m.get("n", 0)) + 1
        if note:
            m["note"] = (note if not m.get("note") else f"{m['note']}; {note}")[:240]
        try:
            self.store.update(t.id, m)
        except Exception as e:  # noqa: BLE001
            log.debug("experience update failed: %s", e)

    # ── policy ────────────────────────────────

    def _values(self, text: str) -> dict[str, dict]:
        """strategy -> {"value", "weight", "notes", "reply"} from similar past requests."""
        try:
            rows = self.store.similar(text, 20)
        except Exception as e:  # noqa: BLE001
            log.debug("experience lookup failed: %s", e)
            return {}
        now = time.time()
        out: dict[str, dict] = {}
        for _i, d, m, _doc in rows:
            if d > SIMILAR or not m:
                continue
            if self.last is not None and _i == self.last.id and now - self.last.at < 2:
                continue
            age_days = max(0.0, (now - float(m.get("ts", now))) / 86400)
            w = (1 - d) * 0.5 ** (age_days / HALF_LIFE_DAYS) * (1 + int(m.get("n", 0)))   # judged turns count more
            s = out.setdefault(m["strategy"], {"sum": 0.0, "weight": 0.0, "notes": [], "reply": ""})
            s["sum"] += w * float(m.get("q", 0))
            s["weight"] += w
            if m.get("note"):
                s["notes"].append(m["note"])
            if float(m.get("q", 0)) >= 0.5 and not s["reply"]:
                s["reply"] = m.get("reply", "")
        for s in out.values():
            s["value"] = s["sum"] / s["weight"] if s["weight"] else 0.0
        return out

    def value(self, text: str, strategy: str) -> float:
        return self._values(text).get(strategy, {}).get("value", 0.0)

    def avoid(self, text: str, strategy: str) -> bool:
        """True when this approach has clearly earned bad rewards for requests like this one."""
        s = self._values(text).get(strategy)
        return bool(s and s["value"] <= -0.4 and s["weight"] >= 0.5)

    def guidance(self, text: str) -> str:
        """What reward taught for requests like this one, for the agent's instructions ("" if nothing)."""
        vals = self._values(text)
        good = sorted((s for s in vals.items() if s[1]["value"] >= 0.5), key=lambda s: -s[1]["value"])[:2]
        bad = sorted((s for s in vals.items() if s[1]["value"] <= -0.4), key=lambda s: s[1]["value"])[:2]
        lines = []
        for strat, s in good:
            lines.append(f"- The user approved {describe_strategy(strat)} for requests like this"
                         + (f" (reply was: '{s['reply'][:100]}')" if s["reply"] else "") + ". Do it the same way.")
        for strat, s in bad:
            why = "; ".join(dict.fromkeys(s["notes"]))[:180]
            lines.append(f"- The user disliked {describe_strategy(strat)} for requests like this"
                         + (f" (they said: '{why}')" if why else "") + ". Do something different.")
        return ("Learned from the user's feedback on similar requests:\n" + "\n".join(lines)) if lines else ""

    def summary(self) -> str:
        try:
            rows = self.store.all()
        except Exception as e:  # noqa: BLE001
            return f"I can't read what I've learned right now ({e})."
        judged = [(m, d) for _i, m, d in rows if int(m.get("n", 0)) > 0]
        if not judged:
            return (f"I've recorded {len(rows)} experiences, but you haven't rated any yet. Say 'good job' or "
                    "'that's wrong' after I do something, and I'll learn from it.")
        good = sorted((x for x in judged if float(x[0]["q"]) >= 0.3), key=lambda x: -float(x[0]["q"]))[:3]
        bad = sorted((x for x in judged if float(x[0]["q"]) <= -0.3), key=lambda x: float(x[0]["q"]))[:3]
        parts = [f"I've learned from {len(judged)} rated turn{'s' if len(judged) != 1 else ''} out of {len(rows)}."]
        if good:
            parts.append("You liked: " + "; ".join(f"'{d[:50]}' by {describe_strategy(m['strategy'])}" for m, d in good) + ".")
        if bad:
            parts.append("You disliked: " + "; ".join(f"'{d[:50]}' by {describe_strategy(m['strategy'])}" for m, d in bad) + ".")
        return " ".join(parts)
