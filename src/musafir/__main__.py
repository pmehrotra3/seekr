"""Command-line entry point: musafir <command>."""
import argparse
import asyncio
import logging
import shutil
import sqlite3
import threading
import time
from pathlib import Path

from musafir import config, db
from musafir.crawl import crawler, dailymotion, discover
from musafir.index import bm25, embed, export, extract, pagerank, publish, wikipedia
from musafir.search import beir, evaluate, ranker
from musafir.server import api, web

log = logging.getLogger("musafir.live")


def print_host_stats(conn):
    print(f"{'host':26} {'done':>5} {'queued':>7} {'failed':>7} {'error':>6} {'blocked':>8}")
    for r in db.host_stats(conn):
        print(f"{r['host']:26} {r['done']:5} {r['queued']:7} {r['failed']:7} {r['error']:6} {r['blocked']:8}")


def cmd_crawl(args):
    """Crawl seeds.txt plus discovered sites, or only the sites in --seeds FILE. --forever: never stop."""
    if args.forever:
        crawl_forever(discover_every=config.DISCOVER_EVERY)
        return
    conn = db.connect()
    seeds = config.read_seeds(args.seeds) if args.seeds else config.read_seeds() + discover.found_seeds(conn)
    asyncio.run(crawler.crawl(seeds, conn))
    print_host_stats(conn)


def cmd_index(args):
    conn = db.connect()
    print("Extracting text from crawled pages:")
    counts = extract.index_pages(conn)
    print(f"new: {counts['new']}  duplicates: {counts['duplicate']}  no main text: {counts['empty']}")
    print(f"Images and videos: checked {extract.add_media(conn)} older pages")
    print(f"Keyword index: added {bm25.build_index(conn)} chunks")
    if getattr(args, "keywords_only", False):  # vectors come later: `musafir embed`
        return
    cmd_embed(args)


def cmd_embed(args):
    minutes = getattr(args, "minutes", None)
    until = time.monotonic() + minutes * 60 if minutes else None
    print(f"Embedding chunks on {embed.best_device()}" + (f" for up to {minutes} minutes:" if minutes else ":"))
    print(f"embedded: {embed.embed_chunks(db.connect(), until=until)}")


def cmd_publish(args):
    print(f"Publishing changes to {args.out}:", flush=True)
    print(publish.publish(db.connect(), args.out, ranks=args.ranks))


def cmd_recrawl(args):
    """The daily refresh of old pages: fetch the oldest again, and the newest videos."""
    conn = db.connect()
    print(f"Fetched the {config.RECRAWL_PER_DAY} oldest pages again: "
          f"{asyncio.run(crawler.recrawl(conn, config.RECRAWL_PER_DAY))}", flush=True)
    print(f"New videos: {dailymotion.import_videos(conn, pages=2)}")


def cmd_rank(args):
    conn = db.connect()
    pages, links = pagerank.compute_pagerank(conn)
    print(f"PageRank over {pages} pages and {links} links. Top 10:")
    top = conn.execute(
        "SELECT r.score, d.url FROM pagerank r JOIN documents d ON d.id = r.doc_id ORDER BY r.score DESC LIMIT 10"
    )
    for row in top:
        print(f"  {row['score']:.5f}  {row['url']}")


def cmd_discover(args):
    conn = db.connect()
    print(f"Site importance: {discover.compute_sites(conn)} sites are linked from our pages")
    for seed in discover.discover(conn, config.read_seeds()):
        print(f"  new site to crawl: {seed}")


def page_limit_reached(conn):
    """True once MAX_PAGES pages are searchable: from then on only refresh the pages we have."""
    if not config.MAX_PAGES:
        return False
    return conn.execute(f"SELECT COUNT(*) FROM documents d WHERE {export.KEEP}").fetchone()[0] >= config.MAX_PAGES


def crawl_forever(discover_every=None):
    """Crawl in rounds of CRAWL_ROUND seconds, so each round also crawls the sites discovered meanwhile.

    Pauses while the disk has less than MIN_FREE_GB free. With discover_every (seconds), it also looks for new sites.
    """
    last_discover = time.monotonic()
    while True:
        try:
            if shutil.disk_usage(config.DB_PATH.resolve().parent).free < config.MIN_FREE_GB * 1e9:
                log.warning("less than %d GB of disk free: crawling paused", config.MIN_FREE_GB)
                time.sleep(config.LIVE_INTERVAL)
                continue
            conn = db.connect()
            if page_limit_reached(conn):
                log.info("%d pages searchable (MUSAFIR_MAX_PAGES): no new pages, only refreshing", config.MAX_PAGES)
                time.sleep(config.LIVE_INTERVAL)
                continue
            before = conn.execute("SELECT MAX(rowid) FROM pages").fetchone()[0]  # COUNT(*) would read every page
            seeds = config.read_seeds() + discover.found_seeds(conn)
            asyncio.run(crawler.crawl(seeds, conn, until=time.monotonic() + config.CRAWL_ROUND))
            log.info("crawl round done: %d pages so far", conn.execute("SELECT MAX(rowid) FROM pages").fetchone()[0])
            if discover_every and time.monotonic() - last_discover >= discover_every:
                cmd_discover(None)
                last_discover = time.monotonic()
            elif conn.execute("SELECT MAX(rowid) FROM pages").fetchone()[0] == before:
                time.sleep(config.LIVE_INTERVAL)  # nothing new to fetch: wait for discover to find more sites
        except sqlite3.OperationalError as error:  # "database is locked": the indexer wrote for too long
            log.warning("crawl round stopped (%s); starting a new one", error)


