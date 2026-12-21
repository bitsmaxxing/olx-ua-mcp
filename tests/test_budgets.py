"""Request/time budgets for one logical call (T-A3).

Worst case measured before T-A3: with "429 everywhere" a single ``search()`` fired 12 REST
requests (RetryTransport's 4 attempts x 3 routes) + 2 HTML fallback = ~14, over ~290s of
wall clock — which a ~60s MCP client kills as a "hung tool". After T-A3 the same scenario
must stay at <= 8 requests (2 attempts x 3 routes + 2 HTML) and <= call_deadline_s.

The version trap these tests also guard (see test_deadline_classification_is_version_symmetric):
asyncio.wait_for raises asyncio.TimeoutError, which on Python 3.11+ IS a subclass of OSError
(on 3.10 it is not). Our deadline handling must catch asyncio.TimeoutError at the *wrapper*
and convert it, so a raw timeout never surfaces as an OSError to the chain/rest layer.
"""
import asyncio
import time

import httpx
import pytest

from olxscraper.backends.base import BlockedError, OlxError
from olxscraper.backends.transport import ChainedTransport, HttpResult, TransportFailure
from olxscraper.config import Config
from olxscraper.models import SearchFilters
from olxscraper.service import OlxService


class CountRoute:
    """Route stub that counts every request and always answers 429 (route failure)."""

    def __init__(self, name, counter):
        self.name = name
        self._counter = counter

    async def fetch(self, url, params=None, headers=None, *, expect_json=False):
        self._counter["n"] += 1
        return HttpResult(429, "", via=self.name)


class HangRoute:
    """Route stub that stalls until it is cancelled."""

    def __init__(self, name="hang", delay=30.0):
        self.name = name
        self.delay = delay
        self.cancelled = False

    async def fetch(self, url, params=None, headers=None, *, expect_json=False):
        try:
            await asyncio.sleep(self.delay)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return HttpResult(200, '{"data": []}')


def _svc(**cfgkw):
    return OlxService(Config(**cfgkw), db_path=":memory:")


# --------------------------------------------------------------------------- #
# wiring: the knobs T-A3 promises
# --------------------------------------------------------------------------- #

def test_config_has_the_budget_fields_and_no_legacy_timeout():
    c = Config()
    assert c.transport_hop_timeout_s == 8.0
    assert c.jina_hop_timeout_s == 18.0
    assert c.chain_deadline_s == 18.0
    assert c.call_deadline_s == 40.0
    assert c.max_redirects == 3
    assert not hasattr(Config(), "timeout_s")  # fully removed, not left alongside


async def test_service_retry_makes_two_attempts():
    """RetryTransport's 4 attempts was the main request multiplier; the facade now pins it
    to 2 so one chain pass = 2 * len(chain) requests, not 4 * len(chain)."""
    svc = _svc()
    try:
        assert svc.retry.max_attempts == 2
    finally:
        await svc.aclose()


# --------------------------------------------------------------------------- #
# request budget: "429 everywhere"
# --------------------------------------------------------------------------- #

async def test_429_everywhere_bounds_requests_at_eight():
    """The headline number: 2 attempts x 3 REST routes + 2 HTML routes == 8 requests on one
    logical search(), not the 14 measured before T-A3."""
    counter = {"n": 0}
    svc = _svc(rate_interval_s=0.0)  # keep the limiter off the real clock
    try:
        svc.retry.base_delay_s = 0.0  # 429 retry backoff must not wait for real
        svc.rest._transport = ChainedTransport(
            [CountRoute("curl", counter), CountRoute("httpx", counter),
             CountRoute("jina", counter)], cfg=svc.cfg)
        # the HTML fallback chain drops jina (markdown is unreadable to bs4) -> 2 routes
        svc.html._transport = ChainedTransport(
            [CountRoute("curl", counter), CountRoute("httpx", counter)], cfg=svc.cfg)
        with pytest.raises(BlockedError):
            await svc.search(SearchFilters(query="x"), 5)
        assert counter["n"] == 8
        assert counter["n"] <= 8  # the budget the ticket guarantees
    finally:
        await svc.aclose()


# --------------------------------------------------------------------------- #
# call deadline: one logical call is bounded, and it is an OlxError (not a false block)
# --------------------------------------------------------------------------- #

def _svc_with_hanging_rest(**cfgkw):
    cfgkw.setdefault("call_deadline_s", 0.2)
    svc = OlxService(Config(**cfgkw),
                     http_client=httpx.AsyncClient(
                         transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"data": []}))),
                     db_path=":memory:")

    async def hang(*args, **kwargs):
        await asyncio.sleep(30.0)

    svc.rest.search = hang
    return svc


