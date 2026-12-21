import json
import shutil

import pytest
from conftest import load

from olxscraper.backends.base import BlockedError, NotFoundError
from olxscraper.backends.html import HtmlBackend, html_routes
from olxscraper.backends.rest import RestClient
from olxscraper.backends.transport import (
    ChainedTransport,
    CurlTransport,
    HttpResult,
    HttpxTransport,
    JinaTransport,
    TransportFailure,
    _curl_args,
    build_transport,
    extract_jina_json,
)
from olxscraper.config import Config
from olxscraper.models import SearchFilters


class FakeRoute:
    """Transport stub: records calls, returns (or raises) a canned outcome."""

    def __init__(self, name, outcome):
        self.name = name
        self.outcome = outcome
        self.calls = []

    async def fetch(self, url, params=None, headers=None, *, expect_json=False):
        self.calls.append({"url": url, "params": params, "headers": headers,
                           "expect_json": expect_json})
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def make_runner(outcome):
    calls = []

    async def runner(url, headers, cfg):
        calls.append({"url": url, "headers": headers})
        if isinstance(outcome, Exception):
            raise outcome
        return outcome
    runner.calls = calls
    return runner


# --------------------------------------------------------------------------- #
# curl route
# --------------------------------------------------------------------------- #

async def test_curl_route_encodes_params_and_keeps_headers():
    runner = make_runner(HttpResult(200, '{"data": []}', via="curl"))
    t = CurlTransport(Config(), runner=runner)
    res = await t.fetch("https://www.olx.ua/api/v1/offers",
                        {"query": "монітор LCD", "filter_float_price:to": 600.0},
                        {"User-Agent": "UA/1", "X-Sitecode": "olxua"})
    assert res.status_code == 200 and res.via == "curl"
    url = runner.calls[0]["url"]
    assert "query=%D0%BC%D0%BE%D0%BD%D1%96%D1%82%D0%BE%D1%80+LCD" in url
    # the colon must survive URL-encoding, otherwise the API ignores the filter
    assert "filter_float_price%3Ato=600.0" in url
    assert runner.calls[0]["headers"]["X-Sitecode"] == "olxua"


async def test_curl_route_rejects_non_json_when_json_expected():
    # OLX answers 200 with an interstitial page instead of JSON
    runner = make_runner(HttpResult(200, "<html>Request blocked</html>"))
    t = CurlTransport(Config(), runner=runner)
    with pytest.raises(TransportFailure):
        await t.fetch("https://www.olx.ua/api/v1/offers", None, {}, expect_json=True)
    assert t.name == "curl"


def test_curl_argv_never_wears_a_browser_ua():
    # OLX 403s a browser UA off curl's TLS stack on /api/v1/offers/<id> (200 with curl's own)
    cfg = Config(curl_user_agent=None)
    args = _curl_args("https://www.olx.ua/api/v1/offers/916939581", cfg.headers, cfg, "/tmp/b")
    assert "-A" not in args and "User-Agent" not in " ".join(args)
    assert all("Mozilla" not in a for a in args)
    assert "--http1.1" not in args
    assert args[-1] == "https://www.olx.ua/api/v1/offers/916939581"  # URL after the flags


def test_curl_argv_forwards_api_headers_and_an_opt_in_ua():
    args = _curl_args("https://x/y", Config().headers, Config(), "/tmp/b")
    assert "X-Sitecode: olxua" in args and "Version: v1.21" in args
    cfg = Config(curl_user_agent="curl/8.0")
    args = _curl_args("https://x/y", cfg.headers, cfg, "/tmp/b")
    assert args[args.index("-A") + 1] == "curl/8.0"
    assert not any(a.startswith("User-Agent:") for a in args)


def test_curl_argv_bounds_the_wait():
    args = _curl_args("https://x/y", {}, Config(timeout_s=5), "/tmp/b")
    assert args[args.index("--max-time") + 1] == "5"
    assert args[args.index("--connect-timeout") + 1] == "5"
    args = _curl_args("https://x/y", {}, Config(timeout_s=45), "/tmp/b")
    assert args[args.index("--connect-timeout") + 1] == "10"


