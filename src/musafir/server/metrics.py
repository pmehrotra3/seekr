"""The metrics page's benchmark tables, from benchmarks.json (updated by hand after each scored run, see
docs/benchmarks.md), so the page always shows the latest measured numbers."""
import html
import json

from musafir import config

FILE = config.PACKAGE / "server" / "benchmarks.json"


def fill(page):
    scores = json.loads(FILE.read_text())
    beir = "".join(
        f"<tr><td>{html.escape(row['name'])}</td><td>{html.escape(row['asks'])}</td>"
        f"<td>{row['bm25_published']:.3f}</td><td><strong>{row['musafir']:.3f}</strong></td></tr>"
        for row in scores["beir"]
    )
    web = "".join(
        f"<tr><td>{html.escape(row['stage'])}</td><td>{html.escape(row['adds'])}</td>"
        f"<td>{row['ndcg']:.3f}</td><td>{row['mrr']:.3f}</td></tr>"
        for row in scores["web"]["stages"]
    )
    page = page.replace("BEIR_ROWS", beir).replace("WEB_ROWS", web)
    page = page.replace("DATE_SCORED", html.escape(scores["scored"]))
    return page.replace("WEB_NOTE", html.escape(scores["web"]["note"]))
