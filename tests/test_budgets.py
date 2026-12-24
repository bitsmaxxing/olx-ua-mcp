"""Request/time budgets for one logical call: request count, the call deadline, and the
rest_phase reserve that guarantees the HTML fallback. A spent budget is RestBudgetExhausted, never
a fake block. Deadline classification must stay identical across 3.10 and 3.11+ (see
test_deadline_classification_is_version_symmetric)."""
import asyncio
import time

import httpx
import pytest

from olxscraper.backends.base import BlockedError, OlxError
from olxscraper.backends.transport import ChainedTransport, HttpResult, TransportFailure
from olxscraper.config import Config
from olxscraper.models import AdFull, AdSummary, SearchFilters
from olxscraper.service import OlxService, RestBudgetExhausted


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
# wiring: the budget knobs
# --------------------------------------------------------------------------- #

def test_config_has_the_budget_fields_and_no_legacy_timeout():
    c = Config()
    assert c.transport_hop_timeout_s == 5.0
    assert c.jina_hop_timeout_s == 12.0
    assert c.chain_deadline_s == 22.0
    assert c.rest_phase_s == 30.0
    assert c.call_deadline_s == 45.0
    assert c.max_redirects == 3
    assert not hasattr(Config(), "timeout_s")  # fully removed, not left alongside


def test_chain_deadline_covers_all_hops():
    """chain_deadline_s >= hop*2 + jina, else a slow first hop starves a later route before it can
    use its own hop budget."""
    c = Config()
    assert c.chain_deadline_s >= c.transport_hop_timeout_s * 2 + c.jina_hop_timeout_s


def test_fallback_has_a_reserve_budget():
    """call_deadline_s - rest_phase_s must leave >= two hops for the HTML fallback, or it is dead."""
    c = Config()
    assert c.call_deadline_s - c.rest_phase_s >= c.transport_hop_timeout_s * 2


def test_invariants_would_reject_the_previous_numbers():
    """Proof the two guards have teeth: an earlier set of numbers (hop 8, jina 18, chain 18,
    call 40, no rest_phase) violates both, so the guard isn't a tautology the current values
    merely happen to satisfy."""
    old_hop, old_jina, old_chain, old_call = 8.0, 18.0, 18.0, 40.0
    # (1) chain (18) did not cover hop*2 + jina (34): jina would starve on the first pass
    assert not (old_chain >= old_hop * 2 + old_jina)
    # (2) with no rest_phase, REST's ceiling was two chain passes (2*18=36); the 40s call
    #     deadline then left the HTML fallback 4s — less than even two hops (16s):
    assert not (old_call - 2 * old_chain >= old_hop * 2)


async def test_service_retry_makes_two_attempts():
    """The facade pins RetryTransport to 2 attempts, so one chain pass = 2 * len(chain) requests."""
    svc = _svc()
    try:
        assert svc.retry.max_attempts == 2
    finally:
        await svc.aclose()


# --------------------------------------------------------------------------- #
# request budget: "429 everywhere"
# --------------------------------------------------------------------------- #

async def test_429_everywhere_bounds_requests_at_eight():
    """2 attempts x 3 REST routes + 2 HTML routes == 8 requests on one logical search()."""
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
        assert counter["n"] <= 8  # the guaranteed request budget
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
# the rest_phase cap guarantees the HTML fallback is never dead code
# --------------------------------------------------------------------------- #

async def test_slow_rest_still_leaves_budget_for_html_fallback():
    """rest_phase_s's whole point: slow REST is cut off at rest_phase_s and handed to the HTML
    fallback, which must still get its reserved slice of call_deadline_s and run — not be killed by
    the outer cap. rest_phase (0.3) < call_deadline (2.0): the hang triggers the fallback at 0.3s."""
    cfg = Config(call_deadline_s=2.0, rest_phase_s=0.3, rate_interval_s=0.0)
    svc = OlxService(cfg, db_path=":memory:")

    async def hang_rest(*args, **kwargs):
        await asyncio.sleep(30.0)

    svc.rest.search = hang_rest

    invoked: list[int] = []

    async def fallback(filters, n):
        invoked.append(n)
        return [AdSummary(id=1, title="t", url="u")]

    svc.html.search = fallback
    try:
        t0 = time.monotonic()
        ads = await svc.search(SearchFilters(query="x"), 5)
        dt = time.monotonic() - t0
    finally:
        await svc.aclose()
    assert invoked == [5], "HTML fallback was starved (never invoked)"
    assert len(ads) == 1
    # it returned via the fallback, so the outer call_deadline (2.0s) was never reached
    assert dt < cfg.call_deadline_s


