"""Embeddings: turn text into vectors on the GPU, and find the nearest vectors fast."""
import os
import time
from pathlib import Path

import numpy as np
import torch
from sentence_transformers import SentenceTransformer

from musafir import config

torch.set_num_threads(config.CPU_THREADS)

# BGE models are trained to expect this prefix on short search queries (not on passages).
QUERY_PREFIX = "Represent this sentence for searching relevant passages: "
_model = None


def best_device():
    if config.DEVICE:
        return config.DEVICE
    if torch.cuda.is_available():
        return "cuda"  # NVIDIA GPU
    if hasattr(torch, "xpu") and torch.xpu.is_available():
        return "xpu"  # Intel Arc GPU (needs the +xpu build of PyTorch)
    if torch.backends.mps.is_available():
        return "mps"  # Apple Silicon GPU (Metal)
    return "cpu"


def get_model():
    """Load the model once, on the best device. Half precision is ~2x faster on a GPU."""
    global _model
    if _model is None:
        _model = SentenceTransformer(config.EMBED_MODEL, device=best_device())
        if best_device() != "cpu":
            _model.half()
    return _model


def embed_texts(texts):
    vectors = get_model().encode(texts, batch_size=config.EMBED_BATCH, normalize_embeddings=True)
    return vectors.astype(np.float32)


def embed_query(query):
    return embed_texts([QUERY_PREFIX + query])[0]


def embed_chunks(conn, batch_size=1024, until=None):
    """Embed every chunk that has no vector yet (or stop at `until`, a time.monotonic() value).
    The page title goes in too, for context."""
    # Walk forward from the last chunk seen: starting from the first chunk every batch re-read every chunk already
    # embedded (millions, with Wikipedia), and the job slowed down the further it got.
    sql = """SELECT c.id, d.title, c.text FROM chunks c JOIN documents d ON d.id = c.doc_id
             LEFT JOIN embeddings e ON e.chunk_id = c.id WHERE c.id > ? AND e.chunk_id IS NULL ORDER BY c.id LIMIT ?"""
    total, last = 0, 0
    while (until is None or time.monotonic() < until) and (rows := conn.execute(sql, (last, batch_size)).fetchall()):
        last = rows[-1]["id"]
        vectors = embed_texts([f"{row['title']}\n{row['text']}" for row in rows])
        conn.executemany(
            "INSERT INTO embeddings VALUES (?, ?)",
            [(row["id"], vector.tobytes()) for row, vector in zip(rows, vectors, strict=False)],
        )
        conn.commit()
        total += len(rows)
        print(f"  embedded {total} chunks on {best_device()}...", flush=True)
    return total


def snapshot_paths(conn):
    """Vector snapshot files next to the database file (None for an in-memory database)."""
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    return (Path(path + ".vectors.npy"), Path(path + ".ids.npy")) if path else (None, None)


def load_vectors(conn, batch=100_000):
    """(chunk ids, float16 matrix) for every embedding.

    Reading 2M vectors out of SQLite takes minutes, so a snapshot is kept next to the database and only the
    rows added since (chunk ids only grow) are read from SQLite.
    """
    vec_path, id_path = snapshot_paths(conn)
    ids, matrix = np.zeros(0, np.int64), np.zeros((0, 0), np.float16)
    if vec_path and vec_path.exists() and id_path.exists():
        ids, matrix = np.load(id_path), np.load(vec_path, mmap_mode="r")
        newest = conn.execute("SELECT IFNULL(MAX(chunk_id), 0) FROM embeddings").fetchone()[0]
        if len(ids) and newest < ids[-1]:  # the database was rebuilt: the snapshot is stale
            ids, matrix = np.zeros(0, np.int64), np.zeros((0, 0), np.float16)
    last = int(ids[-1]) if len(ids) else 0
    count = conn.execute("SELECT COUNT(*) FROM embeddings WHERE chunk_id > ?", (last,)).fetchone()[0]
    if not count:
        return ids, matrix
    dim = matrix.shape[1] if len(matrix) else len(conn.execute(
        "SELECT vector FROM embeddings WHERE chunk_id > ? LIMIT 1", (last,)).fetchone()[0]) // 4
    # Filled in place (on disk, when there's a snapshot): collecting millions of new vectors and then joining
    # them needs twice their size in memory.
    total = len(ids) + count
    if vec_path:
        out = np.lib.format.open_memmap(vec_path.with_suffix(".tmp"), "w+", np.float16, (total, dim))
    else:
        out = np.empty((total, dim), np.float16)
    out_ids = np.empty(total, np.int64)
    filled = len(ids)
    for start in range(0, filled, batch):
        out[start : min(start + batch, filled)] = matrix[start : start + batch]
    out_ids[:filled] = ids
    sql = "SELECT chunk_id, vector FROM embeddings WHERE chunk_id > ? ORDER BY chunk_id LIMIT ?"
    while filled < total and (rows := conn.execute(sql, (last, min(batch, total - filled))).fetchall()):
        out_ids[filled : filled + len(rows)] = [row[0] for row in rows]
        out[filled : filled + len(rows)] = np.frombuffer(b"".join(row[1] for row in rows), np.float32).reshape(-1, dim)
        filled += len(rows)
        last = rows[-1][0]
    ids, matrix = out_ids[:filled], out[:filled]
    if vec_path:  # temporary files, then rename, so a crash never leaves half a snapshot
        out.flush()
        del matrix, out
        with open(id_path.with_suffix(".tmp"), "wb") as f:
            np.save(f, ids)
        if filled < total:  # rows vanished while reading (never expected): rewrite at the true size
            np.save(vec_path.with_suffix(".tmp2"), np.load(vec_path.with_suffix(".tmp"), mmap_mode="r")[:filled])
            os.replace(vec_path.with_suffix(".tmp2.npy"), vec_path.with_suffix(".tmp"))
        os.replace(vec_path.with_suffix(".tmp"), vec_path)
        os.replace(id_path.with_suffix(".tmp"), id_path)
        matrix = np.load(vec_path, mmap_mode="r")
    return ids, matrix


class VectorIndex:
    """All chunk vectors in one matrix on the GPU. Search = one matrix multiplication."""

    def __init__(self, conn):
        self.chunk_ids, matrix = load_vectors(conn)
        device = best_device()
        # float16 everywhere: a quarter of float32's memory (16M chunks: 6 GB, not 25 GB), and on modern CPUs just
        # as fast (measured 736 vs 744 ms for 16M chunks on 3 threads).
        dtype = torch.float16
        # np.array: a writable copy of the memory-mapped snapshot (torch warns about read-only arrays)
        self.matrix = torch.from_numpy(np.array(matrix)).to(device=device, dtype=dtype)

    def search(self, query_vector, k=100):
        """Return [(chunk_id, cosine similarity)], best first."""
        if not len(self.chunk_ids):
            return []
        query = torch.from_numpy(query_vector).to(device=self.matrix.device, dtype=self.matrix.dtype)
        scores = self.matrix @ query  # vectors have length 1, so dot product = cosine similarity
        top = torch.topk(scores, min(k, len(self.chunk_ids)))
        hits = zip(top.values.tolist(), top.indices.tolist(), strict=True)
        return [(int(self.chunk_ids[i]), score) for score, i in hits]
