"""
core/embeddings.py — Fast MiniLM embeddings for ChromaDB.

Chroma's default ONNX MiniLM pads EVERY input to 256 tokens, so embedding a
6-word query cost a full 256-token forward pass (0.3-0.8 s on this laptop).
Mean pooling ignores padding, so padding only to the longest input in the
batch gives the same vectors (stored memories stay compatible) at ~20 ms.
We also cap ONNX threads: tiny models run faster on 2 threads than spread
across 4 P-cores + 8 E-cores.
"""

from __future__ import annotations

import os
import threading
from functools import cached_property

from chromadb.utils.embedding_functions.onnx_mini_lm_l6_v2 import ONNXMiniLM_L6_V2


class FastMiniLM(ONNXMiniLM_L6_V2):
    def __init__(self, threads: int = 2, low_memory: bool = False, **kw) -> None:
        super().__init__(**kw)
        self._threads = threads
        # low_memory: no ONNX arena. The arena keeps the largest batch's buffers forever
        # (+380 MB after indexing 219 files in testing); fine for tiny queries, bad for bulk indexing.
        self._low_memory = low_memory

    @cached_property
    def tokenizer(self):
        tok = self.Tokenizer.from_file(os.path.join(self.DOWNLOAD_PATH, self.EXTRACTED_FOLDER_NAME, "tokenizer.json"))
        tok.enable_truncation(max_length=256)
        tok.enable_padding(pad_id=0, pad_token="[PAD]")  # pad to longest in batch, not to 256
        return tok

    def _forward(self, documents, batch_size: int = 32):
        if self._low_memory:
            batch_size = 2
        import numpy as np
        out = []
        for i in range(0, len(documents), batch_size):
            enc = self.tokenizer.encode_batch(list(documents[i:i + batch_size]))  # padded to longest in batch
            ids = np.array([e.ids for e in enc], dtype=np.int64)
            mask = np.array([e.attention_mask for e in enc], dtype=np.int64)
            hidden = self.model.run(None, {"input_ids": ids, "attention_mask": mask,
                                           "token_type_ids": np.zeros_like(ids)})[0]
            m = np.broadcast_to(np.expand_dims(mask, -1), hidden.shape)
            emb = np.sum(hidden * m, 1) / np.clip(m.sum(1), 1e-9, None)
            out.append(self._normalize(emb).astype(np.float32))
        return np.concatenate(out)

    @cached_property
    def model(self):
        so = self.ort.SessionOptions()
        so.log_severity_level = 3
        so.intra_op_num_threads = self._threads
        so.inter_op_num_threads = 1
        if self._low_memory:
            so.enable_cpu_mem_arena = False
            so.enable_mem_pattern = False
        so.graph_optimization_level = self.ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        return self.ort.InferenceSession(os.path.join(self.DOWNLOAD_PATH, self.EXTRACTED_FOLDER_NAME, "model.onnx"),
                                         providers=["CPUExecutionProvider"], sess_options=so)


_shared: FastMiniLM | None = None
_lock = threading.Lock()


def get_embedder() -> FastMiniLM:
    """One model instance for memory + file search (no duplicate loads)."""
    global _shared
    with _lock:
        if _shared is None:
            _shared = FastMiniLM()
        return _shared