async def test_search_call_deadline_raises_olxerror_not_blocked():
    """A hung transport must fail the logical call as OlxError (CLI exit 3, MCP ToolError) —
    and NOT as BlockedError, which would wrongly trigger the HTML fallback."""
    svc = _svc_with_hanging_rest()
    try:
        t0 = time.monotonic()
        with pytest.raises(OlxError) as ei:
            await svc.search(SearchFilters(query="x"), 5)
        assert time.monotonic() - t0 < 0.2 + 1.5  # bounded, not the 30s stall
        assert not isinstance(ei.value, BlockedError)
        assert "deadline" in str(ei.value) or "budget" in str(ei.value)
    finally:
        await svc.aclose()


async def test_ad_call_deadline_raises_olxerror():
    svc = _svc_with_hanging_rest()
    try:
        async def hang(*args, **kwargs):
            await asyncio.sleep(30.0)
        svc.rest.get_ad = hang
        with pytest.raises(OlxError) as ei:
            await svc.ad(916939581)
        assert not isinstance(ei.value, BlockedError)
    finally:
        await svc.aclose()


async def test_categories_call_deadline_raises_olxerror():
    svc = _svc(call_deadline_s=0.2)
    try:
        async def hang(*args, **kwargs):
            await asyncio.sleep(30.0)
        svc.html.categories = hang
        with pytest.raises(OlxError):
            await svc.categories()
    finally:
        await svc.aclose()


async def test_check_watch_call_deadline_raises_olxerror():
    svc = _svc(call_deadline_s=0.2)
    try:
        async def hang(*args, **kwargs):
            await asyncio.sleep(30.0)
        svc.rest.search = hang
        await svc.add_watch("w", SearchFilters(query="x"), 5)
        with pytest.raises(OlxError):
            await svc.check_watch("w")
    finally:
        await svc.aclose()


async def test_call_deadline_bounds_the_html_fallback():
    """The deadline wraps the WHOLE logical call — REST retries AND the HTML fallback — so
    a fallback that itself hangs cannot blow the budget."""
    svc = OlxService(Config(call_deadline_s=0.2),
                     http_client=httpx.AsyncClient(
                         transport=httpx.MockTransport(lambda r: httpx.Response(429))),
                     db_path=":memory:")
    svc.retry.base_delay_s = 0.0

    async def hang(*args, **kwargs):
        await asyncio.sleep(30.0)

    svc.html.search = hang
    try:
        with pytest.raises(OlxError) as ei:
            await svc.search(SearchFilters(query="x"), 5)
        assert not isinstance(ei.value, BlockedError)
    finally:
        await svc.aclose()


# --------------------------------------------------------------------------- #
# version symmetry: 3.10 vs 3.11+ (asyncio.TimeoutError ⊂ OSError only from 3.11)
# --------------------------------------------------------------------------- #

async def test_deadline_classification_is_version_symmetric():
    """Executed under BOTH 3.10 and 3.14. asyncio.wait_for raises asyncio.TimeoutError; on
    3.11+ that is a subclass of OSError, on 3.10 it is not. Our handling catches
    asyncio.TimeoutError at the wrapper and converts it, so the observable classification is
    IDENTICAL on both interpreters: the raw timeout never leaks as an OSError, and a call
    deadline is OlxError (never BlockedError, which would spuriously trigger HTML fallback)."""
    # --- chain level ---
    chain = ChainedTransport([HangRoute("curl")], cfg=Config(chain_deadline_s=0.2))
    with pytest.raises(TransportFailure) as ei:
        await chain.fetch("https://www.olx.ua/api/v1/offers")
    assert type(ei.value) is TransportFailure
    assert not isinstance(ei.value, OSError)  # a leaked TimeoutError would be OSError on 3.11+
    assert not isinstance(ei.value, TimeoutError)

    # --- call level ---
    svc = _svc_with_hanging_rest()
    try:
        with pytest.raises(OlxError) as ei:
            await svc.search(SearchFilters(query="x"), 5)
    finally:
        await svc.aclose()
    err = ei.value
    assert isinstance(err, OlxError)
    assert not isinstance(err, BlockedError)
    assert not isinstance(err, OSError)  # the same invariant the chain level asserts

    # --- the asyncio-level fact that made the two versions differ (documented, not relied on) ---
    assert issubclass(asyncio.TimeoutError, Exception)
    assert not issubclass(asyncio.CancelledError, Exception)  # cancellation is never an OSError