# --------------------------------------------------------------------------- #
# jina route
# --------------------------------------------------------------------------- #

def test_extract_jina_json_from_markdown_banner():
    payload = {"data": [{"id": 1, "title": "x"}]}
    body = ("Title: \n\nURL Source: https://www.olx.ua/api/v1/offers\n\n"
            "Markdown Content:\n" + json.dumps(payload, ensure_ascii=False))
    assert extract_jina_json(body) == payload
    # already-clean JSON and JSON arrays also parse
    assert extract_jina_json(json.dumps(payload)) == payload
    assert extract_jina_json("Markdown Content:\n[1, 2]") == [1, 2]
    assert extract_jina_json("Markdown Content:\nno json here") is None


async def test_jina_route_prefixes_host_and_reserialises_json():
    payload = load("rest_ad_single.json")
    wrapped = "Title: x\n\nMarkdown Content:\n" + json.dumps(payload)
    runner = make_runner(HttpResult(200, wrapped, via="curl"))
    t = JinaTransport(Config(), runner=runner)
    res = await t.fetch("https://www.olx.ua/api/v1/offers", {"query": "x"}, {},
                        expect_json=True)
    assert runner.calls[0]["url"].startswith("https://r.jina.ai/https://www.olx.ua/api/v1/offers?query=x")
    assert json.loads(res.text) == payload and res.via == "jina"


async def test_jina_route_fails_when_body_is_not_json():
    runner = make_runner(HttpResult(200, "Markdown Content:\nYou've been blocked"))
    t = JinaTransport(Config(), runner=runner)
    with pytest.raises(TransportFailure):
        await t.fetch("https://www.olx.ua/api/v1/offers", None, {}, expect_json=True)


# --------------------------------------------------------------------------- #
# chain
# --------------------------------------------------------------------------- #

async def test_chain_moves_to_next_route_on_403():
    first = FakeRoute("curl", HttpResult(403, "Request blocked"))
    second = FakeRoute("jina", HttpResult(200, '{"data": []}', via="jina"))
    chain = ChainedTransport([first, second])
    res = await chain.fetch("https://www.olx.ua/api/v1/offers", {"query": "x"}, {},
                            expect_json=True)
    assert res.via == "jina" and len(first.calls) == 1 and len(second.calls) == 1
    assert second.calls[0]["expect_json"] is True


async def test_chain_moves_on_failure_exception_and_keeps_429_status():
    first = FakeRoute("curl", HttpResult(429, ""))
    second = FakeRoute("jina", TransportFailure("jina: HTTP 429", status=429))
    chain = ChainedTransport([first, second])
    with pytest.raises(TransportFailure) as ei:
        await chain.fetch("https://www.olx.ua/api/v1/offers", None, {})
    assert ei.value.status == 429  # RetryTransport / HTML fallback read this


async def test_chain_returns_404_without_trying_next_route():
    first = FakeRoute("curl", HttpResult(404, ""))
    second = FakeRoute("jina", HttpResult(200, "{}"))
    chain = ChainedTransport([first, second])
    res = await chain.fetch("https://www.olx.ua/api/v1/offers/1", None, {})
    assert res.status_code == 404 and not second.calls


async def test_chain_moves_to_next_route_on_unfollowed_3xx():
    # a route that hands back a bare 3xx never reached the final answer — try the next
    first = FakeRoute("curl", HttpResult(301, "", via="curl"))
    second = FakeRoute("jina", HttpResult(200, '{"data": []}', via="jina"))
    chain = ChainedTransport([first, second])
    res = await chain.fetch("https://www.olx.ua/uk/list/q-noutbuk", None, {})
    assert res.via == "jina" and res.status_code == 200
    assert len(first.calls) == 1 and len(second.calls) == 1


