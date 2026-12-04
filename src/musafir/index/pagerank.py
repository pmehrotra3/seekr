"""Authority: PageRank over the links between crawled pages."""
import json
from array import array

import numpy as np
from scipy import sparse

SCHEMA = "CREATE TABLE IF NOT EXISTS pagerank (doc_id INTEGER PRIMARY KEY, score REAL NOT NULL);"
DAMPING = 0.85  # chance the "random surfer" follows a link instead of jumping to a random page


def unique_sorted(parts):
    """The distinct numbers in these int64 arrays, sorted, without np.unique's extra copies."""
    codes = np.concatenate(parts)
    parts.clear()
    codes.sort()
    if len(codes):
        keep = np.empty(len(codes), bool)
        keep[0] = True
        np.not_equal(codes[1:], codes[:-1], out=keep[1:])
        codes = codes[keep]
    return codes


def link_matrix(n, codes, block=50_000_000):
    """Sorted distinct links (from * n + to) -> n x n sparse matrix, row = from page, column = to page.

    4-byte numbers and no per-link floats beyond one 4-byte 1.0: with 235M links this is ~2 GB, where arrays of
    (from, to) pairs and the temporary copies each PageRank step made took over 20 GB."""
    out_degree = np.zeros(n, np.int64)
    targets = np.empty(len(codes), np.int32)
    for start in range(0, len(codes), block):
        part = codes[start : start + block]
        out_degree += np.bincount(part // n, minlength=n)
        targets[start : start + block] = part % n
    del codes
    indptr = np.zeros(n + 1, np.int32 if len(targets) < 2**31 else np.int64)
    np.cumsum(out_degree, out=indptr[1:])
    return sparse.csr_array((np.ones(len(targets), np.float32), targets, indptr), shape=(n, n))


def link_graph(conn, flush_every=20_000_000):
    """Return (doc_ids, links): links is a sparse matrix over positions in doc_ids, links[from, to] = 1.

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
            found.append(unique_sorted([np.frombuffer(pending, dtype=np.int64).copy()]))
            pending = array("q")
    found.append(np.frombuffer(pending, dtype=np.int64).copy())
    del doc_of, position, pending
    return doc_ids, link_matrix(n, unique_sorted(found))


def pagerank(n, links, damping=DAMPING, tolerance=1e-9, max_iterations=100):
    """Power iteration. links: a sparse matrix from link_graph, or (from, to) pairs. Returns one score per node;
    the scores add up to 1."""
    if n == 0:
        return np.zeros(0)
    if not sparse.issparse(links):
        pairs = np.array(links, dtype=np.int64).reshape(-1, 2)
        links = link_matrix(n, unique_sorted([pairs[:, 0] * n + pairs[:, 1]]))
    out_degree = np.diff(links.indptr).astype(np.float64)
    dangling_pages = out_degree == 0
    out_degree[dangling_pages] = 1  # their share goes to everyone instead (below)
    incoming = links.T  # the same memory, read by column: incoming @ shares = what each page receives
    rank = np.full(n, 1 / n)
    for _ in range(max_iterations):
        passed_on = incoming @ (rank / out_degree).astype(np.float32)
        dangling = rank[dangling_pages].sum()  # pages with no links share their score with everyone
        new_rank = (1 - damping) / n + damping * (passed_on + dangling / n)
        new_rank /= new_rank.sum()  # float32 sums drift a little; keep the total at exactly 1
        if np.abs(new_rank - rank).sum() < tolerance:
            return new_rank
        rank = new_rank
    return rank


def compute_pagerank(conn):
    """Rebuild the pagerank table from scratch. Returns (number of pages, number of links)."""
    conn.executescript(SCHEMA)
    doc_ids, links = link_graph(conn)
    scores = pagerank(len(doc_ids), links)
    conn.execute("DELETE FROM pagerank")
    conn.executemany("INSERT INTO pagerank VALUES (?, ?)", zip(doc_ids, scores.tolist(), strict=False))
    conn.commit()
    return len(doc_ids), links.nnz
