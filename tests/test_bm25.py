from musafir import db
from musafir.index import bm25


def make_conn(tmp_path, pages):
    """pages: {title: text}. Each page becomes one document with one chunk."""
    conn = db.connect(tmp_path / "t.db")
    for doc_id, (title, text) in enumerate(pages.items(), start=1):
        conn.execute("INSERT INTO documents (id, url, title) VALUES (?, ?, ?)",
                     (doc_id, f"https://x.com/{doc_id}", title))
        conn.execute("INSERT INTO chunks (id, doc_id, position, text) VALUES (?, ?, 0, ?)", (doc_id, doc_id, text))
    bm25.build_index(conn)
    return conn


def test_query_is_escaped():
    assert bm25.to_fts_query('SQLite "FTS5"; DROP TABLE x--') == '"sqlite" OR "fts5" OR "drop" OR "table" OR "x"'
    assert bm25.to_fts_query("?!") == ""
    assert bm25.to_fts_query("how do I make a CDN") == '"cdn"'  # stopwords dropped
    assert bm25.to_fts_query("to be or") == '"to" OR "be" OR "or"'  # unless nothing else is left


def test_title_matches_rank_higher(tmp_path):
    conn = make_conn(tmp_path, {
        "Cooking pasta": "This page mentions sqlite once among many other words about food and sauce.",
        "SQLite full text search": "How to use the FTS5 extension.",
    })
    results = bm25.keyword_search(conn, "sqlite")
    assert [chunk_id for chunk_id, _ in results] == [2, 1]
    assert results[0][1] > results[1][1] > 0


def test_stemming_matches_word_forms(tmp_path):
    conn = make_conn(tmp_path, {"Postgres": "Creating indexes speeds up queries."})
    assert bm25.keyword_search(conn, "index query")[0][0] == 1


def test_build_index_is_incremental(tmp_path):
    conn = make_conn(tmp_path, {"A": "alpha"})
    assert bm25.build_index(conn) == 0
    conn.execute("INSERT INTO chunks (id, doc_id, position, text) VALUES (2, 1, 1, 'beta')")
    assert bm25.build_index(conn) == 1
    assert bm25.keyword_search(conn, "beta")[0][0] == 2


def test_no_words_no_results(tmp_path):
    assert bm25.keyword_search(make_conn(tmp_path, {"A": "alpha"}), "!!!") == []


def test_index_is_built_in_batches(tmp_path):
    from musafir import db

    conn = db.connect(tmp_path / "t.db")
    conn.execute("INSERT INTO documents (id, url, title) VALUES (1, 'https://x.com', 'X')")
    conn.executemany("INSERT INTO chunks (id, doc_id, position, text) VALUES (?, 1, ?, 'word')",
                     [(i, i) for i in range(1, 8)])
    assert bm25.build_index(conn, batch=3) == 7
    assert bm25.build_index(conn, batch=3) == 0


def test_chunks_with_every_word_are_enough_when_there_are_plenty(tmp_path):
    chunks = {f"both {i}": "delhi court ruling" for i in range(3)}
    chunks.update({f"one {i}": "delhi weather today" for i in range(3)})
    conn = make_conn(tmp_path, chunks)
    queries = []
    conn.set_trace_callback(queries.append)
    assert len(bm25.keyword_search(conn, "delhi court", limit=3)) == 3
    assert sum("MATCH" in q for q in queries) == 1  # the any-word search (slow on a big index) never ran
    assert len(bm25.keyword_search(conn, "delhi court", limit=5)) == 5  # too few with both: topped up
