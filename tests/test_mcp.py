import httpx
from conftest import load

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
    assert names == {"categories", "search", "ad",
                     "watch_add", "watch_check", "watch_list"}
    assert not any(n.startswith("olx_") for n in names), "server name already prefixes the tool"


async def test_search_hides_seller_names(monkeypatch):
    install_fake_service(monkeypatch)
    out = await mcp_server.search(query="ноутбук", limit=5)
    assert len(out) == 5
    assert all("seller" not in item for item in out)
    assert all(item["title"] and item["url"] for item in out)


async def test_ad_tool_excludes_seller(monkeypatch):
    install_fake_service(monkeypatch)
    ad = await mcp_server.ad(id_or_url="941340660")
    assert ad["id"] == 941340660 and "seller" not in ad


async def test_watch_add_check_roundtrip(monkeypatch):
    install_fake_service(monkeypatch)
    msg = await mcp_server.watch_add(name="nb", query="ноутбук", limit=10)
    assert "saved" in msg
    first = await mcp_server.watch_check("nb")
    assert len(first) > 0
    again = await mcp_server.watch_check("nb")
    assert again == []
    listed = await mcp_server.watch_list()
    assert listed and listed[0]["name"] == "nb"
