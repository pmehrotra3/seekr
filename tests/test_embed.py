import os

import numpy as np

from musafir import db
from musafir.index import embed


def test_similar_meanings_get_close_vectors():
    cat, kitten, sql = embed.embed_texts(["a cat sleeping", "a small kitten napping", "SQL database index"])
    assert np.isclose(np.linalg.norm(cat), 1.0, atol=1e-3)
    assert cat @ kitten > cat @ sql


def test_vector_index_finds_nearest_chunk(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    vectors = {1: [1.0, 0.0], 2: [0.0, 1.0], 3: [0.6, 0.8]}
    for chunk_id, vector in vectors.items():
        conn.execute("INSERT INTO embeddings VALUES (?, ?)", (chunk_id, np.array(vector, np.float32).tobytes()))
    index = embed.VectorIndex(conn)
    results = index.search(np.array([0.0, 1.0], np.float32), k=2)
    assert [chunk_id for chunk_id, _ in results] == [2, 3]
    assert abs(results[1][1] - 0.8) < 1e-3


def test_embed_chunks_is_incremental(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    conn.execute("INSERT INTO documents (id, url, title) VALUES (1, 'https://x.com', 'X')")
    conn.execute("INSERT INTO chunks (doc_id, position, text) VALUES (1, 0, 'hello world')")
    assert embed.embed_chunks(conn) == 1
    assert embed.embed_chunks(conn) == 0


def test_embed_chunks_walks_forward_and_skips_embedded_ones(tmp_path):
    # Each batch used to re-read every chunk from the first one: with millions embedded it took days.
    conn = db.connect(tmp_path / "t.db")
    conn.execute("INSERT INTO documents (id, url, title) VALUES (1, 'https://x.com', 'X')")
    conn.executemany("INSERT INTO chunks (id, doc_id, position, text) VALUES (?, 1, ?, 'words')",
                     [(i, i) for i in range(1, 8)])
    conn.execute("INSERT INTO embeddings VALUES (3, ?)", (np.zeros(384, np.float32).tobytes(),))  # done before
    batches = []
    conn.set_trace_callback(lambda sql: batches.append(sql) if sql.startswith("SELECT c.id") else None)
    assert embed.embed_chunks(conn, batch_size=2) == 6
    assert len(batches) == 4  # 3 batches of new chunks, then one that finds none
    assert {row[0] for row in conn.execute("SELECT chunk_id FROM embeddings")} == set(range(1, 8))
    plan = conn.execute("EXPLAIN QUERY PLAN " + batches[-1]).fetchall()  # the query as embed_chunks ran it
    assert not [step for step in plan if step[3].startswith("SCAN")]  # starts at the last chunk, not the first


def test_empty_index_returns_nothing(tmp_path):
    assert embed.VectorIndex(db.connect(tmp_path / "t.db")).search(np.zeros(384, np.float32)) == []


def test_uses_the_gpu_when_available():
    import torch
    gpus = {"cuda": torch.cuda.is_available(), "xpu": hasattr(torch, "xpu") and torch.xpu.is_available(),
            "mps": torch.backends.mps.is_available()}
    if any(gpus.values()):
        assert gpus[embed.best_device()]


def add_vectors(conn, vectors):
    for chunk_id, vector in vectors.items():
        conn.execute("INSERT INTO embeddings VALUES (?, ?)", (chunk_id, np.array(vector, np.float32).tobytes()))
    conn.commit()


def test_snapshot_reads_only_new_vectors(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    add_vectors(conn, {1: [1.0, 0.0], 2: [0.0, 1.0]})
    ids, matrix, bits = embed.load_vectors(conn)
    assert list(ids) == [1, 2] and matrix.dtype == np.float16
    assert (tmp_path / "t.db.vectors.f16").exists()
    conn.execute("UPDATE embeddings SET vector = ? WHERE chunk_id = 1", (np.array([9.0, 9.0], np.float32).tobytes(),))
    add_vectors(conn, {3: [0.6, 0.8]})
    ids, matrix, bits = embed.load_vectors(conn)
    assert list(ids) == [1, 2, 3]
    assert matrix[0].tolist() == [1.0, 0.0]  # row 1 came from the snapshot, not from SQLite
    assert np.allclose(matrix[2], [0.6, 0.8], atol=1e-3)


def test_stale_snapshot_is_rebuilt(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    add_vectors(conn, {1: [1.0, 0.0], 2: [0.0, 1.0]})
    embed.load_vectors(conn)
    conn.execute("DELETE FROM embeddings")
    add_vectors(conn, {1: [0.0, 1.0]})
    ids, matrix, bits = embed.load_vectors(conn)
    assert list(ids) == [1] and matrix[0].tolist() == [0.0, 1.0]


def test_cpu_threads_leave_room_on_big_hybrid_cpus():
    import torch

    from musafir import config

    assert 1 <= config.CPU_THREADS <= (os.cpu_count() or 1)
    assert torch.get_num_threads() == config.CPU_THREADS


def test_snapshot_appends_new_vectors_without_rewriting(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    add_vectors(conn, {1: [1.0, 0.0], 2: [0.0, 1.0]})
    assert embed.sync_snapshot(conn) == 2
    vectors = tmp_path / "t.db.vectors.f16"
    inode = vectors.stat().st_ino
    add_vectors(conn, {3: [0.6, 0.8]})
    assert embed.sync_snapshot(conn) == 1  # only the new one
    assert embed.sync_snapshot(conn) == 0
    assert vectors.stat().st_ino == inode and vectors.stat().st_size == 3 * 2 * 2  # same file, appended to


def test_snapshot_drops_a_half_written_row(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    add_vectors(conn, {1: [1.0, 0.0]})
    embed.sync_snapshot(conn)
    with open(tmp_path / "t.db.vectors.f16", "ab") as file:  # a crash after writing vectors, before their ids
        file.write(b"\x00" * 3)
    add_vectors(conn, {2: [0.0, 1.0]})
    ids, matrix, bits = embed.load_vectors(conn)
    assert list(ids) == [1, 2] and matrix.tolist() == [[1.0, 0.0], [0.0, 1.0]]


def test_bit_search_then_rescoring_finds_the_true_nearest(tmp_path, monkeypatch):
    from musafir import config

    rng = np.random.default_rng(0)
    vectors = rng.normal(size=(5000, 384)).astype(np.float32)
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
    conn = db.connect(tmp_path / "t.db")
    conn.executemany("INSERT INTO embeddings VALUES (?, ?)", [(i + 1, v.tobytes()) for i, v in enumerate(vectors)])
    conn.commit()
    monkeypatch.setattr(config, "VECTOR_RESCORE", 500)  # a tenth of the chunks get an exact score
    index = embed.VectorIndex(conn)
    found = 0
    for source, query in enumerate(vectors[:20] + 0.03 * rng.normal(size=(20, 384)).astype(np.float32), start=1):
        query /= np.linalg.norm(query)
        exact = set((np.argsort(-(vectors @ query))[:10] + 1).tolist())
        results = index.search(query, k=10)
        assert results[0][0] == source  # the near copy always comes first, with its exact score
        assert abs(results[0][1] - float(vectors[source - 1] @ query)) < 1e-2
        found += len(exact & {chunk_id for chunk_id, _ in results})
    assert found / 200 > 0.8  # random vectors are the hardest case; real embeddings: measured in docs/benchmarks.md
