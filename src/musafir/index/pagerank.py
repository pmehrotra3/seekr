"""Authority: PageRank over the links between crawled pages."""
import json
from array import array

import numpy as np

SCHEMA = "CREATE TABLE IF NOT EXISTS pagerank (doc_id INTEGER PRIMARY KEY, score REAL NOT NULL);"
DAMPING = 0.85  # chance the "random surfer" follows a link instead of jumping to a random page


def link_graph(conn, flush_every=20_000_000):
    """Return (doc_ids, edges): edges is a (k, 2) array of (from, to) positions in doc_ids, one per linked pair.

    Streams the pages twice (URLs first, then links) and keeps links as numbers, not Python tuples: with millions
    of pages, loading every page's link list at once took over 24 GB.
    """
    pages = "FROM pages p JOIN documents d ON d.url = p.url"
    doc_of, ids = {}, set()  # any URL we crawled (before or after redirects) -> its document; duplicates -> original
    for url, final_url, doc_id in conn.execute(f"SELECT p.url, p.final_url, IFNULL(d.duplicate_of, d.id) {pages}"):
        doc_of[url] = doc_of[final_url] = doc_id
        ids.add(doc_id)  # not doc_of.values(): two pages can redirect to one URL
    doc_ids = sorted(ids)
    del ids
    position = {doc_id: i for i, doc_id in enumerate(doc_ids)}
    n = len(doc_ids)
    found, pending = [], array("q")  # each link as one number: from * n + to
    for doc_id, outlinks in conn.execute(f"SELECT IFNULL(d.duplicate_of, d.id), p.outlinks {pages}"):
        source = position.get(doc_id)
        if source is None:  # extracted after the first pass (indexing runs alongside): next time
            continue
        for link in json.loads(outlinks or "[]"):
            target = doc_of.get(link)
            if target is not None and (target := position[target]) != source:
                pending.append(source * n + target)
        if len(pending) >= flush_every:
            found.append(np.unique(np.frombuffer(pending, dtype=np.int64)))
            pending = array("q")
    found.append(np.frombuffer(pending, dtype=np.int64))
    codes = np.unique(np.concatenate(found))
    return doc_ids, np.stack([codes // max(n, 1), codes % max(n, 1)], axis=1)


def pagerank(n, edges, damping=DAMPING, tolerance=1e-10, max_iterations=100):
    """Power iteration. Returns one score per node; the scores add up to 1."""
    if n == 0:
        return np.zeros(0)
    edges = np.array(edges, dtype=np.int64).reshape(-1, 2)
    source, target = edges[:, 0], edges[:, 1]
    out_degree = np.bincount(source, minlength=n)
    rank = np.full(n, 1 / n)
    for _ in range(max_iterations):
        passed_on = np.bincount(target, weights=rank[source] / out_degree[source], minlength=n)
        dangling = rank[out_degree == 0].sum()  # pages with no links share their score with everyone
        new_rank = (1 - damping) / n + damping * (passed_on + dangling / n)
        if np.abs(new_rank - rank).sum() < tolerance:
            return new_rank
        rank = new_rank
    return rank


def compute_pagerank(conn):
    """Rebuild the pagerank table from scratch. Returns (number of pages, number of links)."""
    conn.executescript(SCHEMA)
    doc_ids, edges = link_graph(conn)
    scores = pagerank(len(doc_ids), edges)
    conn.execute("DELETE FROM pagerank")
    conn.executemany("INSERT INTO pagerank VALUES (?, ?)", zip(doc_ids, scores.tolist(), strict=False))
    conn.commit()
    return len(doc_ids), len(edges)
