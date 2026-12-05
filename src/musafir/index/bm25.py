"""Keyword search: a SQLite FTS5 full-text index over chunks, ranked with BM25."""
import re

FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    title, text,
    tokenize = 'porter unicode61',  -- lowercase, strip accents, and stem: "indexes" matches "index"
    content = '',  -- contentless: keep only the index, not a second copy of all text (saves ~5 GB at 2M chunks)
    contentless_delete = 1  -- but still allow deleting rows, for recrawled pages
);
"""
# Words in almost every chunk: matching them costs seconds on a big index and says nothing about relevance
STOPWORDS = {"the", "and", "for", "how", "can", "what", "with", "does", "are", "you", "your", "from", "that", "this",
             "when", "why", "which", "into", "about", "same", "a", "an", "i", "to", "of", "in", "on", "is", "it",
             "do", "my", "me", "we", "so", "or", "be", "at", "by", "as", "if", "up", "should", "make", "get", "there"}
TITLE_WEIGHT, TEXT_WEIGHT = 5.0, 1.0  # a word in the title counts 5x more than in the body


def build_index(conn, batch=5000):
    """Add every chunk that isn't indexed yet. Chunk ids only grow, so "new" means id > the last one.
    Commits every `batch` chunks, so a running crawl never waits long for the database."""
    conn.executescript(FTS_SCHEMA)
    total = 0
    while True:
        last_id = conn.execute("SELECT IFNULL(MAX(rowid), 0) FROM chunks_fts").fetchone()[0]
        cur = conn.execute(
            """INSERT INTO chunks_fts (rowid, title, text)
               SELECT c.id, d.title, c.text FROM chunks c JOIN documents d ON d.id = c.doc_id
               WHERE c.id > ? ORDER BY c.id LIMIT ?""",
            (last_id, batch),
        )
        conn.commit()
        total += cur.rowcount
        if cur.rowcount < batch:
            return total


def to_fts_query(query, joiner=" OR "):
    """Turn free text into a safe FTS5 query: every word quoted, joined with OR (or AND). Stopwords are dropped,
    unless the query has nothing else ("the who")."""
    words = list(dict.fromkeys(re.findall(r"\w+", query.lower())))
    words = [word for word in words if word not in STOPWORDS] or words
    return joiner.join(f'"{word}"' for word in words)


def ranked(conn, fts_query, limit):
    rows = conn.execute(
        """SELECT rowid, bm25(chunks_fts, ?, ?) AS score FROM chunks_fts
           WHERE chunks_fts MATCH ? ORDER BY score LIMIT ?""",
        (TITLE_WEIGHT, TEXT_WEIGHT, fts_query, limit),
    )
    return [(row[0], -row[1]) for row in rows]  # SQLite's bm25() is negative: lower = better


def keyword_search(conn, query, limit=100):
    """Return [(chunk_id, bm25 score)], best first. Higher score = better match.

    Chunks with every word first: SQLite scores each chunk that matches, and with 20M+ chunks a common word
    ("india", "best") matches millions, which took seconds. Chunks with only some of the words are added
    only when too few have them all (long questions, rare words).
    """
    any_word = to_fts_query(query)
    if not any_word:
        return []
    every_word = to_fts_query(query, " AND ")
    hits = ranked(conn, every_word, limit) if every_word != any_word else []
    if len(hits) < limit:
        found = {chunk_id for chunk_id, _ in hits}
        hits += [hit for hit in ranked(conn, any_word, limit) if hit[0] not in found]
        hits = sorted(hits, key=lambda hit: hit[1], reverse=True)[:limit]
    return hits
