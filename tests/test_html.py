import pytest

from olxscraper.backends.base import BlockedError, OlxError
from olxscraper.backends.html import HtmlBackend, _decode_slug_id
from olxscraper.backends.transport import TransportFailure
from olxscraper.config import Config

CATEGORY_COUNT = 16


class _RaisingRoute:
    """Transport double whose fetch always raises a canned TransportFailure, so the tests
    can drive the exact status the chain reported (timeout=0 vs a real refusal code)."""

    name = "fake"

    def __init__(self, exc):
        self._exc = exc

    async def fetch(self, url, params=None, headers=None, *, expect_json=False):
        raise self._exc


async def test_html_chain_timeout_is_olxerror_not_blocked():
    """T-A4 p.1: a timeout/network fault (status 0) on the HTML fallback chain must be a
    plain OlxError, NOT a BlockedError — the old code called every chain fault "blocked",
    so ad(<url>)/HTML could lie that OLX refused us when it never did."""
    hb = HtmlBackend(Config(), transport=_RaisingRoute(TransportFailure(
        "chain: deadline 22s exceeded: curl: timeout", status=0)))
    with pytest.raises(OlxError) as ei:
        await hb._get_html("https://www.olx.ua/d/uk/obyavlenie/x-ID1.html")
    assert not isinstance(ei.value, BlockedError)


async def test_html_chain_refusal_is_blocked_error_with_status():
    """The opposite branch, mirroring rest.py: a genuine refusal code stays a BlockedError
    and carries the status, so RetryTransport / the search fallback still read it."""
    for status in (401, 403, 429):
        hb = HtmlBackend(Config(), transport=_RaisingRoute(
            TransportFailure(f"curl: HTTP {status}", status=status)))
        with pytest.raises(BlockedError) as ei:
            await hb._get_html("https://www.olx.ua/d/uk/obyavlenie/x-ID1.html")
        assert ei.value.status == status


@pytest.fixture
def backend():
    return HtmlBackend(Config())


def test_categories_from_home_fixture(backend, fixtures_dir):
    cats = __import__("asyncio").run(
        backend.categories(html=(fixtures_dir / "html_home.html").read_text(encoding="utf-8")))
    assert len(cats) >= CATEGORY_COUNT
    by_id = {c.id: c for c in cats}
    assert 36 in by_id and by_id[36].name == "Дитячий світ"
    assert all(c.name and c.name != "N/A" and c.id > 0 for c in cats)
    assert len({c.id for c in cats}) == len(cats), "no duplicate ids (promo links leak)"
    assert all("utm_" not in (c.slug or "") for c in cats)


def test_listing_cards_from_category_fixture(backend, fixtures_dir):
    html = (fixtures_dir / "html_listing.html").read_text(encoding="utf-8")
    ads = backend.parse_cards(html, max_ads=20)
    assert ads, "expected cards in saved listing page"
    assert all(a.title and a.price.label for a in ads)
    assert any(a.url.startswith("http") for a in ads)


def test_ad_detail_fixture_full_parse(backend, fixtures_dir):
    ad = backend.parse_ad((fixtures_dir / "html_ad_detail.html").read_text(encoding="utf-8"))
    assert ad.id == 941340660
    assert ad.title and "iPhone" in ad.title
    assert len(ad.description) > 50
    assert len(ad.photos) >= 5


def test_ad_detail_price_from_the_fixture(backend, fixtures_dir):
    ad = backend.parse_ad((fixtures_dir / "html_ad_detail.html").read_text(encoding="utf-8"))
    assert ad.price.label == "37 800 грн."
    assert ad.price.value == 37800.0
    assert ad.price.currency == "UAH"
    assert "{" not in (ad.price.label or "")   # CSS з <style> не має потрапляти у label


def test_listing_cards_carry_numeric_price(backend, fixtures_dir):
    ads = backend.parse_cards((fixtures_dir / "html_listing.html").read_text(encoding="utf-8"), max_ads=20)
    assert ads
    assert [a.price.value for a in ads][:3] == [3400.0, 3600.0, 2700.0]


def test_slug_id_not_decodable_returns_zero():
    assert _decode_slug_id("https://olx.ua/x-ID11HLHS.html") == 0
    assert _decode_slug_id("https://olx.ua/x-ID941340660.html") == 941340660
