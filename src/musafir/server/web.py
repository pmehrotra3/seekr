"""The search website: the files in static/, a key-less search endpoint and free API key signup."""
import hashlib
import time
from typing import Literal

from fastapi import HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from musafir import config, db
from musafir.server import api, metrics


class KeyRequest(BaseModel):
    name: str = Field("", max_length=80)  # what the key is for; optional


PAGES = {  # path: (page file in pages/, title, description, body class)
    "/": ("home", "Musafir: the web, travelled for you",
          "An independent search engine built from scratch on one laptop. No ads, no tracking, and a free API.",
          "home"),
    "/how": ("how", "How Musafir works", "Crawl, extract, index twice, rank, keep fresh: a whole search engine on one "
             "laptop.", "inner"),
    "/metrics": ("metrics", "Musafir metrics", "Live index size and search quality on public benchmarks.", "inner"),
    "/developers": ("developers", "Musafir API", "Search results as JSON for your app or AI agent. Free key, no "
                    "signup.", "inner"),
    "/about": ("about", "About Musafir", "Musafir means traveller: an independent search engine by Pranav Mehrotra.",
               "inner"),
}


def render_pages(version):
    """Each page's content inside the shared layout (header, nav, footer), once at startup."""
    folder = config.PACKAGE / "server" / "pages"
    layout = (folder / "_layout.html").read_text()
    pages = {}
    for path, (name, title, description, body_class) in PAGES.items():
        content = (folder / f"{name}.html").read_text()
        if name == "metrics":
            content = metrics.fill(content)
        pages[path] = (layout.replace("{content}", content).replace("{title}", title)
                       .replace("{description}", description).replace("{body_class}", body_class)
                       .replace("{version}", version))
    return pages


def page_route(html):
    async def page():
        return html
    return page


def create_site(db_path=None, keys_path=None):
    """The API app plus the website. A browser can't keep a secret key, so the page calls
    /ui/search, which needs no key but is rate-limited per visitor (IP address) instead."""
    app = api.create_app(db_path, keys_path)
    app.state.ui_limiter = api.RateLimiter(config.UI_RATE_LIMIT_PER_MINUTE)
    app.state.signup_limiter = api.RateLimiter(config.KEY_SIGNUPS_PER_HOUR, window=3600)

    @app.get("/ui/search", response_model=api.SearchResponse, include_in_schema=False)
    async def ui_search(
        request: Request,
        q: str = Query(min_length=1, max_length=200),
        offset: int = Query(0, ge=0, le=29),
        kind: Literal["all", "images", "videos", "news"] = "all",
    ):
        if not request.app.state.ui_limiter.allow(request.client.host):
            raise HTTPException(429, "Too many searches. Wait a minute and try again.", headers={"Retry-After": "60"})
        limit = 30 if kind == "images" else 10  # an image grid shows more at once
        return await api.search_pages(request, q=q, limit=limit, offset=offset, site=None, kind=kind, key=None)

    @app.get("/ui/stats", include_in_schema=False)
    def ui_stats(request: Request):
        """Index size for the landing page. Counting millions of rows takes a second, so it's counted hourly."""
        state = request.app.state
        cached = getattr(state, "ui_stats", None)
        if cached is None or time.monotonic() - cached[0] > 3600:
            conn = db.connect(db_path)  # its own connection: this runs in a worker thread
            count = lambda sql: conn.execute(sql).fetchone()[0]  # noqa: E731
            counts = {"pages": count("SELECT COUNT(*) FROM documents"), "vectors": len(state.engine.vectors.chunk_ids),
                      "sites": count("SELECT COUNT(*) FROM sites"),
                      "ranked_pages": count("SELECT COUNT(*) FROM pagerank")}
            conn.close()
            cached = state.ui_stats = (time.monotonic(), counts)
        times = sorted(state.latencies)
        speed = {"searches": len(times), "p50_ms": times[len(times) // 2] if times else None,
                 "p95_ms": times[int(len(times) * 0.95)] if times else None}
        return {**cached[1], **speed}

    @app.post("/ui/keys", include_in_schema=False)
    async def ui_create_key(request: Request, body: KeyRequest):
        """A free, normal (non-admin) API key for anyone, a few per visitor per hour."""
        if not request.app.state.signup_limiter.allow(request.client.host):
            raise HTTPException(429, "You've made several keys already. Try again in an hour.")
        name = body.name.strip() or "free key"
        return {"key": api.create_key(request.app.state.keys, name), "limit_per_minute": config.RATE_LIMIT_PER_MINUTE}

    @app.middleware("http")
    async def always_revalidate(request: Request, call_next):
        """Browsers and Cloudflare must check for a newer version, so an update never mixes old and new files."""
        response = await call_next(request)
        response.headers.setdefault("Cache-Control", "no-cache")
        return response

    # Caches (the browser's, Cloudflare's) may keep app.js and style.css for hours. Their URLs carry a fingerprint of
    # their content, so a new version always gets a new URL.
    files = config.PACKAGE / "server" / "static"
    version = hashlib.sha256((files / "app.js").read_bytes() + (files / "style.css").read_bytes()).hexdigest()[:10]
    for path, html in render_pages(version).items():
        app.add_api_route(path, page_route(html), methods=["GET"], response_class=HTMLResponse, include_in_schema=False)

    static = StaticFiles(directory=config.PACKAGE / "server" / "static", html=True)
    app.mount("/", static, name="web")  # last: API routes win
    return app