async def test_chain_reports_3xx_status_in_aggregate_failure():
    # every route stuck on a redirect: fail with the status in the message, like the 4xx case
    chain = ChainedTransport([FakeRoute("httpx", HttpResult(301, "", via="httpx"))])
    with pytest.raises(TransportFailure) as ei:
        await chain.fetch("https://www.olx.ua/uk/list/q-noutbuk", None, {})
    assert ei.value.status == 301
    assert "httpx: HTTP 301" in str(ei.value)


# --------------------------------------------------------------------------- #
# wiring: config -> service -> rest/html
# --------------------------------------------------------------------------- #

def test_build_transport_defaults_to_curl_then_httpx_then_jina(monkeypatch):
    monkeypatch.delenv("OLX_TRANSPORT_CHAIN", raising=False)
    t = build_transport(Config())
    assert isinstance(t, ChainedTransport) and t.route_names == ["curl", "httpx", "jina"]


def test_build_transport_honours_env_override(monkeypatch):
    monkeypatch.setenv("OLX_TRANSPORT_CHAIN", "httpx")
    t = build_transport(Config())
    assert not isinstance(t, ChainedTransport) and t.name == "httpx"


def test_build_transport_shares_one_httpx_pool(monkeypatch):
    monkeypatch.delenv("OLX_TRANSPORT_CHAIN", raising=False)
    shared = HttpxTransport(Config())
    rest = build_transport(Config())
    html = build_transport(Config(), names=html_routes(Config()), http_route=shared)
    assert isinstance(rest, ChainedTransport)
    assert shared not in rest.links          # separate instance unless asked for
    assert shared in html.links              # one pool reused across chains


def test_html_routes_drop_the_proxy_but_keep_the_plain_client():
    assert html_routes(Config(transport_chain=("curl", "jina"))) == ("curl", "httpx")
    assert html_routes(Config(transport_chain=("jina",))) == ("httpx",)
    assert html_routes(Config(transport_chain=("httpx", "curl"))) == ("httpx", "curl")


async def test_chain_uses_the_rate_limiter_between_hops():
    hops: list[int] = []

    async def before_route() -> None:
        hops.append(1)

    chain = ChainedTransport([FakeRoute("curl", HttpResult(403, "")),
                              FakeRoute("httpx", HttpResult(200, "{}"))],
                             before_route=before_route)
    res = await chain.fetch("https://www.olx.ua/api/v1/offers", None, {})
    assert res.status_code == 200
    assert len(hops) == 1  # hop 1 is already paid for by RestClient's acquire


async def test_rest_client_reads_through_transport_and_reports_block_status():
    payload = load("rest_q_noutbuk.json")
    ok = RestClient(Config(), transport=FakeRoute("curl", HttpResult(200, json.dumps(payload))),
                    limiter=None)
    ads = await ok.search(SearchFilters(query="ноутбук"), 5)
    assert len(ads) == 5 and all(a.id > 0 and a.price.value for a in ads)

    blocked = ChainedTransport([FakeRoute("curl", HttpResult(403, "")),
                                FakeRoute("jina", TransportFailure("403", status=403))])
    with pytest.raises(BlockedError) as ei:
        await RestClient(Config(), transport=blocked).search(SearchFilters(query="x"), 5)
    assert ei.value.status == 403

    gone = RestClient(Config(), transport=ChainedTransport([FakeRoute("curl", HttpResult(404, ""))]))
    with pytest.raises(NotFoundError):
        await gone.get_ad(1)


async def test_html_backend_uses_transport_chain():
    page = ('<div data-testid="l-card"><div data-testid="ad-card-title"><h6>t</h6></div>'
            '<a data-testid="card-title-link" href="/d/uk/obyavlenie/x-ID1234567.html">x</a>'
            '<p data-testid="ad-price">1 грн.</p></div>')
    route = FakeRoute("curl", HttpResult(200, page))
    hb = HtmlBackend(Config(), transport=route)
    ads = await hb.search(SearchFilters(query="x"), 5)
    assert len(ads) == 1 and ads[0].id == 1234567
    assert route.calls[0]["url"].endswith("/uk/list/q-x/")


