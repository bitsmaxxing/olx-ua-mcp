"""HTML backend: resilience fallback and category catalog.

Selectors verified live 2026-12; the listing/detail parsing approach was informed by
analysis of Kittyskj/OLX-PASC (MIT). Only data-testid/data-cy hooks are used —
hashed emotion CSS classes are deliberately avoided as they churn constantly.
"""
from __future__ import annotations

import re

from bs4 import BeautifulSoup, Comment, Doctype

from ..config import Config
from ..models import AdFull, AdSummary, Category, Location, Price, SearchFilters
from .base import BlockedError, OlxError
from .transport import TransportFailure

_ID_URL_RE = re.compile(r"-ID(\w+)\.html")


def html_routes(cfg: Config) -> tuple[str, ...]:
    """Routes usable for HTML scraping: every configured one except the reader proxy
    (it returns markdown, which the bs4 selectors cannot read). ``httpx`` is always
    kept as the last one — it is the route that works when no curl binary is around."""
    routes = [n for n in cfg.transport_chain if n.strip().lower() != "jina"]
    if "httpx" not in routes:
        routes.append("httpx")
    return tuple(routes)


class HtmlBackend:
    def __init__(self, cfg: Config, client=None, transport=None):
        self.cfg = cfg
        self._client = client  # httpx.AsyncClient injected (tests reuse mocks)
        self._transport = transport
        # True only for a chain build_transport() created for us inside _get_html;
        # an injected transport belongs to OlxService and must stay open.
        self._owns_transport = False

    async def aclose(self) -> None:
        """Close the route chain this backend created for itself, if any."""
        if self._transport is not None and self._owns_transport:
            await self._transport.aclose()

    async def _get_html(self, url: str) -> str:
        headers = {"User-Agent": self.cfg.user_agent, "Accept-Language": self.cfg.language}
        if self._client is None and self._transport is None:
            from .transport import build_transport
            self._transport = build_transport(self.cfg, names=html_routes(self.cfg))
            self._owns_transport = True
        if self._client is not None:
            resp = await self._client.get(url, headers=headers)
            status, text = resp.status_code, resp.text
        else:
            try:
                res = await self._transport.fetch(url, None, headers)
            except TransportFailure as exc:
                # Mirror rest.py: only a real refusal code becomes BlockedError (with the
                # status, so RetryTransport / the search fallback read it); a timeout or
                # network fault (status 0 / any other) is an OlxError — NOT a false claim
                # that "OLX blocked us". Before T-A4 every chain fault looked like a block.
                if exc.status in (401, 403, 429):
                    raise BlockedError(f"transport error: {exc}", status=exc.status) from exc
                raise OlxError(f"transport error: {exc}") from exc
            status, text = res.status_code, res.text
        if status in (401, 403, 429):
            raise BlockedError(f"HTTP {status} from {url}", status=status)
        if status >= 400:
            raise OlxError(f"HTTP {status} from {url}")
        return text

    async def categories(self, html: str | None = None) -> list[Category]:
        html = html if html is not None else await self._get_html(self.cfg.base_url + "/uk/")
        soup = BeautifulSoup(html, "html.parser")
        div = soup.find("div", {"data-testid": "home-categories-menu-row"})
        cats: list[Category] = []
        if not div:
            raise OlxError("category menu not found in home page HTML")
        for link in div.find_all("a"):
            name_el = link.find("p", {"data-nx-name": True}) or link.find("p")
            slug = link.get("data-path") or ""
            cid = re.sub(r"\D", "", link.get("data-cy") or link.get("data-testid") or "")
            href = link.get("href") or ""
            # skip promo/external links (business.olx.ua, utm campaigns) and id-less entries
            if not (name_el and cid.isdigit() and int(cid) > 0
                    and href.startswith("/") and "utm_" not in href):
                continue
            cats.append(Category(id=int(cid), name=name_el.get_text(strip=True), slug=slug or None))
        return cats

    def _search_url(self, filters: SearchFilters) -> str:
        from urllib.parse import quote
        if filters.query:
            # verified live 2026-12-15: /uk/list/q-<query>/ serves server-side l-cards;
            # /uk/search/?search[query]= renders JS-only and yields 0 cards
            return f"{self.cfg.base_url}/uk/list/q-{quote(filters.query)}/"
        if filters.category_id:
            return f"{self.cfg.base_url}/uk/list/?search%5Bcategory_id%5D={filters.category_id}"
        return self.cfg.base_url + "/uk/"

    async def search(self, filters: SearchFilters, max_ads: int) -> list[AdSummary]:  # type: ignore[override]
        return self.parse_cards(await self._get_html(self._search_url(filters)), max_ads)

    def parse_cards(self, html: str, max_ads: int = 10_000) -> list[AdSummary]:
        soup = BeautifulSoup(html, "html.parser")
        out: list[AdSummary] = []
        for block in soup.find_all("div", {"data-testid": "l-card"}):
            title_el = block.find("div", {"data-testid": "ad-card-title"})
            h = title_el.find(["h4", "h5", "h6", "h1", "h2", "h3"]) if title_el else None
            link = block.find("a", {"data-testid": "card-title-link"}) or block.find("a", href=True)
            href = (link or {}).get("href") or ""
            url = href if href.startswith("http") else self.cfg.base_url + href
            m = _ID_URL_RE.search(url)
            price_el = block.find("p", {"data-testid": "ad-price"})
            loc_el = block.find("p", {"data-testid": "location-date"})
            img = block.find("img")
            if not (m and title_el):
                continue
            out.append(AdSummary(
                id=int(m.group(1)) if m.group(1).isdigit() else _decode_slug_id(url),
                title=h.get_text(strip=True) if h else title_el.get_text(strip=True),
                url=url,
                price=_parse_price(_safe_text(price_el)),
                location=Location(city=(loc_el.get_text(strip=True) if loc_el else None)),
                delivery=block.find("div", {"data-testid": "card-delivery-badge"}) is not None,
                photo=(img or {}).get("src"),
            ))
            if len(out) >= max_ads:
                break
        return out  # type: ignore[return-value]

    async def get_ad_by_url(self, url: str) -> AdFull:
        return self.parse_ad(await self._get_html(url))

    async def get_ad(self, ad_id: int) -> AdFull:
        return await self.get_ad_by_url(f"{self.cfg.base_url}/d/uk/obyavlenie/x-ID{ad_id}.html")

    def parse_ad(self, html: str) -> AdFull:
        soup = BeautifulSoup(html, "html.parser")
        desc = soup.find("div", {"data-testid": "ad_description"})
        title = soup.find(attrs={"data-testid": "offer_title"}) or soup.find("h1")
        params: dict[str, str] = {}
        for p_el in (soup.find("div", {"data-testid": "ad-parameters-container"}) or soup).find_all("p"):
            txt = p_el.get_text(strip=True)
            if ":" in txt and len(txt) < 120:
                k, v = txt.split(":", 1)
                params[k.strip()] = v.strip()
        imgs: list[str] = []
        for slide in soup.find_all(attrs={"data-cy": "adPhotos-swiperSlide"}):
            for img in slide.find_all("img"):
                src = img.get("src")
                if src and src not in imgs:
                    imgs.append(src)
        # The detail page has NO h4/p[data-testid="ad-price"] — the amount lives in a
        # plain <h3> inside div[data-testid="ad-price-container"] (proved by
        # tests/fixtures/html_ad_detail.html: text "37 800 грн."), which the old two
        # selector tries never matched, so price was None even though the page paid.
        # The container goes FIRST on purpose: h4/p[data-testid="ad-price"] match
        # anywhere in the document, so SSR recommendation blocks or a deleted-ad page
        # showing "similar offers" could supply some OTHER ad's price — and a wrong
        # number is worse than None. The h4/p tries stay as fallbacks for older shapes.
        price_el = (soup.find(attrs={"data-testid": "ad-price-container"})
                    or soup.find("h4", {"data-testid": "ad-price"})
                    or soup.find("p", {"data-testid": "ad-price"}))
        return AdFull(
            id=_extract_ad_id(html, soup) or 0,
            title=title.get_text(strip=True) if title else "",
            url="",
            price=_parse_price(_safe_text(price_el)),
            description=desc.get_text(separator=" ", strip=True) if desc else "",
            photos=imgs,
            photo=imgs[0] if imgs else None,
            params={k: v for k, v in params.items() if k not in ("ID",)},
        )