def cmd_live(args):
    """Crawl forever in a background thread. Every LIVE_INTERVAL: index, rank and discover new sites."""
    crawling = threading.Thread(target=crawl_forever, daemon=True)
    crawling.start()
    while True:
        try:
            cmd_index(args)
            cmd_rank(args)
            cmd_discover(args)
        except sqlite3.OperationalError as error:  # "database is locked": the crawler wrote for too long
            log.warning("index round stopped (%s); trying again later", error)
        if not crawling.is_alive():
            break
        crawling.join(timeout=config.LIVE_INTERVAL)  # wait, but wake up early if the crawl thread stops


def cmd_search(args):
    engine = ranker.SearchEngine(db.connect())
    for i, result in enumerate(engine.search(" ".join(args.query)), start=1):
        print(f"{i:2}. [{result['relevance']:.2f}] {result['title']}\n    {result['url']}")


def cmd_eval(args):
    engine = ranker.SearchEngine(db.connect())
    queries = evaluate.load_queries()
    if args.split:
        queries = [item for item in queries if item.get("split") == args.split]
    print(f"{len(queries)} queries on {embed.best_device()}")
    print(f"{'stage':10} {'MRR@10':>7} {'nDCG@10':>8} {'p50 ms':>7} {'p95 ms':>7}")
    engine.search("warm up", mode="full")  # loads the models
    for mode, (mrr, ndcg, p50, p95) in evaluate.evaluate(engine, queries).items():
        print(f"{mode:10} {mrr:7.3f} {ndcg:8.3f} {p50:7.0f} {p95:7.0f}")


def cmd_beir(args):
    modes = args.modes.split(",") if args.modes else None
    for name in args.datasets:
        count, report = beir.run(name, args.split, modes, args.limit)
        print(f"{name}: {count} queries on {embed.best_device()}")
        print(f"{'stage':10} {'nDCG@10':>8} {'MRR@10':>7} {'p50 ms':>7}")
        for mode, (ndcg, mrr, p50) in report.items():
            print(f"{mode:10} {ndcg:8.3f} {mrr:7.3f} {p50:7.0f}", flush=True)


def cmd_serve(args):
    import uvicorn

    print(f"Musafir on http://{config.HOST}:{config.PORT}  (search page: /, API docs: /docs)")
    # Behind a reverse proxy, trust its X-Forwarded-For so rate limits see each visitor's real IP
    uvicorn.run(web.create_site(), host=config.HOST, port=config.PORT,
                proxy_headers=True, forwarded_allow_ips=config.TRUSTED_PROXIES)


def cmd_keys(args):
    key = api.create_key(api.keys_db(), args.name, admin=args.admin)
    print(f"New {'admin ' if args.admin else ''}API key for {args.name!r} (shown once, store it safely):\n{key}")


def cmd_stats(args):
    seeds = config.read_seeds()
    db_state = "exists" if config.DB_PATH.exists() else "not created yet"
    print(f"seeds:    {len(seeds)}")
    print(f"database: {config.DB_PATH} ({db_state})")
    if config.DB_PATH.exists():
        conn = db.connect()
        print_host_stats(conn)
        for table in ("pages", "documents", "chunks", "embeddings"):
            print(f"{table + ':':10} {conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]}")


def cmd_daily(args):
    """One day's work within the limits in config: new pages, refreshed pages, index, rank, export for the server."""
    conn = db.connect()
    seeds = config.read_seeds() + discover.found_seeds(conn)
    if page_limit_reached(conn):
        print(f"{config.MAX_PAGES} pages searchable (MUSAFIR_MAX_PAGES): no new pages today")
    else:
        print(f"Crawling up to {config.NEW_PAGES_PER_DAY} new pages:")
        asyncio.run(crawler.crawl(seeds, conn, budget=config.NEW_PAGES_PER_DAY))
    counts = asyncio.run(crawler.recrawl(conn, config.RECRAWL_PER_DAY))
    print(f"Fetched the {config.RECRAWL_PER_DAY} oldest pages again: {counts}")
    print(f"New videos: {dailymotion.import_videos(conn, pages=2)}")  # each channel's trending and newest
    cmd_index(args)
    if config.ARCHIVE_DB and Path(config.ARCHIVE_DB).parent.is_dir():  # skipped while the archive disk is unplugged
        print(f"Archived the HTML of {db.archive_pages(conn, config.ARCHIVE_DB)} indexed pages to {config.ARCHIVE_DB}")
    cmd_rank(args)
    for path in [Path(args.out), *embed.Snapshot(args.out).files()]:  # the previous run's staging copy
        path.unlink(missing_ok=True)
    cmd_export(args)


