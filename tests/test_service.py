import httpx
import pytest
from conftest import FIXTURES, load

from olxscraper.backends.base import BlockedError, OlxError
from olxscraper.backends.transport import ChainedTransport, HttpResult, TransportFailure
from olxscraper.config import Config
from olxscraper.models import SearchFilters
from olxscraper.service import OlxService


def svc_with_fixture_api():
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/offers/941340660"):
            return httpx.Response(200, json=load("rest_ad_single.json"))
        if "city_id" in str(request.url):
            return httpx.Response(200, json=load("rest_q_noutbuk_city268.json"))
        return httpx.Response(200, json=load("rest_q_noutbuk.json"))
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return OlxService(Config(), http_client=client, db_path=":memory:")


async def test_search_returns_summaries_and_stores():
    svc = svc_with_fixture_api()
    ads = await svc.search(SearchFilters(query="ноутбук"), 10)
    assert len(ads) == 10
    assert svc.store.db.execute("SELECT COUNT(*) c FROM ads").fetchone()["c"] == 10


async def test_search_cache_prevents_second_http_call():
    calls = {"n": 0}
    def handler(request):
        calls["n"] += 1
        return httpx.Response(200, json=load("rest_q_noutbuk.json"))
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    svc = OlxService(Config(), http_client=client, db_path=":memory:")
    f = SearchFilters(query="x")
    await svc.search(f, 5)
    await svc.search(f, 5)
    assert calls["n"] == 1


async def test_ad_by_numeric_id():
    svc = svc_with_fixture_api()
    ad = await svc.ad("941340660")
    assert ad.id == 941340660 and ad.title


async def test_blocked_rest_falls_back_to_html(monkeypatch):
    def handler(request):  # everything blocked
        return httpx.Response(403)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    svc = OlxService(Config(), http_client=client, db_path=":memory:")
    html_page = (FIXTURES / "html_listing.html").read_text(encoding="utf-8")
    monkeypatch.setattr(svc.html, "_get_html", lambda url: _coro(html_page))
    ads = await svc.search(SearchFilters(query="монітор"), 8)
    assert len(ads) == 8 and all(a.title for a in ads)


def _coro(value):
    async def _f(): return value
    return _f()


async def test_watch_flow_new_vs_known():
    page1 = load("rest_q_noutbuk.json")
    state = {"n": 0}
    def handler(request):
        state["n"] += 1
        if state["n"] == 1:
            return httpx.Response(200, json=page1)
        d = dict(page1)
        d["data"] = [{**page1["data"][0], "id": 999001}] + page1["data"]
        return httpx.Response(200, json=d)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    svc = OlxService(Config(), http_client=client, db_path=":memory:")
    await svc.add_watch("w1", SearchFilters(query="x"), 60)
    first = await svc.check_watch("w1")
    assert 999001 in {a.id for a in first} and len(first) == 53
    second = await svc.check_watch("w1")
    assert second == []


# --------------------------------------------------------------------------- #
# lifecycle: OlxService owns the shared pool and closes everything (T-A2)
# --------------------------------------------------------------------------- #

async def test_service_aclose_is_safe_and_idempotent():
    """No caller existed at all before T-A2; closing (twice) must not raise.
    db_path=:memory: keeps this off ~/.local/share."""
    svc = OlxService(Config(), db_path=":memory:")
    await svc.aclose()
    await svc.aclose()


async def test_service_aclose_closes_pool_and_both_backends(monkeypatch):
    svc = OlxService(Config(), db_path=":memory:")
    called: list[str] = []

    def spy(attr):
        real = getattr(svc, attr).aclose

        async def wrapper():
            called.append(attr)
            await real()
        return wrapper

    monkeypatch.setattr(svc.http_route, "aclose", spy("http_route"))
    monkeypatch.setattr(svc.rest, "aclose", spy("rest"))
    monkeypatch.setattr(svc.html, "aclose", spy("html"))
    await svc.aclose()
    assert called == ["http_route", "rest", "html"]
    called.clear()
    await svc.aclose()  # idempotent: no second round of closes, no exception
    assert called == []