# OLX inlines emotion <style> blocks right next to the price text — in
# tests/fixtures/html_ad_detail.html div[data-testid="ad-price-container"] wraps two
# <style>…{font-size:var(…)}…</style> tags and only then <h3>37 800 грн.</h3>, and on
# listing cards the CSS sits directly inside <p data-testid="ad-price">. A naive
# el.get_text() concatenates that CSS into the label; a label containing "{" is the
# fingerprint of that leak. beautifulsoup4 >= 4.13 hides Stylesheet strings from
# get_text(), but the project requirement is >= 4.12, so we filter by parent tag and
# stay safe on every version.
_STYLE_TAGS = ("style", "script")


def _safe_text(el) -> str | None:
    """Human-readable text of an element, with <style>/<script> content dropped.

    Deliberately NOT "the first h3/h4/h5/p/span child": on listing cards the amount
    can be a *direct* text node of <p data-testid="ad-price"> with a "Договірна" chip
    in a trailing <span> (fixture card 5: "700 грн." + <span>Договірна</span>), so
    preferring a child tag would silently drop the number. Joining the element's own
    non-CSS strings keeps both the amount and the negotiable marker.
    """
    if el is None:
        return None
    # isinstance filter: find_all(string=True) yields NavigableString SUBCLASSES too —
    # Comment and Doctype. HTML comments inside a price element are as dangerous as
    # <style>: `<!-- .x{content:'3 400'} --><h3>5 грн.</h3>` would yield value=3400.
    parts = [s.strip() for s in el.find_all(string=True)
             if s.strip() and not isinstance(s, (Comment, Doctype))
             and s.find_parent(_STYLE_TAGS) is None]
    return " ".join(parts) or None


