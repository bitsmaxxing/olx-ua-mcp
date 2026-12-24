"""MCP server exposing OLX tools (stdio). mcp SDK 2.x (MCPServer).

Tool names keep the ``olx_`` prefix: it's the published 1.1.0 contract, so the PR #2 rename that
dropped it (never released) was reverted rather than silently break users' tools.include/allowlists.

Never print() to stdout here — stdout is the protocol channel; logs go to stderr.
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .backends.base import OlxError
from .models import SearchFilters
from .service import OlxService


def _guard():
    """context manager: translate client errors into MCP ToolError with actionable text"""
    from contextlib import contextmanager

    @contextmanager
    def ctx():
        try:
            yield
        except OlxError as exc:
            raise ToolError(str(exc)) from exc
    return ctx()

logging.basicConfig(format="%(levelname)s %(name)s: %(message)s")  # -> stderr


@asynccontextmanager
async def _lifespan(app):
    """Release the service's httpx pool + sqlite when the server stops."""
    yield
    if _service is not None:
        await _service.aclose()


mcp = MCPServer(
    "olx",
    instructions="OLX.ua marketplace: search offers, inspect one ad, monitor saved watches.",
    lifespan=_lifespan,
)

_service: OlxService | None = None


def service() -> OlxService:
    global _service
    if _service is None:
        _service = OlxService()
    return _service


@mcp.tool()
async def olx_categories() -> list[dict]:
    """List top-level OLX.ua categories (id + name). Start here for category searches."""
    with _guard():
        return [c.model_dump() for c in await service().categories()]


@mcp.tool()
async def olx_search(
    query: Annotated[str | None, Field(description="Free-text search, e.g. 'lcd монітор'")] = None,
    category_id: Annotated[int | None, Field(description="OLX numeric category id")] = None,
    city_id: Annotated[int | None, Field(description="OLX numeric city id (Київ=268)")] = None,
    price_from: Annotated[float | None, Field(ge=0)] = None,
    price_to: Annotated[float | None, Field(ge=0)] = None,
    sort: Annotated[str | None, Field(description="'created_time:desc' or 'relevance:desc'")] = None,
    limit: Annotated[int, Field(ge=1, le=100, description="Max ads to return")] = 20,
) -> list[dict]:
    """Search OLX.ua offers. Returns compact ads (id, title, price, city, url) without seller names.

    On the HTML fallback, id is 0 — follow the url; ad accepts it. Prices carry both the
    display label and a numeric value."""
    filters = SearchFilters(query=query, category_id=category_id, city_id=city_id,
                            price_from=price_from, price_to=price_to, sort=sort)
    with _guard():
        ads = await service().search(filters, limit)
    return [a.model_dump(mode="json", exclude={"seller", "description", "params", "photos"})
            if hasattr(a, "seller") else a.model_dump(mode="json")
            for a in ads]


@mcp.tool()
async def olx_ad(
    id_or_url: Annotated[str, Field(description="Numeric ad id or full OLX ad URL")],
) -> dict:
    """Full details of one ad: description, params, photos, delivery. Seller name is hidden.

    If a card's id is 0, pass its url — the real id is recovered."""
    with _guard():
        ad = await service().ad(id_or_url)
    return ad.model_dump(mode="json", exclude={"seller"})


@mcp.tool()
async def olx_watch_add(
    name: Annotated[str, Field(min_length=1, max_length=60)],
    query: Annotated[str | None, Field(description="Search text for the saved watch")] = None,
    category_id: int | None = None,
    city_id: int | None = None,
    price_to: Annotated[float | None, Field(ge=0)] = None,
    limit: Annotated[int, Field(ge=1, le=100)] = 40,
) -> str:
    """Save a search as a persistent watch (SQLite) for later new-ads checks."""
    filters = SearchFilters(query=query, category_id=category_id, city_id=city_id, price_to=price_to)
    with _guard():
        return await service().add_watch(name, filters, limit)


@mcp.tool()
async def olx_watch_check(
    name: Annotated[str, Field(description="Watch name created by olx_watch_add")],
) -> list[dict]:
    """Re-run a saved watch; returns ONLY ads never seen before (dedup via SQLite)."""
    with _guard():
        ads = await service().check_watch(name)
    return [a.model_dump(mode="json", exclude={"seller"}) for a in ads]


@mcp.tool()
async def olx_watch_list() -> list[dict]:
    """List saved watches with their filters and last check time."""
    with _guard():
        return service().list_watches()


def main() -> None:
    mcp.run()  # stdio by default


if __name__ == "__main__":
    main()
