import re

import httpx
import pytest
from conftest import load
from mcp.server.mcpserver.exceptions import ToolError

from olxscraper import mcp_server
from olxscraper.config import Config
from olxscraper.service import OlxService


def install_fake_service(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/offers/941340660"):
            return httpx.Response(200, json=load("rest_ad_single.json"))
        return httpx.Response(200, json=load("rest_q_noutbuk.json"))
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(mcp_server, "_service",
                        OlxService(Config(), http_client=client, db_path=":memory:"))


async def test_tools_registered():
    tools = await mcp_server.mcp.list_tools()
    names = {t.name for t in tools}
    assert names == {"olx_categories", "olx_search", "olx_ad",
                     "olx_watch_add", "olx_watch_check", "olx_watch_list"}
    # olx_ prefix = the published v1.1.0 contract; PR #2's prefix-strip was never released and was
    # reverted rather than break pinned allowlists (full reason in the mcp_server module docstring).
    assert all(n.startswith("olx_") for n in names), "olx_ prefix is the v1.1.0 contract"


async def test_search_description_conditions_the_id_promise():
    """The olx_search description must not promise `id` unconditionally: on the HTML fallback id is
    0, so some sentence must caveat that (fallback / literal 0) and steer the model to `url`. This
    pins the contract, not one phrasing — reverting to unconditional text turns it red."""
    tools = {t.name: t for t in await mcp_server.mcp.list_tools()}
    desc = (tools["olx_search"].description or "").lower()
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", desc) if s.strip()]
    guarded = [s for s in sentences
               if re.search(r"\bid\b", s)
               and re.search(r"\bfallback\b|(?<![\w.])0(?![\w.])", s)
               and re.search(r"\burl\b", s)]
    assert guarded, (
        "search's description promises `id` unconditionally: on the HTML fallback the "
        "id is 0, so the id sentence must carry a caveat and steer the model to `url`"
    )


async def test_search_hides_seller_names(monkeypatch):
    install_fake_service(monkeypatch)
    out = await mcp_server.olx_search(query="ноутбук", limit=5)
    assert len(out) == 5
    assert all("seller" not in item for item in out)
    assert all(item["title"] and item["url"] for item in out)


async def test_ad_tool_excludes_seller(monkeypatch):
    install_fake_service(monkeypatch)
    ad = await mcp_server.olx_ad(id_or_url="941340660")
    assert ad["id"] == 941340660 and "seller" not in ad


async def test_watch_add_check_roundtrip(monkeypatch):
    install_fake_service(monkeypatch)
    msg = await mcp_server.olx_watch_add(name="nb", query="ноутбук", limit=10)
    assert "saved" in msg
    first = await mcp_server.olx_watch_check("nb")
    assert len(first) > 0
    again = await mcp_server.olx_watch_check("nb")
    assert again == []
    listed = await mcp_server.olx_watch_list()
    assert listed and listed[0]["name"] == "nb"


# --------------------------------------------------------------------------- #
# lifecycle: the lifespan hook closes the singleton at server shutdown
# --------------------------------------------------------------------------- #

async def test_lifespan_closes_the_service_singleton(monkeypatch):
    """A live singleton must be aclose()d when the server stops."""
    closes: list[int] = []

    class FakeService:
        async def aclose(self):
            closes.append(1)

    monkeypatch.setattr(mcp_server, "_service", FakeService())
    async with mcp_server._lifespan(mcp_server.mcp):
        pass
    assert closes == [1]


async def test_lifespan_without_a_singleton_is_silent(monkeypatch):
    """_service still None on shutdown: the hook must not raise (an AttributeError would spoil a
    clean exit)."""
    monkeypatch.setattr(mcp_server, "_service", None)
    async with mcp_server._lifespan(mcp_server.mcp):
        pass


# --------------------------------------------------------------------------- #
# olx_watch_add / olx_watch_list must translate client errors like every other tool
# --------------------------------------------------------------------------- #

async def test_watch_tools_on_a_closed_service_return_tool_error(monkeypatch):
    """All watch tools wrap _guard(), so a closed service (OlxError) surfaces as ToolError rather
    than escaping raw into the MCP protocol."""
    svc = OlxService(Config(), db_path=":memory:")
    await svc.aclose()  # closed → service().list_watches() now raises OlxError
    monkeypatch.setattr(mcp_server, "_service", svc)
    with pytest.raises(ToolError):
        await mcp_server.olx_watch_list()
    with pytest.raises(ToolError):
        await mcp_server.olx_watch_add(name="w", query="x")


def test_server_import_module_exists_at_the_declared_floor():
    """The mcp[cli]>=2.0,<3 floor matches the FIRST mcp exposing mcp.server.mcpserver, the module
    this file imports at top level. mcp 1.x imports fine but lacks it, so a 1.x resolve means
    ImportError at server start — this keeps the floor↔import coupling visible."""
    import importlib

    mod = importlib.import_module("mcp.server.mcpserver")
    assert hasattr(mod, "MCPServer")