# Number candidates in the text, tolerating single-space thousands grouping ("37 800").
_PRICE_NUM_RE = re.compile(r"\d[\d ]*\d|\d")
_NEGOTIABLE_WORDS = frozenset({"договірна", "торг", "безкоштовно", "free"})


def _parse_price(text: str | None) -> Price:
    """Parse an OLX price string ("37 800 грн.", "Договірна", "150 $") into a Price.

    No decimal-separator guessing: UAH prices on OLX carry no fractional part, and
    guessing between "," and "." risks worse damage than truncation. OLX ad pages
    also embed an __INIT_CONFIG__ JSON blob whose per-currency "priceFormat" is the
    precise upgrade path if a fractional price is ever seen — deliberately not done
    here, since that blob is JS-rendered state and churns with OLX front-end deploys.
    """
    # OLX separates digits and the currency word with NBSP/NARROW NBSP; collapse every
    # run of whitespace (ASCII, NBSP \u00A0, thin \u2009, narrow \u202F, tabs) so the
    # grouping and the label behave identically offline and live.
    label = re.sub(r"[\s\u00a0\u2009\u202f]+", " ", text or "").strip()
    if not label:
        return Price()
    # The amount is the candidate with the most digits, not the leftmost one: a
    # marketing label like "−5% 3 400 грн." must yield 3400, not the "5" from "5%"
    # (ties keep the leftmost candidate — max() returns the first maximum).
    # KNOWN TRADE-OFF: a longer NON-price number in the same element (a stray ad id,
    # a timestamp) now WINS over the amount — "3 400 грн. 943438197" parses as
    # 943438197.0. Not observed on archived OLX markup: 0 of the 53 price elements
    # (52 listing cards + 1 detail container) have more than one numeric run, and the
    # longest candidate across all of them is 5 digits.
    # Related: _PRICE_NUM_RE (\d[\d ]*\d) is greedy about spaces, so two amounts
    # separated by NOTHING but a space GLUE into one monster candidate —
    # "3 400 2 900" yields 34002900.0. A currency word breaks the run, so the
    # realistic two-amount label "3 400 грн. 2 900 грн." parses correctly as 3400.0.
    # This glueing is NEW behaviour introduced by this fix: before it the HTML path
    # never parsed numbers at all (Price(value=...) appeared nowhere in the file),
    # so there was no pre-existing hazard to preserve. The only known defense is
    # _safe_text's narrow surface — only p[data-testid="ad-price"] and
    # div[data-testid="ad-price-container"] are ever fed here — not the regex.
    # Kept as a documented boundary; speculative guards deliberately not added.
    candidates = _PRICE_NUM_RE.findall(label)
    value = None
    if candidates:
        best = max(candidates, key=lambda c: len(c.replace(" ", "")))
        value = float(best.replace(" ", ""))
    low = label.lower().strip(" .")
    # "договірна"/"торг" as a *substring* of a price element is always about haggling:
    # the old exact-label rule (value is None and low in _NEGOTIABLE_WORDS) returned a
    # confident negotiable=False on 11 of the 52 archived listing cards ("12 800 грн.
    # Договірна", "26 000 грн. Договірна", …) and missed "Ціна: договірна" — 21% of
    # cards lied. The equality branch stays for number-less labels (безкоштовно/free)
    # where the whole label IS the word.
    negotiable = ("договірна" in low or "торг" in low
                  or (value is None and low in _NEGOTIABLE_WORDS))
    if re.search(r"гривн|uah|грн", low):
        currency = "UAH"
    elif "$" in low or "usd" in low:
        currency = "USD"
    elif "€" in low or "eur" in low:
        currency = "EUR"
    else:
        currency = None
    return Price(value=value, currency=currency, label=label, negotiable=negotiable)


def _decode_slug_id(url: str) -> int:
    """URL slug (e.g. ID11HLHS) is NOT numerically decodable — return 0.
    The real numeric id is recovered from the ad page footer by parse_ad()."""
    m = _ID_URL_RE.search(url)
    if m and m.group(1).isdigit():
        return int(m.group(1))
    return 0


def _extract_ad_id(html: str, soup) -> int | None:
    footer = soup.find("div", {"data-cy": "ad-footer-bar-section"})
    if footer:
        m = re.search(r"ID[:\s]+(\d+)", footer.get_text(" ", strip=True))
        if m:
            return int(m.group(1))
    m = re.search(r"/(\d{6,})\.html", html)
    return int(m.group(1)) if m else None
