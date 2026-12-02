from musafir import db
from musafir.index import bm25, embed, extract, pagerank, publish
from musafir.search import ranker


def add_page(conn, url, words):
    doc = {"title": words.split()[0].title(), "description": "", "published": "", "language": "en",
           "text": (words + " ") * 20, "image": "", "video": ""}
    extract.save_document(conn, url, doc)
    conn.commit()


def test_publish_adds_new_pages_drops_gone_ones_and_vectors_follow(tmp_path):
    conn = db.connect(tmp_path / "crawl.db")
    conn.execute(pagerank.SCHEMA)
    add_page(conn, "https://x.com/rust", "rust ownership borrowing lifetimes")
    add_page(conn, "https://x.com/old", "cobol mainframe batch jobs")
    bm25.build_index(conn)
    embed.embed_chunks(conn)
    serve = tmp_path / "serve.db"
    publish.publish(conn, serve)  # the first time: a full copy
    engine = ranker.SearchEngine(db.connect(serve))
    assert [r["url"] for r in engine.search("cobol mainframe", mode="bm25")] == ["https://x.com/old"]

    db.forget_document(conn, "https://x.com/old")  # e.g. refetched and changed, or gone
    add_page(conn, "https://x.com/sqlite", "sqlite write ahead logging readers writers")
    bm25.build_index(conn)  # keywords now, vectors later
    counts = publish.publish(conn, serve)
    assert counts["removed"] == 1 and counts["new_pages"] == 1 and counts["new_vectors"] == 0
    assert [r["url"] for r in engine.search("write ahead logging", mode="bm25")] == ["https://x.com/sqlite"]
    assert engine.search("cobol mainframe", mode="bm25") == []
    assert "https://x.com/old" not in [r["url"] for r in engine.search("cobol mainframe", mode="vector")]

    embed.embed_chunks(conn)
    assert publish.publish(conn, serve)["new_vectors"] == 1
    engine.refresh()  # the server does this every REFRESH_SECONDS
    assert engine.search("database journal for concurrent readers", mode="vector")[0]["url"] == \
        "https://x.com/sqlite"
    assert publish.publish(conn, serve) == {"removed": 0, "new_pages": 0, "keyword_index": 0, "new_vectors": 0}


def test_server_reloads_vectors_only_when_a_publish_finished(tmp_path):
    conn = db.connect(tmp_path / "crawl.db")
    conn.execute(pagerank.SCHEMA)
    add_page(conn, "https://x.com/a", "alpha beta gamma")
    bm25.build_index(conn)
    embed.embed_chunks(conn)
    serve = tmp_path / "serve.db"
    publish.publish(conn, serve)
    publish.publish(conn, serve)
    out = db.connect(serve)
    engine = ranker.SearchEngine(out)
    before = engine.vectors
    out.execute("INSERT INTO embeddings SELECT chunk_id + 100, vector FROM embeddings")  # a publish half done
    out.commit()
    engine.refresh()
    assert engine.vectors is before


def test_publish_upgrades_an_old_keyword_index_that_cannot_delete(tmp_path):
    conn = db.connect(tmp_path / "crawl.db")
    conn.execute(pagerank.SCHEMA)
    add_page(conn, "https://x.com/old", "cobol mainframe batch jobs")
    bm25.build_index(conn)
    serve = tmp_path / "serve.db"
    publish.publish(conn, serve)
    out = db.connect(serve)  # make it look like an export from before deletes were allowed
    out.execute("DROP TABLE chunks_fts")
    out.execute("CREATE VIRTUAL TABLE chunks_fts USING fts5(title, text, tokenize = 'porter unicode61', content = '')")
    bm25.build_index(out)
    out.close()
    db.forget_document(conn, "https://x.com/old")
    add_page(conn, "https://x.com/new", "sqlite write ahead logging")
    bm25.build_index(conn)
    assert publish.publish(conn, serve)["removed"] == 1  # used to fail: cannot DELETE from contentless fts5
    engine = ranker.SearchEngine(db.connect(serve))
    assert engine.search("cobol mainframe", mode="bm25") == []
    assert [r["url"] for r in engine.search("write ahead logging", mode="bm25")] == ["https://x.com/new"]