# --------------------------------------------------------------------------- #
# the routes executed for real, against a local server (no OLX, no internet)
# --------------------------------------------------------------------------- #

@pytest.fixture
def local_server():
    """Serves /ok -> 200 JSON, /redir -> 301 to /ok, anything else -> 403; records
    the UA it received."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    seen: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.headers.get("User-Agent", ""))
            if self.path.startswith("/redir"):
                # a bare 301 to /ok, exactly like https://www.olx.ua/uk/list/q-noutbuk
                # (missing trailing slash) answers — empty body on purpose
                self.send_response(301)
                self.send_header("Location", "/ok")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            ok = self.path.startswith("/ok")
            body = b'{"data": []}' if ok else b"Request blocked"
            self.send_response(200 if ok else 403)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):  # keep pytest output clean
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", seen
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.skipif(shutil.which("curl") is None, reason="needs a system curl")
async def test_real_curl_route_reads_status_and_body(local_server):
    base, seen = local_server
    res = await CurlTransport(Config(curl_user_agent=None)).fetch(f"{base}/ok", {"q": "x"})
    assert res.status_code == 200 and res.via == "curl"
    assert res.json() == {"data": []}
    assert seen[-1].startswith("curl/")  # curl's own UA — the one OLX accepts
    blocked = await CurlTransport(Config()).fetch(f"{base}/nope")
    assert blocked.status_code == 403


@pytest.mark.skipif(shutil.which("curl") is None, reason="needs a system curl")
async def test_curl_route_reports_a_missing_binary_as_a_route_failure(local_server):
    base, _ = local_server
    t = CurlTransport(Config(curl_path="definitely-not-curl"))
    with pytest.raises(TransportFailure) as ei:
        await t.fetch(f"{base}/ok")
    assert "not found" in str(ei.value)


async def test_html_chain_survives_a_host_without_curl(local_server):
    """The fallback used to work on plain httpx — dropping curl must not drop HTML."""
    base, _ = local_server
    cfg = Config(curl_path="definitely-not-curl")
    chain = build_transport(cfg, names=html_routes(cfg))
    res = await chain.fetch(f"{base}/ok")
    assert res.via == "httpx" and res.status_code == 200


async def test_httpx_route_follows_a_redirect(local_server):
    base, _ = local_server
    route = HttpxTransport(Config())
    try:
        res = await route.fetch(f"{base}/redir")
    finally:
        await route.aclose()
    assert res.status_code == 200 and len(res.text) > 0


async def test_html_chain_follows_a_redirect(local_server):
    """The HTML fallback must reach the real page behind a trailing-slash 301,
    not hand BeautifulSoup an empty body."""
    base, _ = local_server
    cfg = Config(curl_path="definitely-not-curl")
    chain = build_transport(cfg, names=html_routes(cfg))
    res = await chain.fetch(f"{base}/redir")
    assert res.via == "httpx" and res.status_code == 200
    assert res.json() == {"data": []}


async def test_rest_client_follows_a_redirect_to_json(local_server):
    """A REST route behind a 301 must return the parsed body, not raise the
    misleading 'non-JSON response' error."""
    base, _ = local_server
    route = HttpxTransport(Config())
    try:
        rest = RestClient(Config(), transport=route, limiter=None)
        data = await rest._get_json(f"{base}/redir")
    finally:
        await route.aclose()
    assert data == {"data": []}


async def test_httpx_route_reuses_one_client(local_server):
    base, seen = local_server
    route = HttpxTransport(Config())
    await route.fetch(f"{base}/ok")
    await route.fetch(f"{base}/ok")
    client = route._client
    assert client is not None
    await route.aclose()
    assert route._client is None
    assert len(seen) == 2  # both requests went out
