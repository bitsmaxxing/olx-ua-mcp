import pytest

from olxscraper.backends.base import BlockedError, OlxError
from olxscraper.backends.html import HtmlBackend, _decode_slug_id, _parse_price
from olxscraper.backends.transport import TransportFailure
from olxscraper.config import Config
from olxscraper.models import Price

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
    # the emotion <style> blocks live INSIDE the same <p data-testid="ad-price">;
    # a "{" in any label means the CSS leaked through _safe_text again
    assert all("{" not in (a.price.label or "") for a in ads)
    # the negotiable rule must not be dead code on real markup
    assert any(a.price.negotiable for a in ads), "no fixture card marked negotiable"


def test_negotiable_chip_is_reported(backend, fixtures_dir):
    # archived card 5 is "700 грн.Договірна": amount + haggling chip in one element
    ads = backend.parse_cards((fixtures_dir / "html_listing.html").read_text(encoding="utf-8"), max_ads=20)
    chip = [a for a in ads if a.price.value == 700.0]
    assert chip, "expected a 700 грн. card in the fixture"
    assert chip[0].price.negotiable is True
    assert chip[0].price.currency == "UAH"


@pytest.mark.parametrize("text, value, currency, negotiable", [
    ("Договірна", None, None, True),
    ("Ціна: договірна", None, None, True),            # no longer requires exact label
    ("12 800 грн. Договірна", 12800.0, "UAH", True),  # amount + chip (the 21% case)
    ("0 грн.", 0.0, "UAH", False),                    # zero is a price, not None
    ("150 $", 150.0, "USD", False),
    ("150 UAH", 150.0, "UAH", False),                 # п.4: "uah" now maps to UAH
    ("1 234,56 грн.", 1234.0, "UAH", False),          # known compromise: no decimal guessing, копійки зрізаються
    ("−5% 3 400 грн.", 3400.0, "UAH", False),         # amount = longest candidate, not the "5"
    ("Безкоштовно", None, None, True),
    ("free", None, None, True),
])
def test_parse_price_edge_cases(text, value, currency, negotiable):
    p = _parse_price(text)
    assert p.value == value
    assert p.currency == currency
    assert p.negotiable is negotiable


def test_parse_price_empty_is_bare_price():
    assert _parse_price("") == Price()
    assert _parse_price(None) == Price()


def test_price_element_comment_does_not_become_the_amount(backend):
    # find_all(string=True) also yields Comment nodes; their text must never reach
    # the label/amount — here a CSS-in-comment "3 400" sits next to the real "5 грн."
    ad = backend.parse_ad("<div data-testid=\"ad-price-container\">"
                          "<!-- .x{content:'3 400'} --><h3>5 грн.</h3></div>")
    assert ad.price.value == 5.0
    assert ad.price.label == "5 грн."


def test_slug_id_not_decodable_returns_zero():
    assert _decode_slug_id("https://olx.ua/x-ID11HLHS.html") == 0
    assert _decode_slug_id("https://olx.ua/x-ID941340660.html") == 941340660
