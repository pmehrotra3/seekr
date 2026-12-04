"""Embeddings: turn text into vectors on the GPU, and find the nearest vectors fast."""
import fcntl
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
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


class Snapshot:
    """Vector files kept next to a database, so the server never reads millions of vectors out of SQLite:

    NAME.ids.i64     chunk ids, in order (int64)
    NAME.vectors.f16 their vectors (float16, `dim` per row): read from disk only to rescore the best matches
    NAME.bits.u64    one bit per dimension (is it > 0?), packed: the only part search keeps in memory
    NAME.vectors.json  {"dim": ...}

    Append-only: a publish adds only its new vectors (rewriting 17 GB every half hour wore out the disk). The ids
    are written last, so a reader that goes by them never sees half a row.
    """

    def __init__(self, db_path):
        self.vectors, self.ids, self.bits = (Path(db_path + suffix) for suffix in (".vectors.f16", ".ids.i64",
                                                                                   ".bits.u64"))
        self.meta, self.lock_path = Path(db_path + ".vectors.json"), Path(db_path + ".vectors.lock")

    def files(self):
        return [self.vectors, self.ids, self.bits, self.meta]

    def lock(self, exclusive):
        """Writers (publish, export) one at a time; readers (the server) wait while a writer rebuilds."""
        file = open(self.lock_path, "a")  # noqa: SIM115 (closed by the caller's `with`)
        fcntl.flock(file, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        return file

    def dim(self):
        return json.loads(self.meta.read_text())["dim"] if self.meta.exists() else None


def snapshot_paths(conn):
    """The Snapshot next to this database (None for an in-memory database)."""
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    return Snapshot(path) if path else None


def sign_bits(vectors):
    """(rows, dim) floats -> (rows, ceil(dim / 64)) uint64: bit i says whether dimension i is above zero."""
    rows, dim = vectors.shape
    packed = np.packbits(vectors > 0, axis=1)
    padded = np.zeros((rows, -(-dim // 64) * 8), np.uint8)
    padded[:, : packed.shape[1]] = packed
    return padded.view(np.uint64)


def sync_snapshot(conn, batch=100_000):
    """Append the vectors added to SQLite since the snapshot was last brought up to date. Returns how many."""
    snap = snapshot_paths(conn)
    with snap.lock(exclusive=True):
        ids = np.fromfile(snap.ids, np.int64) if snap.ids.exists() else np.zeros(0, np.int64)
        newest = conn.execute("SELECT IFNULL(MAX(chunk_id), 0) FROM embeddings").fetchone()[0]
        dim = snap.dim()
        if len(ids) and (newest < ids[-1] or dim is None):  # the database was rebuilt: start again
            ids = np.zeros(0, np.int64)
        if not len(ids):
            for path in snap.files():
                path.unlink(missing_ok=True)
            first = conn.execute("SELECT vector FROM embeddings ORDER BY chunk_id LIMIT 1").fetchone()
            if first is None:
                return 0
            dim = len(first[0]) // 4
            snap.meta.write_text(json.dumps({"dim": dim}))
        words = -(-dim // 64)
        for path, row_bytes in ((snap.vectors, dim * 2), (snap.bits, words * 8)):  # drop what a crash left after
            path.touch()                                                           # the last complete row
            if path.stat().st_size > len(ids) * row_bytes:
                os.truncate(path, len(ids) * row_bytes)
        last, total = (int(ids[-1]) if len(ids) else 0), 0
        sql = "SELECT chunk_id, vector FROM embeddings WHERE chunk_id > ? ORDER BY chunk_id LIMIT ?"
        with open(snap.vectors, "ab") as vec_file, open(snap.bits, "ab") as bit_file, open(snap.ids, "ab") as id_file:
            while rows := conn.execute(sql, (last, batch)).fetchall():
                matrix = np.frombuffer(b"".join(row[1] for row in rows), np.float32).reshape(-1, dim)
                vec_file.write(matrix.astype(np.float16).tobytes())
                bit_file.write(sign_bits(matrix).tobytes())
                vec_file.flush()
                bit_file.flush()
                id_file.write(np.array([row[0] for row in rows], np.int64).tobytes())  # last: the rows are complete
                id_file.flush()
                last, total = rows[-1][0], total + len(rows)
        return total


def load_vectors(conn):
    """(chunk ids, float16 matrix, packed sign bits) for every embedding. The matrix stays on disk (memory-mapped)
    when the database is a file: only the bits are read into memory."""
    snap = snapshot_paths(conn)
    if snap is None:  # an in-memory database: no files, read everything
        rows = conn.execute("SELECT chunk_id, vector FROM embeddings ORDER BY chunk_id").fetchall()
        matrix = np.array([np.frombuffer(row[1], np.float32) for row in rows]).reshape(len(rows), -1)
        return np.array([row[0] for row in rows], np.int64), matrix.astype(np.float16), sign_bits(matrix)
    sync_snapshot(conn)
    with snap.lock(exclusive=False):
        ids = np.fromfile(snap.ids, np.int64) if snap.ids.exists() else np.zeros(0, np.int64)
        if not len(ids):
            return ids, np.zeros((0, 0), np.float16), np.zeros((0, 1), np.uint64)
        dim = snap.dim()
        words = -(-dim // 64)
        bits = np.fromfile(snap.bits, np.uint64, count=len(ids) * words).reshape(len(ids), words)
        matrix = np.memmap(snap.vectors, np.float16, "r", shape=(len(ids), dim))
    return ids, matrix, bits


_threads = None


def _pool():
    global _threads
    if _threads is None:
        _threads = ThreadPoolExecutor(config.CPU_THREADS)
    return _threads


class VectorIndex:
    """Nearest vectors in two steps, so 20M+ vectors fit in about 1 GB of memory:

    1. compare the query's sign bits with every chunk's (Hamming distance: XOR and count, very fast) and keep the
       closest RESCORE chunks;
    2. score just those exactly, with their full vectors read from the file on disk.
    """

    def __init__(self, conn):
        self.chunk_ids, self.matrix, self.bits = load_vectors(conn)

    def search(self, query_vector, k=100, block=1 << 20):
        """Return [(chunk_id, cosine similarity)], best first."""
        if not len(self.chunk_ids):
            return []
        query = np.asarray(query_vector, np.float32)
        query_bits = sign_bits(query[None, :])[0]
        distance = np.empty(len(self.bits), np.uint16)

        def count(start):  # numpy lets go of the GIL here, so blocks run on several cores at once
            part = self.bits[start : start + block]
            np.bitwise_count(part ^ query_bits).sum(axis=1, dtype=np.uint16, out=distance[start : start + block])

        list(_pool().map(count, range(0, len(self.bits), block)))
        keep = min(max(config.VECTOR_RESCORE, k), len(distance))
        rows = np.sort(np.argpartition(distance, keep - 1)[:keep])  # in file order: the disk reads go forward
        scores = np.asarray(self.matrix[rows], np.float32) @ query  # vectors have length 1: dot = cosine
        best = np.argsort(-scores)[:k]
        return [(int(self.chunk_ids[rows[i]]), float(scores[i])) for i in best]
