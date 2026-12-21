"""Facade used by both the CLI and the MCP server. All orchestration lives here."""
from __future__ import annotations

import re
from pathlib import Path

from .backends.base import BlockedError, NotFoundError, OlxError
from .backends.html import HtmlBackend, html_routes
from .backends.rest import RestClient
from .backends.transport import HttpxTransport, build_transport
from .config import Config
from .models import AdFull, AdSummary, Category, SearchFilters
from .policy import RateLimiter, RetryTransport, TTLCache
from .store import Store

_URL_ID_RE = re.compile(r"-(\d{6,})\.html")
_DEFAULT_DB = Path.home() / ".local" / "share" / "olx-mcp" / "olx.sqlite3"


def _is_transient(exc: Exception) -> bool:
    from .backends.base import BlockedError
    if not isinstance(exc, BlockedError):
        return False
    # 403 = IP ban: retrying only deepens it. 429/5xx = wait and retry.
    return exc.status == 429


class OlxService:
    def __init__(self, cfg: Config | None = None, *, http_client=None,
                 db_path: str | Path | None = None):
        self.cfg = cfg or Config()
        self.store = Store(db_path if db_path is not None else _DEFAULT_DB)
        self.limiter = RateLimiter(self.cfg.rate_interval_s)
        self.retry = RetryTransport(is_transient=_is_transient)
        if http_client is None:
            # one httpx connection pool and one rate limiter shared by both chains:
            # a chain may fire several requests per logical call, and each hop is a
            # request OLX sees.
            self.http_route = HttpxTransport(self.cfg)
            self.rest = RestClient(self.cfg, limiter=self.limiter, transport=build_transport(
                self.cfg, before_route=self.limiter.acquire, http_route=self.http_route))
            self.html = HtmlBackend(self.cfg, transport=build_transport(
                self.cfg, names=html_routes(self.cfg), before_route=self.limiter.acquire,
                http_route=self.http_route))
        else:  # tests inject a mock httpx client — no transport chain at all
            self.http_route = None
            self.rest = RestClient(self.cfg, client=http_client, limiter=self.limiter)
            self.html = HtmlBackend(self.cfg, client=http_client)
        self._cache = TTLCache(self.cfg.cache_ttl_s)
        self._closed = False

    async def aclose(self) -> None:
        """Release everything the service owns: the shared httpx pool, the rest/html
        backends (each closes only transport chains it created itself), and the
        SQLite connection. Idempotent — a ChainedTransport.aclose() may already have
        closed the shared route, and CLI/MCP shutdown may call this more than once."""
        if self._closed:
            return
        self._closed = True
        if self.http_route is not None:
            await self.http_route.aclose()
        await self.rest.aclose()
        await self.html.aclose()
        self.store.close()

    # ---- search ---------------------------------------------------------
    def _clamp(self, max_ads: int | None) -> int:
        return max_ads or self.cfg.max_ads_default

    async def search(self, filters: SearchFilters, max_ads: int | None = None,
                     *, use_cache: bool = True) -> list[AdSummary]:
        n = min(self._clamp(max_ads), self.cfg.max_ads_hard_limit)
        key = (json_dumps_sorted(filters), n)
        if use_cache:
            cached = self._cache.get(key)
            if cached is not None:
                return cached  # type: ignore[return-value]
        try:
            ads: list[AdSummary] = await self.retry.run(self.rest.search, filters, n)
            self.store.upsert_ads([a for a in ads if isinstance(a, AdFull)])
        except BlockedError:
            ads = await self.html.search(filters, n)
            if not ads:
                raise OlxError(
                    "OLX blocked the API (HTTP 403, likely temporary rate-limit) and the HTML "
                    "fallback found no cards. Back off and retry later (minutes, not seconds)."
                )
        if use_cache:
            self._cache.set(key, ads)
        return ads

    async def ad(self, id_or_url: str | int) -> AdFull:
        s = str(id_or_url).strip()
        if s.isdigit():
            ad_id = int(s)
        else:
            m = _URL_ID_RE.search(s)
            ad_id = int(m.group(1)) if m else 0
        if ad_id:
            try:
                return await self.retry.run(self.rest.get_ad, ad_id)
            except NotFoundError:
                raise
            except BlockedError:
                if s.startswith("http"):
                    return await self.html.get_ad_by_url(s)
                raise
        if s.startswith("http"):
            return await self.html.get_ad_by_url(s)
        raise OlxError(f"cannot parse ad id from {s!r}")

    async def categories(self) -> list[Category]:
        cached = self._cache.get(("categories",))
        if cached is not None:
            return cached  # type: ignore[return-value]
        cats = await self.html.categories()
        self._cache.set(("categories",), cats)
        return cats

    # ---- watches --------------------------------------------------------
    async def add_watch(self, name: str, filters: SearchFilters, max_ads: int = 40) -> str:
        self.store.add_watch(name, filters.model_dump(mode="json", exclude_none=True), max_ads)
        return f"watch '{name}' saved"

    def list_watches(self) -> list[dict]:
        return self.store.list_watches()

    async def check_watch(self, name: str) -> list[AdFull]:
        w = self.store.get_watch(name)
        if not w:
            raise OlxError(f"unknown watch '{name}'")
        filters = SearchFilters(**json_loads_none(w["filters_json"]))
        fresh = await self.retry.run(self.rest.search, filters, w["max_ads"])
        new = self.store.upsert_ads(fresh)
        self.store.touch_watch(name)
        return new


def json_dumps_sorted(filters: SearchFilters) -> str:
    import json
    return json.dumps(filters.model_dump(mode="json"), sort_keys=True)


def json_loads_none(s: str) -> dict:
    import json
    return json.loads(s)
