"""`musafir beir NAME`: score our search on a public BEIR benchmark (https://github.com/beir-cellar/beir).

Each BEIR dataset is a corpus, queries and human relevance judgements. We load the corpus into its own small
database (data/beir/NAME/), index it with the same keyword index and vectors as the web, and report nDCG@10 for
every stage, the number papers and leaderboards report, so our numbers compare directly with theirs.
Small sets to start with: scifact (5k docs), nfcorpus (3.6k), arguana (8.7k), scidocs (25k), fiqa (57k).
"""
import csv
import io
import json
import math
import time
import urllib.request
import zipfile
from collections import defaultdict

from musafir import config, db
from musafir.index import bm25, embed, extract, pagerank
from musafir.search import evaluate, ranker

URL = "https://public.ukp.informatik.tu-darmstadt.de/thakur/BEIR/datasets/{}.zip"
ROOT = config.DB_PATH.parent / "beir"


def doc_url(doc_id):
    return f"https://beir/{doc_id}"  # a URL, so the ranker's site and title rules work unchanged


def download(name):
    folder = ROOT / name
    if not (folder / "corpus.jsonl").exists():
        print(f"Downloading {URL.format(name)}", flush=True)
        with urllib.request.urlopen(URL.format(name)) as resp:  # noqa: S310 (a fixed https URL)
            zipfile.ZipFile(io.BytesIO(resp.read())).extractall(ROOT)
    return folder


def read_jsonl(path):
    with open(path, encoding="utf-8") as file:
        return [json.loads(line) for line in file if line.strip()]


def read_qrels(path):
    """{query id: {doc id: grade}}, only grades above 0 (0 means judged not relevant)."""
    qrels = defaultdict(dict)
    with open(path, encoding="utf-8") as file:
        for row in csv.DictReader(file, delimiter="\t"):
            if int(row["score"]) > 0:
                qrels[row["query-id"]][row["corpus-id"]] = int(row["score"])
    return dict(qrels)


def build(name, folder):
    """The corpus as a Musafir database: documents, chunks, keyword index and vectors (made once, then reused)."""
    conn = db.connect(folder / "musafir.db")
    conn.execute(pagerank.SCHEMA)  # no links between benchmark documents, so no PageRank: an empty table
    if not conn.execute("SELECT 1 FROM documents LIMIT 1").fetchone():
        corpus = read_jsonl(folder / "corpus.jsonl")
        print(f"Indexing {len(corpus):,} {name} documents", flush=True)
        for item in corpus:
            doc = {"title": item.get("title") or "", "description": "", "published": "", "language": "en",
                   "text": item["text"] or item.get("title") or "", "image": "", "video": ""}
            extract.save_document(conn, doc_url(item["_id"]), doc)
        conn.commit()
        bm25.build_index(conn)
        print(f"Embedding on {embed.best_device()}", flush=True)
        embed.embed_chunks(conn)
        conn.commit()
    return conn


def graded_ndcg(urls, grades):
    """nDCG@10 with graded relevance, as BEIR computes it (pytrec_eval's ndcg_cut_10)."""
    gain = sum(grades.get(url, 0) / math.log2(position + 1) for position, url in enumerate(urls[:10], start=1))
    best = sorted(grades.values(), reverse=True)[:10]
    ideal = sum(grade / math.log2(position + 1) for position, grade in enumerate(best, start=1))
    return gain / ideal if ideal else 0.0


def canonical(conn):
    """A duplicate document's URL -> the URL of the copy we index (search returns only that one)."""
    rows = conn.execute("SELECT d.url, o.url FROM documents d JOIN documents o ON o.id = d.duplicate_of")
    return dict(rows.fetchall())


def run(name, split="test", modes=None, limit=None):
    """Returns {mode: (nDCG@10, MRR@10, p50 ms)} over the split's judged queries."""
    folder = download(name)
    conn = build(name, folder)
    copies = canonical(conn)
    qrels = read_qrels(folder / "qrels" / f"{split}.tsv")
    queries = [q for q in read_jsonl(folder / "queries.jsonl") if q["_id"] in qrels][:limit]
    judged = {}
    for query in queries:
        grades = {}
        for doc_id, grade in qrels[query["_id"]].items():
            url = copies.get(doc_url(doc_id), doc_url(doc_id))
            grades[url] = max(grades.get(url, 0), grade)
        judged[query["_id"]] = grades
    engine = ranker.SearchEngine(conn)
    engine.search("warm up", mode="full")  # loads the models
    report = {}
    for mode in modes or evaluate.MODES:
        total_ndcg = total_rr = 0.0
        times = []
        for query in queries:
            start = time.perf_counter()
            urls = [result["url"] for result in engine.search(query["text"], limit=10, mode=mode)]
            times.append((time.perf_counter() - start) * 1000)
            total_ndcg += graded_ndcg(urls, judged[query["_id"]])
            total_rr += evaluate.reciprocal_rank(urls, set(judged[query["_id"]]))
        report[mode] = (total_ndcg / len(queries), total_rr / len(queries), evaluate.percentile(times, 50))
    return len(queries), report