# --------------------------------------------------------------------------- #
# a budget exhaustion must never masquerade as an OLX block
# --------------------------------------------------------------------------- #

def test_rest_budget_exhausted_is_not_a_block():
    assert issubclass(RestBudgetExhausted, OlxError)
    assert not issubclass(RestBudgetExhausted, BlockedError)
    assert not isinstance(RestBudgetExhausted("x"), BlockedError)


async def test_slow_rest_empty_html_does_not_lie_about_blocking():
    """REST times out -> HTML fallback runs -> empty. The error must state the real cause (a
    timeout/budget) and must NOT claim HTTP 403 / 'blocked' / 'back off minutes'."""
    cfg = Config(call_deadline_s=2.0, rest_phase_s=0.3, rate_interval_s=0.0)
    svc = OlxService(cfg, db_path=":memory:")

    async def hang_rest(*args, **kwargs):
        await asyncio.sleep(30.0)

    svc.rest.search = hang_rest

    async def empty_html(filters, n):
        return []

    svc.html.search = empty_html
    try:
        with pytest.raises(OlxError) as ei:
            await svc.search(SearchFilters(query="x"), 5)
    finally:
        await svc.aclose()
    msg = str(ei.value)
    low = msg.lower()
    assert "403" not in msg
    assert "blocked" not in low
    assert "minutes" not in low
    assert "budget" in low or "timeout" in low  # honest about the cause


async def test_real_block_is_still_described_as_a_refusal():
    """The opposite branch, kept honest too: a genuine BlockedError (429) whose fallback is
    empty still says OLX refused — we did not lose the accurate block wording."""
    svc = OlxService(Config(rate_interval_s=0.0), db_path=":memory:")
    svc.retry.base_delay_s = 0.0

    async def blocked(*args, **kwargs):
        raise BlockedError("HTTP 429 from https://www.olx.ua/api/v1/offers", status=429)

    svc.rest.search = blocked

    async def empty_html(filters, n):
        return []

    svc.html.search = empty_html
    try:
        with pytest.raises(OlxError) as ei:
            await svc.search(SearchFilters(query="x"), 5)
    finally:
        await svc.aclose()
    assert "refused" in str(ei.value).lower()
    assert "429" in str(ei.value)


async def test_check_watch_budget_exhaustion_is_not_a_block():
    """check_watch has no HTML fallback, so slow REST surfaces as RestBudgetExhausted — an OlxError
    (cli exit 3 / MCP ToolError), never a BlockedError."""
    cfg = Config(call_deadline_s=2.0, rest_phase_s=0.3, rate_interval_s=0.0)
    svc = OlxService(cfg, db_path=":memory:")

    async def hang_rest(*args, **kwargs):
        await asyncio.sleep(30.0)

    svc.rest.search = hang_rest
    try:
        await svc.add_watch("w", SearchFilters(query="x"), 5)
        with pytest.raises(OlxError) as ei:
            await svc.check_watch("w")
    finally:
        await svc.aclose()
    assert isinstance(ei.value, RestBudgetExhausted)
    assert not isinstance(ei.value, BlockedError)
    assert "budget" in str(ei.value).lower()


# --------------------------------------------------------------------------- #
# version symmetry: identical deadline classification on 3.10 and 3.11+
# --------------------------------------------------------------------------- #

async def test_deadline_classification_is_version_symmetric():
    """asyncio.TimeoutError is an OSError subclass on 3.11+ but not 3.10; the wrapper catches and
    converts it, so classification is identical on both — a raw timeout never leaks as OSError, and
    a call deadline is OlxError (never BlockedError)."""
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


