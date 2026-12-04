"""`musafir publish data/serve.db`: bring the live search database up to date in place, without a restart.

`export` writes a whole new copy (hours with millions of pages), so new pages waited for it. Publishing copies
only what changed since last time: new pages (searchable by keyword at once), new vectors (as the GPU makes them),
and drops pages that were refetched or are gone. The server picks it all up within REFRESH_SECONDS.
"""
import time
from pathlib import Path

from musafir import db
from musafir.index import bm25, embed, export, pagerank

STATE = "CREATE TABLE IF NOT EXISTS publish_state (key TEXT PRIMARY KEY, value INTEGER NOT NULL)"


def get_state(out, key):
    row = out.execute("SELECT value FROM publish_state WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def set_state(out, key, value):
    out.execute("INSERT OR REPLACE INTO publish_state VALUES (?, ?)", (key, value))


def drop_documents(out, doc_ids, batch=1000):
    """Remove these documents with their chunks, keyword index rows and vectors."""
    for start in range(0, len(doc_ids), batch):
        ids = [(doc_id,) for doc_id in doc_ids[start : start + batch]]
        chunk_ids = [(row[0],) for doc_id in ids for row in
                     out.execute("SELECT id FROM chunks WHERE doc_id = ?", doc_id)]
        out.executemany("DELETE FROM chunks_fts WHERE rowid = ?", chunk_ids)
        out.executemany("DELETE FROM embeddings WHERE chunk_id = ?", chunk_ids)
        out.executemany("DELETE FROM chunks WHERE doc_id = ?", ids)
        out.executemany("DELETE FROM documents WHERE id = ?", ids)
        out.commit()


def upgrade_keyword_index(out):
    """Rebuild a keyword index made before it allowed deletes (older exports). One transaction, so the server
    keeps searching the old index until the new one is complete."""
    row = out.execute("SELECT sql FROM sqlite_master WHERE name = 'chunks_fts'").fetchone()
    if not row or "contentless_delete" in row[0]:
        return False
    out.execute("BEGIN IMMEDIATE")
    out.execute("DROP TABLE chunks_fts")
    out.execute(bm25.FTS_SCHEMA)
    out.execute("""INSERT INTO chunks_fts (rowid, title, text)
                   SELECT c.id, d.title, c.text FROM chunks c JOIN documents d ON d.id = c.doc_id""")
    out.commit()
    return True


def publish(conn, out_path, ranks=False):
    """Copy what changed into out_path (a full export if it doesn't exist yet). Returns counts.

    ranks: also replace PageRank (after `musafir rank`; the server then reloads it, which takes a while).
    """
    out_path = Path(out_path)
    if not out_path.exists():
        return export.export(conn, out_path)
    source = conn.execute("PRAGMA database_list").fetchone()[2]
    out = db.connect(out_path)
    out.execute(STATE)
    out.execute(pagerank.SCHEMA)
    upgrade_keyword_index(out)
    out.executescript(bm25.FTS_SCHEMA)
    if get_state(out, "vectors_version") is None:  # from now on the server reloads only when publish says so,
        set_state(out, "vectors_version", 0)        # never halfway through a publish
        set_state(out, "ranks_version", 0)
        out.commit()
    out.execute("ATTACH DATABASE ? AS src", (source,))
    counts = {}

    # Pages refetched (a new document replaced the old one) or gone (404, now blocked by robots.txt)
    gone = [row[0] for row in out.execute(
        "SELECT id FROM main.documents WHERE id NOT IN (SELECT id FROM src.documents)")]
    drop_documents(out, gone)
    counts["removed"] = len(gone)

    # New documents: ids only grow, so new means above the newest one seen last time
    last_doc = get_state(out, "last_doc")
    if last_doc is None:  # first publish into a full export: it has every document up to its newest
        last_doc = out.execute("SELECT IFNULL(MAX(id), 0) FROM main.documents").fetchone()[0]
    newest_doc = conn.execute("SELECT IFNULL(MAX(id), 0) FROM documents").fetchone()[0]
    cur = out.execute(f"INSERT OR IGNORE INTO main.documents SELECT d.* FROM src.documents d "
                      f"WHERE d.id > ? AND d.id <= ? AND {export.KEEP}", (last_doc, newest_doc))
    counts["new_pages"] = cur.rowcount
    for column in ("image", "video"):  # site logos and promos: the same picture on many pages
        out.execute(f"""UPDATE main.documents SET {column} = '' WHERE id > ? AND {column} IN (
                        SELECT {column} FROM main.documents WHERE {column} != ''
                        GROUP BY {column} HAVING COUNT(*) > ?)""", (last_doc, export.LOGO_PAGES))
    out.execute("""INSERT OR IGNORE INTO main.chunks SELECT c.* FROM src.chunks c
                   WHERE c.doc_id IN (SELECT id FROM main.documents WHERE id > ?)""", (last_doc,))
    set_state(out, "last_doc", newest_doc)
    out.commit()
    counts["keyword_index"] = bm25.build_index(out)

    # New vectors, for new pages and for pages published earlier with keywords only. The embedder works
    # forward through chunk ids, so new vectors are the ones above the newest published.
    last_vector = out.execute("SELECT IFNULL(MAX(chunk_id), 0) FROM main.embeddings").fetchone()[0]
    cur = out.execute("""INSERT OR IGNORE INTO main.embeddings SELECT e.* FROM src.embeddings e WHERE e.chunk_id > ?
                         AND EXISTS (SELECT 1 FROM main.chunks c WHERE c.id = e.chunk_id)""", (last_vector,))
    counts["new_vectors"] = cur.rowcount
    out.execute("DELETE FROM main.sites")
    out.execute("INSERT INTO main.sites SELECT * FROM src.sites")
    if ranks:
        out.execute("DELETE FROM main.pagerank")
        out.execute("INSERT INTO main.pagerank SELECT p.* FROM src.pagerank p "
                    "WHERE p.doc_id IN (SELECT id FROM main.documents)")
    out.commit()
    out.execute("DETACH DATABASE src")
    if counts["new_vectors"]:
        embed.sync_snapshot(out)  # the snapshot first: the server reloads vectors only once it's complete
        set_state(out, "vectors_version", time.time_ns())  # tells the server to reload the vectors
    if ranks:
        set_state(out, "ranks_version", time.time_ns())  # and PageRank and site scores (slow: only when asked)
    out.commit()
    out.close()
    return counts
