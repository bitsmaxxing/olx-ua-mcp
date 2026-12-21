import httpx
import pytest
from conftest import FakeClock, load, make_client, make_sleep

from olxscraper.backends.base import BlockedError, NotFoundError, OlxError
from olxscraper.backends.rest import RestClient
from olxscraper.config import Config
from olxscraper.models import SearchFilters
from olxscraper.policy import RetryTransport


def _offers_handler(*pages):
    calls = {"offsets": []}

    def handler(request: httpx.Request) -> httpx.Response:
        off = int(request.url.params.get("offset", "0"))
        calls["offsets"].append(off)
        page = pages[min(len(calls["offsets"]) - 1, len(pages) - 1)]
        return httpx.Response(200, json=page)
    handler.calls = calls
    return handler


@pytest.mark.asyncio
async def test_build_params_uses_validated_names():
    f = SearchFilters(query="ноутбук", category_id=6, city_id=268,
                      price_from=100, price_to=5000, sort="created_time:desc")
    p = RestClient.build_params(f, offset=40)
    assert p == {
        "query": "ноутбук", "category_id": "6", "city_id": "268",
        "filter_float_price:from": "100.0", "filter_float_price:to": "5000.0",
        "sort_by": "created_time:desc", "currency": "UAH", "offset": "40",
    }
    assert not any(k.startswith("search[") for k in p), "wrapped form is ignored by API"


@pytest.mark.asyncio
async def test_search_pages_by_offset_and_dedups():
    p1, p2 = load("rest_q_noutbuk.json"), load("rest_q_noutbuk.json")  # full overlap
    h = _offers_handler(p1, p2)
    async with make_client(h) as client:
        rc = RestClient(Config(), client=client)
        ads = await rc.search(SearchFilters(query="x"), max_ads=80)
    ids = [a.id for a in ads]
    assert len(ids) == len(set(ids)) == 52
    assert h.calls["offsets"] == [0, 40]


@pytest.mark.asyncio
async def test_search_respects_max_ads():
    p1 = load("rest_q_noutbuk.json")
    async with make_client(_offers_handler(p1, p1)) as client:
        rc = RestClient(Config(), client=client)
        ads = await rc.search(SearchFilters(query="x"), max_ads=10)
    assert len(ads) == 10


@pytest.mark.asyncio
async def test_blocked_raises_on_403():
    def handler(req): return httpx.Response(403)
    async with make_client(handler) as client:
        rc = RestClient(Config(), client=client)
        with pytest.raises(BlockedError):
            await rc.search(SearchFilters(query="x"), 10)


@pytest.mark.asyncio
async def test_get_ad_single_offer():
    def handler(req): return httpx.Response(200, json=load("rest_ad_single.json"))
    async with make_client(handler) as client:
        rc = RestClient(Config(), client=client)
        ad = await rc.get_ad(941340660)
    assert ad.id == 941340660
    assert "Apple" in ad.description or len(ad.description) > 30
    assert ad.photos and ad.price.value == 37800


@pytest.mark.asyncio
async def test_not_found_maps_to_error():
    def handler(req): return httpx.Response(404)
    async with make_client(handler) as client:
        rc = RestClient(Config(), client=client)
        with pytest.raises(NotFoundError):
            await rc.get_ad(1)


@pytest.mark.asyncio
async def test_403_is_not_retried():
    state = {"n": 0}
    def handler(req):
        state["n"] += 1
        return httpx.Response(403)
    async with make_client(handler) as client:
        rc = RestClient(Config(), client=client)
        rt = RetryTransport(is_transient=lambda e: isinstance(e, BlockedError) and e.status == 429,
                            sleep=make_sleep(FakeClock()))
        with pytest.raises(BlockedError) as ei:
            await rt.run(rc.search, SearchFilters(query="x"), 5)
    assert state["n"] == 1 and ei.value.status == 403


@pytest.mark.asyncio
async def test_retry_recovers_after_blocked():
    state = {"n": 0}
    def handler(req):
        state["n"] += 1
        if state["n"] == 1:
            return httpx.Response(429)
        return httpx.Response(200, json=load("rest_cat6.json"))
    clock = FakeClock()
    async with make_client(handler) as client:
        rc = RestClient(Config(), client=client)
        rt = RetryTransport(is_transient=lambda e: isinstance(e, BlockedError),
                            sleep=make_sleep(clock))
        ads = await rt.run(rc.search, SearchFilters(category_id=6), 5)
    assert len(ads) == 5 and state["n"] == 2


@pytest.mark.asyncio
async def test_injected_client_redirect_loop_raises_olxerror_not_raw_httpx():
    """An injected httpx client that 302s to itself makes follow_redirects raise
    TooManyRedirects (MRO RequestError -> HTTPError, NOT TransportError). RestClient's
    client branch must keep it inside OlxError so cli.py / mcp_server catch it, rather
    than surfacing a raw httpx traceback."""
    def loop(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": str(request.url)})
    client = httpx.AsyncClient(transport=httpx.MockTransport(loop), follow_redirects=True)
    try:
        rc = RestClient(Config(), client=client)
        with pytest.raises(OlxError) as ei:
            await rc.search(SearchFilters(query="x"), 5)
    finally:
        await client.aclose()
    assert "transport error" in str(ei.value)  # our mapped message, not a bare httpx repr