# --------------------------------------------------------------------------- #
# the CLI has no call cap (call_deadline_s=None); the REST phase budget still binds
# --------------------------------------------------------------------------- #

async def test_cli_path_has_no_call_cap():
    """call_deadline_s=None must mean NO cap (not a hidden zero): a REST answer slower than any
    real deadline still returns data, and the wall clock proves we actually waited."""
    svc = _svc(call_deadline_s=None, rate_interval_s=0.0)

    async def slow_rest(*args, **kwargs):
        await asyncio.sleep(0.3)
        return [AdSummary(id=1, title="t", url="u")]

    svc.rest.search = slow_rest
    try:
        t0 = time.monotonic()
        ads = await svc.search(SearchFilters(query="x"), 5)
        dt = time.monotonic() - t0
    finally:
        await svc.aclose()
    assert ads and ads[0].title == "t"
    assert dt >= 0.3, "returned early — a call cap is still being applied on the None path"

    # Contrast: the same slow call does hit a finite cap, so None (not a pass-always stub) let it through.
    capped = _svc(call_deadline_s=0.1, rate_interval_s=0.0)
    capped.rest.search = slow_rest
    try:
        with pytest.raises(OlxError):
            await capped.search(SearchFilters(query="x"), 5)
    finally:
        await capped.aclose()


async def test_rest_phase_without_call_cap_is_still_bounded():
    """None lifts only the CALL cap, never the inner rest_phase_s budget: with call_deadline_s=None
    and a hanging REST, _rest_phase still times out at rest_phase_s -> RestBudgetExhausted (the
    reserve-present hand-off)."""
    svc = _svc(call_deadline_s=None, rest_phase_s=0.3, rate_interval_s=0.0)

    async def hang_rest(*args, **kwargs):
        await asyncio.sleep(30.0)

    svc.rest.search = hang_rest
    try:
        await svc.add_watch("w", SearchFilters(query="x"), 5)  # local sqlite, no network
        with pytest.raises(RestBudgetExhausted):
            await svc.check_watch("w")  # no HTML fallback -> the budget error surfaces directly
    finally:
        await svc.aclose()


# --------------------------------------------------------------------------- #
# an uncapped (CLI) call must degrade to HTML exactly like a capped (MCP) one
# --------------------------------------------------------------------------- #

async def test_search_without_call_cap_falls_back_to_html_when_rest_times_out():
    """call_deadline_s=None must not lose the HTML hand-off: REST hanging past rest_phase_s becomes
    RestBudgetExhausted and _search runs the fallback, returning cards — not an exception."""
    svc = _svc(call_deadline_s=None, rest_phase_s=0.2, rate_interval_s=0.0)

    async def hang_rest(*args, **kwargs):
        await asyncio.sleep(30.0)

    svc.rest.search = hang_rest

    invoked: list[int] = []

    async def fallback(filters, n):
        invoked.append(n)
        return [AdSummary(id=1, title="t", url="u")]

    svc.html.search = fallback
    try:
        ads = await svc.search(SearchFilters(query="x"), 5)
    finally:
        await svc.aclose()
    assert invoked == [5], "HTML fallback was never invoked on the uncapped path"
    assert ads and ads[0].title == "t"


async def test_ad_url_without_call_cap_falls_back_to_html():
    """Same hand-off for `olx ad <url>`: REST get_ad hangs past rest_phase_s -> RestBudgetExhausted ->
    _ad follows the URL through the HTML fallback and returns a real AdFull."""
    svc = _svc(call_deadline_s=None, rest_phase_s=0.2, rate_interval_s=0.0)

    async def hang_ad(*args, **kwargs):
        await asyncio.sleep(30.0)

    svc.rest.get_ad = hang_ad

    async def fallback(id_or_url):
        return AdFull(id=941340660, title="t", url="u")

    svc.html.get_ad_by_url = fallback
    try:
        ad = await svc.ad("https://www.olx.ua/d/uk/obyavlenie/tp-941340660.html")
    finally:
        await svc.aclose()
    assert isinstance(ad, AdFull) and ad.id == 941340660
