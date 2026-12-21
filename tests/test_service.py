import httpx
import pytest
from conftest import FIXTURES, load

from olxscraper.backends.base import OlxError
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
        real = getattr(getattr(svc, attr), "aclose")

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
