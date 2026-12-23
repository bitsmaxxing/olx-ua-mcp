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
    """The REST phase (both attempts + their backoff) ran out of its ``rest_phase_s`` budget
    before OLX returned a usable response. Deliberately NOT a ``BlockedError``: it is a
    timeout/slowness, and reusing "blocked" as a control channel produced false diagnostics
    (e.g. the search fallback claiming "HTTP 403, back off minutes" when the cause was a
    timeout). It is an ``OlxError``, so cli.py (exit 3) and MCP (ToolError) still handle it."""


def _fallback_failed_message(exc: Exception, rest_phase_s: float) -> str:
    """Final message when BOTH REST and the HTML fallback failed. The wording must match the
    real cause: ``BlockedError`` -> refusal; ``RestBudgetExhausted`` -> timeout, never '403'
    and never 'blocked'/'back off minutes'."""
    if isinstance(exc, BlockedError):
        # Every BlockedError that reaches here comes from _rest_phase, and rest.py / html.py
        # only ever build a BlockedError alongside a concrete status (TransportFailure status
        # in 401/403/429, or the HTTP-status raise). "status is None" is therefore
        # unreachable — the old `else "an unreported"` was dead code in a user-facing string,
        # so it is gone rather than left untested (T-A4).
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
        # 2 attempts, not the default 4: with a 3-route chain the retry layer was the
        # biggest request multiplier (4 x 3 = 12 REST requests per logical call before the
        # HTML fallback). 2 x 3 + 2 = 8 requests worst case (T-A3).
        self.retry = RetryTransport(max_attempts=2, is_transient=_is_transient)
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
        # store.close() goes in finally: _closed is already True, so if a route close()
        # raised we must NOT leak the sqlite connection — a second aclose() early-returns
        # and would otherwise never reach store.close(). No suppress() around the steps:
        # swallowing them would hide real bugs (the caller sees the first failure; the
        # database is still guaranteed to close).
        try:
            if self.http_route is not None:
                await self.http_route.aclose()
            await self.rest.aclose()
            await self.html.aclose()
        finally:
            self.store.close()

    def _ensure_open(self) -> None:
        """Refuse use after shutdown. Every public entry point starts with this so a
        closed service raises OlxError — which cli.py (exit 3) and mcp_server (_guard)
        already translate — instead of a raw sqlite3.ProgrammingError that escapes both.
        (P1: after aclose(), list_watches/check_watch/add_watch crashed on a closed
        connection regardless of the transport chain; on the default curl,httpx,jina
        chain search() would even go to the network via curl before dying at store.)"""
        if self._closed:
            raise OlxError("OlxService is closed (server shutting down); reconnect and retry")

    # ---- time budget ----------------------------------------------------
    async def _within_deadline(self, what: str, func: Callable[..., Awaitable], /,
                               *args, **kwargs):
        """Bound one whole logical call — route-chain retries AND the HTML fallback — by
        ``cfg.call_deadline_s`` so the facade always returns (data or ``OlxError``) well
        inside the ~60s most MCP clients abort an unresponsive tool at.

        ``asyncio.wait_for`` raises ``asyncio.TimeoutError``, which on Python 3.11+ is a
        subclass of ``OSError`` (it is NOT on 3.10). We catch it via the ``asyncio`` name so
        the behaviour is identical across the CI matrix, and convert to ``OlxError`` — the
        type both ``cli.py`` (exit 3) and ``mcp_server`` (``ToolError``) already handle. We
        deliberately do NOT raise ``BlockedError``: a slow call is not a block and must not
        trigger the HTML fallback. ``asyncio.CancelledError`` is a ``BaseException`` and is
        left to propagate untouched (a client-side cancel still tears down the curl child)."""
        if self.cfg.call_deadline_s is None:
            # No cap: the CLI path (olx search/ad/...) has no MCP-style ~60s client abort, so
            # cutting the call off here would only shorten the worst case below what 1.1.0 gave.
            # Let the inner phases bound themselves and run to completion instead.
            return await func(*args, **kwargs)
        try:
            return await asyncio.wait_for(func(*args, **kwargs), self.cfg.call_deadline_s)
        except asyncio.TimeoutError as exc:
            raise OlxError(
                f"{what}: gave up after the {self.cfg.call_deadline_s:g}s call budget — every "
                "route is slow or unreachable. This is a timeout, not a block: retry later."
            ) from exc

    async def _rest_phase(self, what: str, fn: Callable[..., Awaitable], /, *args):
        """Bound the REST retry loop (both attempts + their backoff) by ``rest_phase_s`` so
        slow-but-transient REST cannot starve the HTML fallback. The outer ``_within_deadline``
        already caps the whole call at ``call_deadline_s``; giving REST at most ``rest_phase_s``
        of it leaves ``call_deadline_s - rest_phase_s`` guaranteed for the fallback (invariants
        asserted in tests/test_budgets.py). The budget is ``min(rest_phase_s, call_deadline_s)``
        — never more than the call allows. When ``call_deadline_s is None`` (the uncapped CLI
        path) there is no outer cap to fit under, so the budget is simply ``rest_phase_s``.

        On expiry we raise ``RestBudgetExhausted`` *only when a reserve exists* (rest_phase_s
        < call_deadline_s): the REST phase could not deliver, and callers that have an HTML
        path treat it as a fallback trigger. It is NOT a ``BlockedError`` — the cause is a
        timeout, not a refusal, and the message stays neutral (no promise of a fallback,
        because not every caller has one). With no reserve (call_deadline_s <= rest_phase_s)
        the phase IS the whole call, so we re-raise the timeout and let ``_within_deadline``
        produce the plain ``OlxError`` a hung call deserves. A ``None`` call_deadline_s counts
        as reserve-present: with no outer cap the fallback is not squeezed, so the hand-off is
        still the right signal. Caught via ``asyncio`` so it is
        identical on 3.10 and 3.11+ (TimeoutError is an OSError subclass there);
        ``CancelledError`` is never caught."""
        budget = (self.cfg.rest_phase_s if self.cfg.call_deadline_s is None
                  else min(self.cfg.rest_phase_s, self.cfg.call_deadline_s))
        try:
            return await asyncio.wait_for(self.retry.run(fn, *args), budget)
        except asyncio.TimeoutError as exc:
            # ``None`` call_deadline_s (the CLI path) still HAS a reserve: with no outer cap the
            # HTML fallback always gets the full wall clock after rest_phase_s expires, so a spent
            # REST phase must still hand off via RestBudgetExhausted exactly as it does on MCP.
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
        self._ensure_open()  # refuse before any network/store work (P1)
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
        self._ensure_open()  # refuse before any network/store work (P1)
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
                # URL input has an HTML path; numeric id does not, so the neutral
                # RestBudgetExhausted / real BlockedError surfaces unchanged (both OlxError).
                if s.startswith("http"):
                    return await self.html.get_ad_by_url(s)
                raise
        if s.startswith("http"):
            return await self.html.get_ad_by_url(s)
        raise OlxError(f"cannot parse ad id from {s!r}")

    async def categories(self) -> list[Category]:
        self._ensure_open()  # refuse before any network/store work (P1)
        return await self._within_deadline("categories", self._categories)

    async def _categories(self) -> list[Category]:
        cached = self._cache.get(("categories",))
        if cached is not None:
            return cached  # type: ignore[return-value]
        cats = await self.html.categories()
        self._cache.set(("categories",), cats)
        return cats

    # ---- watches --------------------------------------------------------
    # add_watch/list_watches are synchronous, local-only SQLite (no HTTP) — deliberately
    # NOT wrapped in _within_deadline: asyncio.wait_for cannot interrupt a sync call, so a
    # deadline there would be an illusion. A blocked disk would surface as an sqlite error,
    # not a slow network we can cap.
    async def add_watch(self, name: str, filters: SearchFilters, max_ads: int = 40) -> str:
        self._ensure_open()  # sqlite is the first operation here (P1)
        self.store.add_watch(name, filters.model_dump(mode="json", exclude_none=True), max_ads)
        return f"watch '{name}' saved"

    def list_watches(self) -> list[dict]:
        self._ensure_open()  # sqlite is the first operation here (P1)
        return self.store.list_watches()

    async def check_watch(self, name: str) -> list[AdFull]:
        self._ensure_open()  # sqlite is the first operation here (P1)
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
