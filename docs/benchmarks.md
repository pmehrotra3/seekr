# Search quality benchmarks

Every ranking change is measured before it ships. Tune on dev splits only; report test splits.

- `musafir beir scifact nfcorpus fiqa scidocs`: public [BEIR](https://github.com/beir-cellar/beir) sets, scored
  as papers score them (nDCG@10), so numbers compare with published ones.
- `musafir eval --split test`: our 98 hand-labelled web queries (`src/musafir/search/queries.jsonl`).
  Each split has about 49 queries, so differences under about 0.03 are noise.

Stages: **bm25** keyword search, **vector** bge-small embeddings, **hybrid** both blended, **full** hybrid +
cross-encoder reranker + final score (what the site serves).

## Current (2026-11-28): blended fusion, vector weight 0.7, MiniLM-L6 reranker

nDCG@10 on test splits.

| Set | bm25 | vector | hybrid | full |
|---|---|---|---|---|
| SciFact | 0.691 | 0.714 | 0.731 | 0.712 |
| NFCorpus | 0.327 | 0.344 | 0.362 | 0.362 |
| FiQA | 0.250 | 0.402 | 0.417 | 0.389 |
| SciDocs (never tuned on) | 0.157 | 0.205 | 0.209 | 0.185 |
| Our web queries | | | 0.542 | 0.549 |

For reference, published BM25: SciFact 0.665, NFCorpus 0.325, FiQA 0.236, SciDocs 0.158.

## Vectors as bits (2026-12-04)

Search keeps one bit per dimension in memory (is it above zero?), finds the closest chunks by Hamming distance,
then scores the best `MUSAFIR_VECTOR_RESCORE` exactly with the full vectors read from disk. Measured on all 21.5M
live vectors, 50 web queries, against an exact search over every vector:

| Rescored exactly | Same top 10 | Same top 100 | Time per query (1 core) |
|---|---|---|---|
| 2,000 | 99.8% | 95.5% | 604 ms |
| 5,000 | 100% | 98.4% | 753 ms |
| **10,000 (default)** | **100%** | **99.4%** | 617 ms |
| 20,000 | 100% | 99.8% | 752 ms |

Memory: 1.03 GB of bits, against 16.7 GB for the float16 matrix (and twice that while reloading). Split over 3
cores the bit comparison takes about 0.35 s.

## Tried

| Change | Result | Decision |
|---|---|---|
| RRF -> min-max score blend, vectors 0.7 | FiQA hybrid 0.359 -> 0.417, SciDocs 0.197 -> 0.209, web full 0.511 -> 0.549; others ±0.006 | Shipped |
| Weighted RRF (vectors x2, x3) | FiQA dev 0.374 -> 0.407, below the blend's 0.422 | No |
| z-score blend | Same as min-max | No (min-max is simpler) |
| MiniLM-L12 reranker | Dev sets up (web 0.658 -> 0.676), test sets flat or down (web 0.549 -> 0.536); 2x slower on CPU | No |
| bge-reranker-base | Better on science sets, worse on web dev (0.614); 1.5-2x slower | No |
| mxbai-rerank-xsmall-v1 | Worse on web dev (0.554-0.579); slowest | No |
| Keyword search: every word first, any word only to top up | 10-20x faster on 22M chunks; BEIR and web scores unchanged | Shipped |
| Reranker reads 256 tokens per page, not 384 | Dev full 0.652 -> 0.649 (noise), test 0.554 -> 0.584 (noise); reranker 422 -> 254 ms | Shipped |
| Rerank top 20 or 15 pages instead of 30 | Dev full 0.657 / 0.662 (noise), a little faster, but only 2 pages of results | No |
| More weight on the first-stage score (0.3) | Helps BEIR, hurts web dev (0.658 -> 0.596) | No |

## What we learned

- On BEIR the reranker mostly *lowers* scores; on our web pages it adds about 0.1. Web pages are noisy, and BEIR
  passages are clean, so the two measure different things: check both.
- The reranker is most of the latency: about 2 s for 30 pages on 3 busy CPU threads, against about 30 ms for
  everything before it.

## Next ideas

- A bigger, broader web query set (Indian topics, questions AI agents ask), so web results stop being noise.
- Rerank fewer pages, or only when the first stage is unsure, to cut latency.
- A better embedding model (vectors carry most of the quality): bge-base, e5, or a multilingual one for Indian
  languages. Re-embedding the whole index costs many GPU hours, so test on BEIR first.
