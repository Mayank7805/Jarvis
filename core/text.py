"""
core/text.py — Text helpers shared by router, LLM clients and TTS.

    detect_language(text)   -> "en" | "hi" | "hinglish"
    language_instruction()  -> prompt line telling the LLM which language to reply in
    clean_for_speech(text)  -> strip markdown/URLs/emoji so TTS reads plain speech
    SentenceSplitter        -> incremental sentence splitter for streaming
    limit_sentences(text,n) -> keep first n sentences
"""

from __future__ import annotations

import re

_DEVANAGARI = re.compile(r"[ऀ-ॿ]")

# Common romanised Hindi words. Two or more hits => Hinglish.
_HINGLISH_WORDS = {
    "kya", "hai", "hain", "kar", "karo", "kardo", "karna", "kaise", "kaisa", "kab", "kahan",
    "kyun", "kyon", "mera", "meri", "mere", "mujhe", "tum", "aap", "bhai", "yaar", "nahi",
    "nahin", "haan", "acha", "accha", "theek", "thik", "batao", "bata", "dikhao", "kholo",
    "chalao", "band", "bhejo", "likho", "abhi", "aaj", "kal", "wala", "wali", "ko", "ka",
    "ki", "ke", "se", "mein", "main", "hum", "humko", "sab", "kuch", "bahut", "zara", "jara",
    "chahiye", "sunao", "bajao", "lagao", "samjhao", "padho", "toh", "bhi", "raha", "rahi",
}


def detect_language(text: str) -> str:
    if not text:
        return "en"
    if _DEVANAGARI.search(text):
        return "hi"
    words = re.findall(r"[a-zA-Z']+", text.lower())
    hits = sum(1 for w in words if w in _HINGLISH_WORDS)
    if hits >= 2 or (words and hits / len(words) >= 0.3 and hits >= 1 and len(words) <= 3):
        return "hinglish"
    return "en"


def language_instruction(lang: str) -> str:
    if lang == "hi":
        return "The user spoke Hindi. Reply in Hindi using Devanagari script."
    if lang == "hinglish":
        return ("The user spoke Hinglish (Hindi in Roman script mixed with English). "
                "Reply in natural Hinglish written in Roman script.")
    return "Reply in English."


_MD_PATTERNS = [
    (re.compile(r"```.*?```", re.S), " "),          # code blocks
    (re.compile(r"`([^`]*)`"), r"\1"),               # inline code
    (re.compile(r"!\[[^\]]*\]\([^)]*\)"), " "),      # images
    (re.compile(r"\[([^\]]+)\]\([^)]*\)"), r"\1"),   # links -> text
    (re.compile(r"https?://\S+"), " "),              # bare urls
    (re.compile(r"^\s{0,3}#{1,6}\s*", re.M), ""),    # headings
    (re.compile(r"^\s*[-*+•]\s+", re.M), ""),        # bullets
    (re.compile(r"^\s*\d+[.)]\s+", re.M), ""),       # numbered lists
    (re.compile(r"(\*\*|__|\*|_|~~)(?=\S)(.+?)(?<=\S)\1"), r"\2"),  # bold/italic
    (re.compile(r"[|>#*]"), " "),
    (re.compile(r"[\U0001F300-\U0001FAFF☀-➿]"), ""),      # emoji
]


def clean_for_speech(text: str) -> str:
    if not text:
        return ""
    for pat, rep in _MD_PATTERNS:
        text = pat.sub(rep, text)
    return re.sub(r"\s+", " ", text).strip()


_SENT_END = re.compile(r"(?<=[.!?।])\s+")  # । = Devanagari danda


def split_sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENT_END.split(text.strip()) if s.strip()]


def limit_sentences(text: str, n: int = 2) -> str:
    sents = split_sentences(text)
    return " ".join(sents[:n]) if sents else text.strip()


class SentenceSplitter:
    """Feed streamed chunks; get back complete sentences as they form."""

    def __init__(self) -> None:
        self._buf = ""

    def feed(self, chunk: str) -> list[str]:
        self._buf += chunk
        parts = _SENT_END.split(self._buf)
        self._buf = parts[-1]
        return [p.strip() for p in parts[:-1] if p.strip()]

    def flush(self) -> list[str]:
        rest, self._buf = self._buf.strip(), ""
        return [rest] if rest else []


_ORDINALS = {
    "first": 0, "1st": 0, "one": 0, "pehli": 0, "pehla": 0,
    "second": 1, "2nd": 1, "two": 1, "doosri": 1, "dusri": 1, "doosra": 1,
    "third": 2, "3rd": 2, "three": 2, "teesri": 2, "tisri": 2,
    "fourth": 3, "4th": 3, "four": 3, "chauthi": 3,
    "fifth": 4, "5th": 4, "five": 4, "last": -1,
}


def parse_ordinal(text: str) -> int | None:
    """'tell me more about the second news' -> 1. Returns None if absent."""
    for w in re.findall(r"[a-z0-9]+", text.lower()):
        if w in _ORDINALS:
            return _ORDINALS[w]
        if w.isdigit() and 0 < int(w) < 20:
            return int(w) - 1
    return None


def has_word(text: str, *phrases: str) -> bool:
    """Whole-word/phrase match (avoids 'note' matching 'notepad')."""
    t = text.lower()
    return any(re.search(r"(?<![a-z0-9])" + re.escape(p.lower()) + r"(?![a-z0-9])", t) for p in phrases)