async def test_requests_after_service_close_never_reopen_a_pool(local_server):
    """The planner's repro, service-level: after aclose() a further request must
    fail cleanly (OlxError) instead of quietly minting a new owned httpx pool."""
    base, _ = local_server
    cfg = Config(base_url=base, transport_chain=("httpx",))
    svc = OlxService(cfg, db_path=":memory:")
    res = await svc.http_route.fetch(f"{base}/ok")  # warm the shared pool
    assert res.status_code == 200 and svc.http_route._client is not None
    await svc.aclose()
    with pytest.raises(OlxError):
        await svc.search(SearchFilters(query="x"), 5)
    assert svc.http_route._client is None


# --------------------------------------------------------------------------- #
# P1: post-shutdown calls stay inside the OlxError taxonomy (T-A3 addendum)
# --------------------------------------------------------------------------- #

class _CountingGoodRoute:
    """A transport double that *succeeds* (so pre-P1 a closed service would happily use it
    and then crash on the closed store) and counts every request, proving refusal happens
    before any network call."""

    name = "count"

    def __init__(self):
        self.n = 0

    async def fetch(self, url, params=None, headers=None, *, expect_json=False):
        import json as _json
        import re as _re
        self.n += 1
        body = load("rest_ad_single.json") if _re.search(r"/offers/\d+", url) \
            else load("rest_q_noutbuk.json")
        return HttpResult(200, _json.dumps(body), via="count")


async def test_store_only_calls_refuse_after_close():
    """add_watch/list_watches/check_watch go straight to SQLite; after aclose() they used
    to raise sqlite3.ProgrammingError (outside the OlxError taxonomy → cli.py exit 3 and
    MCP _guard never fire). They must raise OlxError instead."""
    import sqlite3
    svc = OlxService(Config(), db_path=":memory:")
    f = SearchFilters(query="x")
    await svc.add_watch("w", f, 5)  # seed while open
    await svc.aclose()

    for call in (lambda: svc.add_watch("w2", f, 5),
                 lambda: svc.check_watch("w"),
                 lambda: svc.list_watches()):
        with pytest.raises(OlxError) as ei:
            r = call()
            if hasattr(r, "__await__"):
                await r
        assert not isinstance(ei.value, sqlite3.ProgrammingError)


async def test_network_calls_refuse_before_going_online():
    """search/ad/categories after aclose() must raise OlxError AND never touch the
    transport — proving the guard runs before the deadline wrapper and before any HTTP."""
    svc = OlxService(Config(), db_path=":memory:")
    rest_route, html_route = _CountingGoodRoute(), _CountingGoodRoute()
    svc.rest._transport = rest_route
    svc.html._transport = html_route
    await svc.aclose()

    with pytest.raises(OlxError):
        await svc.search(SearchFilters(query="x"), 5)
    with pytest.raises(OlxError):
        await svc.ad(941340660)
    with pytest.raises(OlxError):
        await svc.categories()
    assert rest_route.n == 0 and html_route.n == 0


async def test_search_after_close_never_touches_the_network():
    """Focused version of the ticket's requirement: one search() after aclose() must make
    ZERO requests (pre-P1 it went out over curl/httpx and only then died at store.upsert)."""
    svc = OlxService(Config(), db_path=":memory:")
    route = _CountingGoodRoute()
    svc.rest._transport = route
    await svc.aclose()
    with pytest.raises(OlxError):
        await svc.search(SearchFilters(query="x"), 5)
    assert route.n == 0


# --------------------------------------------------------------------------- #
# P2: aclose() must never leak the sqlite connection (T-A3 addendum)
# --------------------------------------------------------------------------- #

async def _svc_with_exploding_route_close(monkeypatch):
    """Build a service whose first aclose() step (http_route) raises, so we exercise the
    'early step failed' branch of the try/finally in aclose()."""
    svc = OlxService(Config(), db_path=":memory:")

    async def boom():
        raise RuntimeError("route close exploded")

    monkeypatch.setattr(svc.http_route, "aclose", boom)
    with pytest.raises(RuntimeError):
        await svc.aclose()
    return svc


