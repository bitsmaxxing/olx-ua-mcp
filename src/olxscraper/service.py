"""Facade used by both the CLI and the MCP server. All orchestration lives here."""
from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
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


class RestBudgetExhausted(OlxError):
    """REST spent rest_phase_s with no usable response — a timeout, NOT a BlockedError (which would
    mislabel a slow call as a refusal and trigger back-off). It's an OlxError, so cli (exit 3) and
    MCP (ToolError) still handle it."""


def _fallback_failed_message(exc: Exception, rest_phase_s: float) -> str:
    """Message when both REST and the HTML fallback failed: BlockedError -> refusal, else timeout."""
    if isinstance(exc, BlockedError):
        # BlockedError reaches here only with a concrete status (rest.py/html.py always set one).
        return (
            f"OLX refused the API (HTTP {exc.status}, likely a temporary rate-limit) and the "
            "HTML fallback found no cards. Back off and retry later (minutes, not seconds)."
        )
    return (
        f"OLX did not answer the API within the {rest_phase_s:g}s REST time budget and the HTML "
        "fallback found no cards. This is a timeout/slowness, not a refusal: retry shortly, "
        "not after a long backoff."
    )


class OlxService:
    def __init__(self, cfg: Config | None = None, *, http_client=None,
                 db_path: str | Path | None = None):
        self.cfg = cfg or Config()
        self.store = Store(db_path if db_path is not None else _DEFAULT_DB)
        self.limiter = RateLimiter(self.cfg.rate_interval_s)
        # 2 attempts (not the default 4): with a 3-route chain that caps REST at 2x3 + 2 HTML = 8
        # requests per logical call, the worst case OLX sees.
        self.retry = RetryTransport(max_attempts=2, is_transient=_is_transient)
        if http_client is None:
            # One shared httpx pool + rate limiter for both chains: every hop is a real request.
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
        """Release the httpx pool, the backends' own chains, and sqlite. Idempotent — a route may
        already be closed and shutdown may call this more than once."""
        if self._closed:
            return
        self._closed = True
        # store.close() in finally: even if a route close() raised, the sqlite conn must not leak
        # (a second aclose() early-returns and would never reach it).
        try:
            if self.http_route is not None:
                await self.http_route.aclose()
            await self.rest.aclose()
            await self.html.aclose()
        finally:
            self.store.close()

    def _ensure_open(self) -> None:
        """Refuse use after shutdown with an OlxError (cli/MCP already translate it), instead of a
        raw sqlite3.ProgrammingError that escapes both."""
        if self._closed:
            raise OlxError("OlxService is closed (server shutting down); reconnect and retry")

    # ---- time budget ----------------------------------------------------
    async def _within_deadline(self, what: str, func: Callable[..., Awaitable], /,
                               *args, **kwargs):
        """Bound one whole logical call (REST retries + HTML fallback) by call_deadline_s, inside
        the ~60 s an MCP client aborts an unresponsive tool. A timeout becomes OlxError, not
        BlockedError (which would wrongly trigger the fallback). call_deadline_s=None = no cap: the
        CLI (cli._run) has no client-abort ceiling, so let a slow-but-working call finish."""
        if self.cfg.call_deadline_s is None:
            return await func(*args, **kwargs)
        try:
            return await asyncio.wait_for(func(*args, **kwargs), self.cfg.call_deadline_s)
        except asyncio.TimeoutError as exc:
            raise OlxError(
                f"{what}: gave up after the {self.cfg.call_deadline_s:g}s call budget — every "
                "route is slow or unreachable. This is a timeout, not a block: retry later."
            ) from exc

    async def _rest_phase(self, what: str, fn: Callable[..., Awaitable], /, *args):
        """Bound the REST retry loop by rest_phase_s so slow REST can't starve the HTML fallback.
        budget = min(rest_phase_s, call_deadline_s) — never more than the call allows; with
        call_deadline_s=None there is no outer cap, so budget = rest_phase_s. On timeout raise
        RestBudgetExhausted only if a reserve exists (rest_phase_s < call_deadline_s, or None —
        no cap means the fallback still has the whole clock); else re-raise as the call OlxError."""
        budget = (self.cfg.rest_phase_s if self.cfg.call_deadline_s is None
                  else min(self.cfg.rest_phase_s, self.cfg.call_deadline_s))
        try:
            return await asyncio.wait_for(self.retry.run(fn, *args), budget)
        except asyncio.TimeoutError as exc:
            # None => reserve-present: with no outer cap the fallback still gets its whole clock.
            reserve = (True if self.cfg.call_deadline_s is None
                       else self.cfg.rest_phase_s < self.cfg.call_deadline_s)
            if reserve:
                raise RestBudgetExhausted(
                    f"{what}: REST phase budget (rest_phase_s={self.cfg.rest_phase_s:g}s) "
                    "exhausted before a usable response from OLX."
                ) from exc
            raise  # no fallback reserve: surface as the outer call-deadline OlxError

    # ---- search ---------------------------------------------------------
    def _clamp(self, max_ads: int | None) -> int:
        return max_ads or self.cfg.max_ads_default

    async def search(self, filters: SearchFilters, max_ads: int | None = None,
                     *, use_cache: bool = True) -> list[AdSummary]:
        self._ensure_open()
        return await self._within_deadline(
            "search", self._search, filters, max_ads, use_cache=use_cache)

    async def _search(self, filters: SearchFilters, max_ads: int | None,
                      *, use_cache: bool) -> list[AdSummary]:
        n = min(self._clamp(max_ads), self.cfg.max_ads_hard_limit)
        key = (json_dumps_sorted(filters), n)
        if use_cache:
            cached = self._cache.get(key)
            if cached is not None:
                return cached  # type: ignore[return-value]
        try:
            ads: list[AdSummary] = await self._rest_phase("search", self.rest.search, filters, n)
            self.store.upsert_ads([a for a in ads if isinstance(a, AdFull)])
        except (BlockedError, RestBudgetExhausted) as exc:
            ads = await self.html.search(filters, n)
            if not ads:
                raise OlxError(
                    _fallback_failed_message(exc, self.cfg.rest_phase_s)
                ) from exc
        if use_cache:
            self._cache.set(key, ads)
        return ads

    async def ad(self, id_or_url: str | int) -> AdFull:
        self._ensure_open()
        return await self._within_deadline("ad", self._ad, id_or_url)

    async def _ad(self, id_or_url: str | int) -> AdFull:
        s = str(id_or_url).strip()
        if s.isdigit():
            ad_id = int(s)
        else:
            m = _URL_ID_RE.search(s)
            ad_id = int(m.group(1)) if m else 0
        if ad_id:
            try:
                return await self._rest_phase("ad", self.rest.get_ad, ad_id)
            except NotFoundError:
                raise
            except (BlockedError, RestBudgetExhausted):
                # Only a URL has an HTML path; a bare numeric id re-raises (both are OlxError).
                if s.startswith("http"):
                    return await self.html.get_ad_by_url(s)
                raise
        if s.startswith("http"):
            return await self.html.get_ad_by_url(s)
        raise OlxError(f"cannot parse ad id from {s!r}")

    async def categories(self) -> list[Category]:
        self._ensure_open()
        return await self._within_deadline("categories", self._categories)

    async def _categories(self) -> list[Category]:
        cached = self._cache.get(("categories",))
        if cached is not None:
            return cached  # type: ignore[return-value]
        cats = await self.html.categories()
        self._cache.set(("categories",), cats)
        return cats

    # ---- watches --------------------------------------------------------
    # add_watch/list_watches are sync, local-only SQLite (no HTTP), so NOT in _within_deadline:
    # asyncio.wait_for can't interrupt a sync call — a deadline there would be an illusion.
    async def add_watch(self, name: str, filters: SearchFilters, max_ads: int = 40) -> str:
        self._ensure_open()
        self.store.add_watch(name, filters.model_dump(mode="json", exclude_none=True), max_ads)
        return f"watch '{name}' saved"

    def list_watches(self) -> list[dict]:
        self._ensure_open()
        return self.store.list_watches()

    async def check_watch(self, name: str) -> list[AdFull]:
        self._ensure_open()
        return await self._within_deadline("check_watch", self._check_watch, name)

    async def _check_watch(self, name: str) -> list[AdFull]:
        w = self.store.get_watch(name)
        if not w:
            raise OlxError(f"unknown watch '{name}'")
        filters = SearchFilters(**json_loads_none(w["filters_json"]))
        fresh = await self._rest_phase("check_watch", self.rest.search, filters, w["max_ads"])
        new = self.store.upsert_ads(fresh)
        self.store.touch_watch(name)
        return new


def json_dumps_sorted(filters: SearchFilters) -> str:
    import json
    return json.dumps(filters.model_dump(mode="json"), sort_keys=True)


def json_loads_none(s: str) -> dict:
    import json
    return json.loads(s)