def cmd_dailymotion(args):
    print("Videos from Dailymotion's verified publishers:")
    topics = dailymotion.read_topics(args.topics) if args.topics else dailymotion.read_topics()
    print(dailymotion.import_videos(db.connect(), topics, pages=args.pages))


def cmd_wikipedia(args):
    print(f"Articles from {args.dump}:")
    print(wikipedia.import_dump(db.connect(), args.dump, limit=args.limit))
    print("Next: musafir index (keyword index and vectors), then musafir rank and musafir export.")


def cmd_archive(args):
    print(f"Moving the HTML of indexed pages to {args.dest}:")
    conn = db.connect()
    print(f"moved: {db.archive_pages(conn, args.dest)}")
    if args.vacuum:
        print("Giving the freed space back to the disk (VACUUM)...", flush=True)
        conn.execute("VACUUM")


def cmd_export(args):
    counts = export.export(db.connect(), args.out)
    print(f"Wrote {args.out}: " + ", ".join(f"{table} {count:,}" for table, count in counts.items()))


COMMANDS = {
    "crawl": cmd_crawl,
    "index": cmd_index,
    "rank": cmd_rank,
    "discover": cmd_discover,
    "live": cmd_live,
    "serve": cmd_serve,
    "stats": cmd_stats,
    "search": cmd_search,
    "eval": cmd_eval,
    "embed": cmd_embed,
    "publish": cmd_publish,
    "recrawl": cmd_recrawl,
    "beir": cmd_beir,
    "keys": cmd_keys,
    "export": cmd_export,
    "archive": cmd_archive,
    "dailymotion": cmd_dailymotion,
    "wikipedia": cmd_wikipedia,
    "daily": cmd_daily,
}


def main(argv=None):
    logging.basicConfig(level=config.LOG_LEVEL, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
                        datefmt="%H:%M:%S")
    # progress bars, one line per HTTP request, offline-mode notices
    for noisy in ("sentence_transformers", "httpx", "httpx2", "huggingface_hub"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(prog="musafir", description="Musafir search engine")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in COMMANDS:
        command = sub.add_parser(name)
        if name == "crawl":
            command.add_argument("--seeds", help="crawl only the sites in this file (default: seeds.txt + discovered)")
            command.add_argument("--forever", action="store_true", help="crawl nonstop and keep finding new sites")
        if name == "eval":
            command.add_argument("--split", choices=["dev", "test"], help="only the dev (tuning) or test queries")
        if name == "index":
            command.add_argument("--keywords-only", action="store_true", help="skip vectors (musafir embed later)")
        if name == "embed":
            command.add_argument("--minutes", type=int, help="stop after this long (default: embed everything)")
        if name == "publish":
            command.add_argument("out", help="the live search database, e.g. data/serve.db (made if missing)")
            command.add_argument("--ranks", action="store_true", help="also PageRank (after musafir rank)")
        if name == "beir":
            command.add_argument("datasets", nargs="+", help="BEIR datasets, e.g. scifact nfcorpus fiqa")
            command.add_argument("--split", default="test", help="which judgements to score (default: test)")
            command.add_argument("--modes", help="comma-separated stages (default: bm25,vector,hybrid,pagerank,full)")
            command.add_argument("--limit", type=int, help="only the first N queries (for a quick try)")
        if name in ("export", "daily"):
            command.add_argument("out", help="new database file for serving (no HTML, no crawl queue)")
        if name == "dailymotion":
            command.add_argument("--topics", help="file of searches, one per line (default: video_topics.txt)")
            command.add_argument("--pages", type=int, default=10, help="pages of 100 videos per list (most 10)")
        if name == "wikipedia":
            command.add_argument("dump", help="enwiki-latest-pages-articles.xml.bz2 from dumps.wikimedia.org")
            command.add_argument("--limit", type=int, help="stop after this many articles (for a quick try)")
        if name == "archive":
            command.add_argument("dest", help="archive database for the HTML, e.g. on an external disk")
            command.add_argument("--vacuum", action="store_true", help="then shrink the crawl database file")
        if name == "search":
            command.add_argument("query", nargs="+")
        if name == "keys":
            command.add_argument("action", choices=["create"])
            command.add_argument("name", help="who or what the key is for")
            command.add_argument("--admin", action="store_true", help="may add seeds")
    args = parser.parse_args(argv)
    COMMANDS[args.command](args)


if __name__ == "__main__":
    main()