async def test_aclose_closes_the_store_even_when_a_route_close_raises(monkeypatch):
    """P2 ONLY: after a partial aclose() the SQLite connection must be *genuinely closed*.
    Asserted directly on the connection (svc.store.db.execute), bypassing _ensure_open, so
    this cannot be satisfied by the P1 guard. The old code set _closed=True before the
    close steps and skipped store.close() when a step raised — leaking the connection while
    a second aclose() early-returned. A mutation that drops store.close() from the finally
    must turn THIS test red."""
    import sqlite3
    svc = await _svc_with_exploding_route_close(monkeypatch)
    # the connection itself refuses -> raw ProgrammingError, NOT OlxError: this measures
    # store.close() having run, independent of _ensure_open().
    with pytest.raises(sqlite3.ProgrammingError):
        svc.store.db.execute("select 1")
    await svc.aclose()  # idempotent: second close does not raise again


async def test_partial_aclose_keeps_public_calls_in_the_taxonomy(monkeypatch):
    """P1 role, kept DISTINCT from the P2 connection check: after the same partial aclose()
    a public entry point surfaces OlxError (cli exit 3 / MCP ToolError), not raw sqlite."""
    import sqlite3
    svc = await _svc_with_exploding_route_close(monkeypatch)
    with pytest.raises(OlxError) as ei:
        svc.list_watches()
    assert not isinstance(ei.value, sqlite3.ProgrammingError)


# --------------------------------------------------------------------------- #
# p.1 (T-A4): the changed HTML-fault type must NOT disconnect the search fallback
# --------------------------------------------------------------------------- #

async def test_search_fallback_runs_and_stays_honest_when_html_times_out():
    """The fallback is triggered by REST's failure and must still RUN after T-A4 changed
    what an HTML chain fault raises. Here REST is refused (BlockedError 403 -> fallback
    trigger), the HTML chain then times out (status 0). After the fix that is an OlxError,
    not a false BlockedError, so the surfaced error says 'transport error' and the fallback
    provably executed (one html fetch) — the trigger path is intact, only the type is honest."""
    class _RestBlocked:
        name = "rest-fake"

        async def fetch(self, url, params=None, headers=None, *, expect_json=False):
            raise TransportFailure("curl: HTTP 403", status=403)  # rest.py -> BlockedError(403)

    class _HtmlTimeout:
        name = "html-fake"

        def __init__(self):
            self.calls = 0

        async def fetch(self, url, params=None, headers=None, *, expect_json=False):
            self.calls += 1
            raise TransportFailure("chain: deadline 22s exceeded", status=0)  # -> OlxError

    svc = OlxService(Config(), db_path=":memory:")
    svc.rest._transport = _RestBlocked()
    html_route = _HtmlTimeout()
    svc.html._transport = html_route
    try:
        with pytest.raises(OlxError) as ei:
            await svc.search(SearchFilters(query="x"), 5)
    finally:
        await svc.aclose()
    assert html_route.calls == 1  # fallback WAS invoked (trigger unchanged by the type swap)
    assert not isinstance(ei.value, BlockedError)  # honest: a timeout is not a block
    assert "transport error" in str(ei.value)


# --------------------------------------------------------------------------- #
# p.6 (T-A4, ex-A5): pin that the SERVICE wires the production route chains
# --------------------------------------------------------------------------- #

async def test_service_wires_the_production_route_chains(monkeypatch):
    """No test asserted that the real OlxService builds the right chains. With a default
    Config and NO injected http_client: rest = the full curl,httpx,jina chain; html = the
    same chain minus jina (the proxy returns markdown the bs4 scrapers cannot read). Pure
    construction — no network. delenv pins the default chain even on a machine that has
    OLX_TRANSPORT_CHAIN exported (the sibling Config test already guards against this)."""
    monkeypatch.delenv("OLX_TRANSPORT_CHAIN", raising=False)
    svc = OlxService(Config(), db_path=":memory:")
    try:
        assert isinstance(svc.rest._transport, ChainedTransport)
        assert svc.rest._transport.route_names == ["curl", "httpx", "jina"]
        assert isinstance(svc.html._transport, ChainedTransport)
        assert svc.html._transport.route_names == ["curl", "httpx"]  # jina dropped
    finally:
        await svc.aclose()
