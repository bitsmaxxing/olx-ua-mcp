"""OLX internal mobile REST API client.

Verified live 2026-12-15:
  GET /api/v1/offers?query=&category_id=&city_id=&filter_float_price:from=to=&offset=
  GET /api/v1/offers/<numeric_id>
Filter params must NOT be wrapped in search[...] (the wrapped form is silently ignored).
Pagination: 40 offers per page, links.next is signed/short-lived, so we page by offset.
"""
from __future__ import annotations

import json

import httpx

from ..config import Config
from ..models import AdFull, Category, SearchFilters
from .base import BlockedError, NotFoundError, OlxError
from .transport import TransportFailure

PAGE_SIZE = 40


class RestClient:
    def __init__(self, cfg: Config, client: httpx.AsyncClient | None = None, limiter=None,
                 transport=None):
        self.cfg = cfg
        # tests inject an httpx.AsyncClient (MockTransport); production either passes
        # an explicit transport or falls back to the configured route chain.
        self._client = client
        self._transport = transport
        # True only for a chain build_transport() created for us inside _get_json:
        # OlxService owns the transport it injects (and the shared httpx pool inside
        # it), so aclose() must never close someone else's route.
        self._owns_transport = False
        self._limiter = limiter

    async def aclose(self) -> None:
        """Close the route chain this client created for itself, if any. Neither an
        injected transport nor an injected httpx client belongs to us — leave them."""
        if self._transport is not None and self._owns_transport:
            await self._transport.aclose()

    async def _get_json(self, url: str, params: dict | None = None) -> dict:
        if self._limiter:
            await self._limiter.acquire()
        if self._client is not None:
            try:
                resp = await self._client.get(url, params=params, headers=self.cfg.headers)
            except (httpx.HTTPError, httpx.InvalidURL) as exc:
                # httpx.HTTPError covers every request/transport error (incl.
                # TooManyRedirects from a redirect loop); InvalidURL is a plain Exception.
                # Catching only TransportError let these escape past OlxError into a raw
                # traceback that cli.py / mcp_server never catch — same fix as HttpxTransport.
                raise OlxError(f"transport error: {exc}") from exc
            status_code, text = resp.status_code, resp.text
        else:
            transport = self._transport
            if transport is None:
                from .transport import build_transport
                transport = self._transport = build_transport(self.cfg)
                self._owns_transport = True
            try:
                res = await transport.fetch(url, params, self.cfg.headers, expect_json=True)
            except TransportFailure as exc:
                if exc.status in (401, 403, 429):
                    raise BlockedError(str(exc), status=exc.status) from exc
                raise OlxError(f"transport error: {exc}") from exc
            status_code, text = res.status_code, res.text
        if status_code in (401, 403, 429):
            raise BlockedError(f"HTTP {status_code} from {url}", status=status_code)
        if status_code == 404:
            raise NotFoundError(url)
        if status_code >= 400:
            raise OlxError(f"HTTP {status_code} from {url}")
        try:
            return json.loads(text)
        except ValueError as exc:
            raise OlxError(f"non-JSON response from {url}") from exc

    @staticmethod
    def build_params(filters: SearchFilters, offset: int = 0) -> dict:
        p: dict[str, str] = {"currency": filters.currency, "offset": str(offset)}
        if filters.query:
            p["query"] = filters.query
        if filters.category_id:
            p["category_id"] = str(filters.category_id)
        if filters.city_id:
            p["city_id"] = str(filters.city_id)
        if filters.price_from is not None:
            p["filter_float_price:from"] = str(filters.price_from)
        if filters.price_to is not None:
            p["filter_float_price:to"] = str(filters.price_to)
        if filters.sort:
            p["sort_by"] = filters.sort
        return p

    async def search(self, filters: SearchFilters, max_ads: int) -> list[AdFull]:
        url = self.cfg.base_url + self.cfg.offers_path
        seen: set[int] = set()
        ads: list[AdFull] = []
        offset = 0
        while len(ads) < max_ads:
            data = await self._get_json(url, self.build_params(filters, offset))
            page = data.get("data") or []
            if not page:
                break
            new_in_page = 0
            for offer in page:
                try:
                    ad = AdFull.from_rest(offer)
                except (KeyError, TypeError, ValueError):  # malformed offer must not sink the page
                    continue
                if ad.id in seen:
                    continue
                seen.add(ad.id)
                new_in_page += 1
                ads.append(ad)
                if len(ads) >= max_ads:
                    break
            # stop on a short page OR a page with no new ids (promoted repeats)
            if len(page) < PAGE_SIZE or new_in_page == 0:
                break
            offset += PAGE_SIZE
        return ads[:max_ads]

    async def get_ad(self, ad_id: int) -> AdFull:
        data = await self._get_json(f"{self.cfg.base_url}{self.cfg.offers_path}/{ad_id}")
        offer = data.get("data") or data
        return AdFull.from_rest(offer)

    async def categories(self) -> list[Category]:
        # /api/v1/categories is deprecated ("access denied") — categories come from HTML.
        raise NotImplementedError("categories are served by the HTML backend")
