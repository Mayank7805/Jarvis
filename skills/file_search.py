"""
skills/file_search.py — Semantic search over folders listed in config
(skills.file_search_folders). "pull up my ML notes" -> opens the best match.

Index lives in data/file_index (ChromaDB, ONNX MiniLM embeddings). It is built
in a background thread and refreshed incrementally (by mtime), so startup and
the voice loop never wait on it. Text extraction:
    .txt .md .py .js .ts .json .csv  -> read directly
    .ipynb                           -> markdown + code cells
    .pdf                             -> pypdf (first 10 pages)
    .docx                            -> word/document.xml via zipfile (no extra dep)
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
import zipfile
from pathlib import Path

from core.agent.registry import ToolResult
from core.config import PROJECT_ROOT
from core.embeddings import get_embedder

log = logging.getLogger(__name__)
logging.getLogger("pypdf").setLevel(logging.ERROR)
INDEX_DIR = PROJECT_ROOT / "data" / "file_index"
MAX_FILE_BYTES = 5_000_000
CHUNK = 1000
# OneDrive "files on demand": reading these would download them from the cloud.
_CLOUD_ONLY = 0x00400000 | 0x00040000 | 0x00001000  # RECALL_ON_DATA_ACCESS | RECALL_ON_OPEN | OFFLINE
MAX_FILES = 3000
SKIP_DIRS = {"node_modules", ".git", "venv", ".venv", "__pycache__", "dist", "build", ".idea", ".vscode"}


def extract_text(path: Path) -> str:
    ext = path.suffix.lower()
    try:
        if ext == ".ipynb":
            nb = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
            return "\n".join("".join(c.get("source", [])) for c in nb.get("cells", []))
        if ext == ".pdf":
            from pypdf import PdfReader  # small pure-python PDF text extractor
            reader = PdfReader(str(path))
            return "\n".join((p.extract_text() or "") for p in reader.pages[:5])
        if ext == ".docx":
            with zipfile.ZipFile(path) as z:
                xml = z.read("word/document.xml").decode("utf-8", errors="ignore")
            return re.sub(r"<[^>]+>", " ", xml.replace("</w:p>", "\n"))
        return path.read_text(encoding="utf-8", errors="ignore")
    except Exception as e:
        log.debug("extract failed %s: %s", path, e)
        return ""


def chunk_text(text: str, size: int = CHUNK) -> list[str]:
    text = re.sub(r"\s+", " ", text).strip()
    return [text[i:i + size] for i in range(0, min(len(text), size * 4), size)] or []  # first ~4000 chars identify a doc


class FileIndex:
    def __init__(self, folders: list[str], extensions: list[str]) -> None:
        self.folders = [Path(os.path.expandvars(os.path.expanduser(f))) for f in folders]
        self.extensions = {e.lower() for e in extensions}
        self._col = None
        self._lock = threading.Lock()
        self.ready = threading.Event()
        self.last_indexed = 0.0
        self._index_embedder = None  # separate instance so indexing runs single-threaded

    def _collection(self):
        if self._col is None:
            import chromadb
            from core.embeddings import get_embedder
            INDEX_DIR.mkdir(parents=True, exist_ok=True)
            client = chromadb.PersistentClient(path=str(INDEX_DIR))
            from core.memory import open_collection
            self._col = open_collection(client, "files", get_embedder())
        return self._col

    def iter_files(self):
        for root in self.folders:
            if not root.exists():
                continue
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
                for fn in filenames:
                    p = Path(dirpath) / fn
                    if p.suffix.lower() in self.extensions:
                        yield p

    def build(self) -> int:
        """Incremental (re)index. Returns number of files (re)embedded."""
        if not self.folders:
            self.ready.set()
            return 0
        from core.audio_state import audio_state
        from core.embeddings import FastMiniLM
        col = self._collection()
        embed = self._index_embedder or FastMiniLM(threads=1, low_memory=True)
        self._index_embedder = embed
        with self._lock:
            existing = col.get(include=["metadatas"])
        known: dict[str, tuple[float, list[str]]] = {}
        for id_, meta in zip(existing["ids"], existing["metadatas"]):
            known.setdefault(meta["path"], (meta.get("mtime", 0), []))[1].append(id_)
        seen, changed = set(), 0
        for p in self.iter_files():
            while audio_state.in_conversation or audio_state.is_speaking:  # never compete with a live turn
                time.sleep(1)
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_size > MAX_FILE_BYTES or getattr(st, "st_file_attributes", 0) & _CLOUD_ONLY:
                continue
            if len(seen) >= MAX_FILES:
                break
            key = str(p)
            seen.add(key)
            if key in known and abs(known[key][0] - st.st_mtime) < 1:
                continue
            text = extract_text(p)
            chunks = chunk_text(f"{p.stem.replace('_', ' ')}\n{text}") or [p.stem]
            vectors = embed(chunks)
            base = hashlib.md5(key.encode()).hexdigest()
            with self._lock:
                if key in known:
                    col.delete(ids=known[key][1])
                col.add(ids=[f"{base}-{i}" for i in range(len(chunks))], documents=chunks, embeddings=vectors,
                        metadatas=[{"path": key, "name": p.name, "mtime": st.st_mtime}] * len(chunks))
            changed += 1
            self.ready.set()  # searchable as soon as the first files are in
            time.sleep(0.05)
        with self._lock:
            for gone in set(known) - seen:
                col.delete(ids=known[gone][1])
        self.last_indexed = time.time()
        self.ready.set()
        self._index_embedder = None  # free the indexing-only ONNX session until the next refresh
        import gc
        gc.collect()
        log.info("File index updated: %d files changed, %d total", changed, len(seen))
        return changed

    def build_async(self, delay_s: float = 60, every_s: float = 6 * 3600) -> None:
        """Index on an idle-priority thread: starts after `delay_s`, refreshes every `every_s`."""
        def loop():
            _lower_thread_priority()
            time.sleep(delay_s)
            while True:
                try:
                    self.build()
                except Exception as e:
                    log.error("File indexing failed: %s", e)
                    self.ready.set()
                time.sleep(every_s)
        threading.Thread(target=loop, name="file-index", daemon=True).start()

    def search(self, query: str, n: int = 5) -> list[dict]:
        if not self.folders:
            return []
        col = self._collection()
        if col.count() == 0:
            return []
        with self._lock:
            res = col.query(query_embeddings=get_embedder()([query]), n_results=min(n * 4, col.count()),
                            include=["metadatas", "distances"])
        q_words = set(re.findall(r"\w+", query.lower())) - {"my", "the", "notes", "file", "files"}
        best: dict[str, dict] = {}
        for meta, dist in zip(res["metadatas"][0], res["distances"][0]):
            score = -dist
            name = meta["name"].lower()
            score += 0.15 * sum(1 for w in q_words if w in name)  # filename matches matter
            if meta["path"] not in best or score > best[meta["path"]]["score"]:
                best[meta["path"]] = {"path": meta["path"], "name": meta["name"], "score": score}
        return sorted(best.values(), key=lambda r: r["score"], reverse=True)[:n]


def _lower_thread_priority() -> None:
    """Windows: make the current thread idle-priority (ONNX runs on this thread with 1 intra-op thread)."""
    try:
        import ctypes
        ctypes.windll.kernel32.SetThreadPriority(ctypes.windll.kernel32.GetCurrentThread(), -15)  # IDLE
    except Exception:
        pass


_index: FileIndex | None = None


def get_index() -> FileIndex:
    global _index
    if _index is None:
        from core.config import get_config
        cfg = get_config().skills
        _index = FileIndex(cfg.file_search_folders, cfg.file_search_extensions)
    return _index


_FILLER = re.compile(r"\b(pull up|find|search( for)?|open|show( me)?|look for|locate|get|my|the|files?|documents?|"
                     r"dhundo|dikhao|kholo|wala|wali|please)\b", re.I)


def find_files(query: str, open_best: bool = True) -> ToolResult:
    idx = get_index()
    if not idx.folders:
        return ToolResult(False, "No folders are set up for file search. Add them under skills.file_search_folders in the config.")
    if not idx.ready.is_set():
        idx.ready.wait(timeout=3)
    q = _FILLER.sub(" ", query).strip() or query
    hits = idx.search(q)
    if not hits:
        msg = "I'm still indexing your files, try again in a minute." if not idx.ready.is_set() else f"I couldn't find anything about {q}."
        return ToolResult(False, msg)
    try:
        from server.event_bus import event_bus
        event_bus.broadcast("content_update", {"type": "files", "payload": {"query": q, "results": hits}})
    except Exception:
        pass
    top = hits[0]
    if open_best:
        try:
            os.startfile(top["path"])
        except OSError as e:
            return ToolResult(False, f"I found {top['name']} but couldn't open it: {e}")
    others = f" I found {len(hits) - 1} other matches too, they're on the HUD." if len(hits) > 1 else ""
    return ToolResult(True, f"Opened {top['name']}.{others}", data=hits)
