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
        # Container first: h4/p[data-testid="ad-price"] search the whole document, so a
        # page with SSR recommendations could leak ANOTHER ad's price, and a wrong
        # number is worse than None. The amount itself is a plain <h3> in the container.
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


# OLX inlines emotion <style> CSS inside the very same price element, and a naive
# get_text() concatenates it: a label containing "{" is the fingerprint of that leak.
_STYLE_TAGS = ("style", "script")


def _safe_text(el) -> str | None:
    """Element text minus <style>/<script> and Comment/Doctype nodes.

    Joined whole, not "first h3/h4/h5/p/span child": on cards the amount is a direct
    text node of the <p> while a "Договірна" chip sits in a trailing <span>, so
    child-first would silently drop the number.
    """
    if el is None:
        return None
    parts = [s.strip() for s in el.find_all(string=True)
             if s.strip() and not isinstance(s, (Comment, Doctype))
             and s.find_parent(_STYLE_TAGS) is None]
    return " ".join(parts) or None


# Number candidates in the text, tolerating single-space thousands grouping ("37 800").
_PRICE_NUM_RE = re.compile(r"\d[\d ]*\d|\d")
_NEGOTIABLE_WORDS = frozenset({"договірна", "торг", "безкоштовно", "free"})


def _parse_price(text: str | None) -> Price:
    """Parse an OLX price string ("37 800 грн.", "Договірна", "150 $") into a Price.

    No decimal guessing: "1 234,56 грн." -> 1234.0 with the label kept whole — UAH
    amounts carry no fraction and guessing "," vs "." is worse than truncating.
    """
    # OLX separates digits and currency with NBSP variants; normalize whitespace runs.
    label = re.sub(r"[\s\u00a0\u2009\u202f]+", " ", text or "").strip()
    if not label:
        return Price()
    # Amount = candidate with the most digits (ties leftmost): right on badge labels
    # ("−5% 3 400 грн." -> 3400), but a trailing longer non-price number in the same
    # element wins too — known trade-off, guards deliberately absent.
    candidates = _PRICE_NUM_RE.findall(label)
    value = None
    if candidates:
        best = max(candidates, key=lambda c: len(c.replace(" ", "")))
        value = float(best.replace(" ", ""))
    low = label.lower().strip(" .")
    # Substring, not exact label: cards ship amount + chip in one element
    # ("12 800 грн. Договірна"), so equality lied negotiable=False on a big share of
    # them; the equality branch stays for numberless labels (безкоштовно/free).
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
