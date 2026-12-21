import asyncio
import gc
import json
import os
import shutil
import sys
import tempfile
import time

import pytest
from conftest import load

from olxscraper.backends.base import BlockedError, NotFoundError, OlxError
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
    assert "-L" in args  # curl follows redirects itself and reports the final code
    assert args[-1] == "https://www.olx.ua/api/v1/offers/916939581"  # URL after the flags


def test_curl_argv_forwards_api_headers_and_an_opt_in_ua():
    args = _curl_args("https://x/y", Config().headers, Config(), "/tmp/b")
    assert "X-Sitecode: olxua" in args and "Version: v1.21" in args
    cfg = Config(curl_user_agent="curl/8.0")
    args = _curl_args("https://x/y", cfg.headers, cfg, "/tmp/b")
    assert args[args.index("-A") + 1] == "curl/8.0"
    assert not any(a.startswith("User-Agent:") for a in args)


def test_curl_argv_bounds_the_wait():
    # T-A3: --max-time is the whole hop budget (transport_hop_timeout_s); --connect-timeout
    # is capped so a stalled TCP handshake cannot eat the whole budget (min(5.0, hop));
    # --max-redirs replaces curl's implicit follow-everything behaviour.
    args = _curl_args("https://x/y", {}, Config(transport_hop_timeout_s=5), "/tmp/b")
    assert args[args.index("--max-time") + 1] == "5"
    assert args[args.index("--connect-timeout") + 1] == "5"  # below the 5s cap
    args = _curl_args("https://x/y", {}, Config(transport_hop_timeout_s=8), "/tmp/b")
    assert args[args.index("--max-time") + 1] == "8"
    assert args[args.index("--connect-timeout") + 1] == "5"  # capped at 5s, hop is 8s


def test_curl_argv_caps_redirects():
    # inherited httpx/curl default lets a redirect chain cost up to 21 requests per hop;
    # cfg.max_redirects must reach curl as --max-redirs (default 3).
    args = _curl_args("https://x/y", {}, Config(), "/tmp/b")
    assert args[args.index("--max-redirs") + 1] == "3"
    args = _curl_args("https://x/y", {}, Config(max_redirects=1), "/tmp/b")
    assert args[args.index("--max-redirs") + 1] == "1"


def test_curl_argv_terminates_options_before_the_url():
    """T-A5 hygiene: `--` must separate curl's flags from the target so a URL that starts
    with '-' can never be parsed as an option (argv-injection defense-in-depth). The URL
    stays last; `--proto-redir` is deliberately NOT added (curl >= 7.65 confines redirects
    to http(s) itself)."""
    args = _curl_args("https://x/y", {}, Config(), "/tmp/b")
    assert "--" in args
    assert args[-2] == "--" and args[-1] == "https://x/y"
    assert "--proto-redir" not in args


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
    # (httpx, not curl: curl runs with -L and would have followed it; only an unfollowed
    # httpx 3xx — or a future route — can surface here)
    first = FakeRoute("httpx", HttpResult(301, "", via="httpx"))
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


async def test_chain_failure_text_survives_a_nameless_route():
    """T-A4 §5: _walk must use getattr(link, "name", "?") like route_names does, so a route
    object without a .name still degrades cleanly. Without the getattr, the aggregate-failure
    text (`link.name`) raises AttributeError, escaping ChainedTransport as a crash instead of
    a TransportFailure the caller can map."""
    class _Nameless:
        async def fetch(self, url, params=None, headers=None, *, expect_json=False):
            raise TransportFailure("boom", status=0)

    chain = ChainedTransport([_Nameless()])
    with pytest.raises(TransportFailure) as ei:
        await chain.fetch("https://www.olx.ua/api/v1/offers", None, {})
    assert "?: boom" in str(ei.value)  # the "?" placeholder, not an AttributeError on .name


# --------------------------------------------------------------------------- #
# wiring: config -> service -> rest/html
# --------------------------------------------------------------------------- #

def test_build_transport_defaults_to_curl_then_httpx_then_jina(monkeypatch):
    monkeypatch.delenv("OLX_TRANSPORT_CHAIN", raising=False)
    t = build_transport(Config())
    assert isinstance(t, ChainedTransport) and t.route_names == ["curl", "httpx", "jina"]


def test_build_transport_honours_env_override(monkeypatch):
    # A single configured route is no longer special-cased into a bare link (that bare link
    # silently skipped before_route and chain_deadline_s — T-A4). build_transport now ALWAYS
    # returns a ChainedTransport; the behaviour we actually promise is the route set.
    monkeypatch.setenv("OLX_TRANSPORT_CHAIN", "httpx")
    t = build_transport(Config())
    assert isinstance(t, ChainedTransport) and t.route_names == ["httpx"]


async def test_single_route_chain_still_invokes_before_route():
    """The whole point of unifying single-route builds into ChainedTransport: the politeness
    hook must fire for a lone route too, not only between the hops of a multi-route chain.
    (test_chain_uses_the_rate_limiter_between_hops pins the multi-route case: hop 1 is the
    caller's; a single route has no later hop, so without this it was never throttled.)"""
    hops: list[int] = []

    async def before_route() -> None:
        hops.append(1)

    chain = ChainedTransport([FakeRoute("httpx", HttpResult(200, "{}"))],
                             before_route=before_route)
    res = await chain.fetch("https://www.olx.ua/api/v1/offers", None, {})
    assert res.status_code == 200
    assert hops == [1]  # the lone hop was rate-limited


def test_build_transport_rejects_unknown_route_with_olxerror(monkeypatch):
    """A typo in the chain must surface as OlxError (cli.py -> exit 3), never ValueError
    (which cli.main does not catch -> raw traceback)."""
    from olxscraper.backends.base import OlxError
    monkeypatch.delenv("OLX_TRANSPORT_CHAIN", raising=False)
    with pytest.raises(OlxError) as ei:
        build_transport(Config(transport_chain=("curl", "jinaa")))
    assert "unknown transport" in str(ei.value)
    assert "curl" in str(ei.value) and "httpx" in str(ei.value) and "jina" in str(ei.value)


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
    assert ei.value.status == 0  # same sentinel as every other route fault (rest.py -> OlxError)


async def test_curl_route_permission_error_is_a_route_failure(tmp_path):
    """curl_path exists but is not +x -> create_subprocess_exec raises PermissionError.
    Before T-A9 that escaped as a raw PermissionError (a BaseException-free OSError that
    cli.py / mcp_server do not catch). It must become TransportFailure(status=0)."""
    fake = tmp_path / "curl-noexec"
    fake.write_text("#!/bin/sh\nexit 0\n")
    fake.chmod(0o644)  # readable, deliberately NOT executable
    t = CurlTransport(Config(curl_path=str(fake)))
    with pytest.raises(TransportFailure) as ei:
        await t.fetch("https://www.olx.ua/api/v1/offers")
    assert ei.value.status == 0  # network-level failure -> rest.py maps to OlxError, not Blocked
    assert "Errno 13" in str(ei.value)  # the real EACCES diagnosis survives in the message


async def test_curl_permission_error_does_not_break_the_chain(tmp_path):
    """The curl route's fault must let ChainedTransport degrade to the next hop
    rather than tearing the whole chain down (identical failure mode to httpx)."""
    fake = tmp_path / "curl-noexec"
    fake.write_text("#!/bin/sh\nexit 0\n")
    fake.chmod(0o644)
    bad = CurlTransport(Config(curl_path=str(fake)))
    second = FakeRoute("httpx", HttpResult(200, '{"data": []}', via="httpx"))
    chain = ChainedTransport([bad, second])
    res = await chain.fetch("https://www.olx.ua/api/v1/offers")
    assert second.calls  # the chain got past the broken curl route
    assert res.via == "httpx" and res.status_code == 200


async def test_curl_tempdir_failure_is_a_route_failure(monkeypatch):
    """TemporaryDirectory() itself raising OSError (read-only / vanished $TMPDIR) must
    become TransportFailure(status=0), not a raw OSError escaping the chain."""
    def boom(*args, **kwargs):
        raise OSError(30, "Read-only file system")
    monkeypatch.setattr(tempfile, "TemporaryDirectory", boom)
    t = CurlTransport(Config())
    with pytest.raises(TransportFailure) as ei:
        await t.fetch("https://www.olx.ua/api/v1/offers")
    assert ei.value.status == 0
    assert "cannot create temp dir" in str(ei.value)


async def test_curl_tempdir_failure_does_not_break_the_chain(monkeypatch):
    """A temp-dir fault must let ChainedTransport degrade to the next hop."""
    def boom(*args, **kwargs):
        raise OSError(30, "Read-only file system")
    monkeypatch.setattr(tempfile, "TemporaryDirectory", boom)
    bad = CurlTransport(Config())
    second = FakeRoute("httpx", HttpResult(200, '{"data": []}', via="httpx"))
    chain = ChainedTransport([bad, second])
    res = await chain.fetch("https://www.olx.ua/api/v1/offers")
    assert second.calls and res.via == "httpx" and res.status_code == 200


@pytest.mark.skipif(shutil.which("curl") is None, reason="needs a system curl")
async def test_curl_body_read_failure_is_a_route_failure(local_server, monkeypatch):
    """curl runs and writes the body, but reading it raises OSError -> the route must
    report TransportFailure(status=0), not surface a raw OSError."""
    from olxscraper.backends import transport as transport_mod

    def boom(path):
        raise OSError(5, "I/O error")  # e.g. the body inode vanished between write and read
    monkeypatch.setattr(transport_mod, "_read_text", boom)
    base, _ = local_server
    t = CurlTransport(Config())
    with pytest.raises(TransportFailure) as ei:
        await t.fetch(f"{base}/ok")
    assert ei.value.status == 0
    assert "cannot read body" in str(ei.value)


@pytest.mark.skipif(shutil.which("curl") is None, reason="needs a system curl")
async def test_curl_body_read_failure_does_not_break_the_chain(local_server, monkeypatch):
    """A body-read fault must let ChainedTransport degrade to the next hop."""
    from olxscraper.backends import transport as transport_mod

    def boom(path):
        raise OSError(5, "I/O error")
    monkeypatch.setattr(transport_mod, "_read_text", boom)
    base, _ = local_server
    bad = CurlTransport(Config())
    second = FakeRoute("httpx", HttpResult(200, '{"data": []}', via="httpx"))
    chain = ChainedTransport([bad, second])
    res = await chain.fetch(f"{base}/ok")
    assert second.calls and res.via == "httpx" and res.status_code == 200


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
    assert res.status_code == 200 and res.json() == {"data": []}


async def test_httpx_redirect_loop_falls_through_to_next_route(local_server):
    """/loop 302s to itself: httpx raises TooManyRedirects, which is NOT a
    TransportError. It must become a route failure so the chain still reaches
    the next hop instead of losing the fallback on a raw httpx exception."""
    base, _ = local_server
    second = FakeRoute("jina", HttpResult(200, '{"data": []}', via="jina"))
    chain = ChainedTransport([HttpxTransport(Config()), second])
    try:
        res = await chain.fetch(f"{base}/loop")
    finally:
        await chain.aclose()
    assert second.calls  # the loop did not short-circuit the chain
    assert res.via == "jina" and res.status_code == 200


async def test_rest_client_redirect_loop_raises_olxerror_not_raw_httpx(local_server):
    """Through RestClient the redirect loop surfaces as OlxError (status=0 path),
    never as a raw httpx.TooManyRedirects that cli.py / mcp_server would miss."""
    base, _ = local_server
    cfg = Config(base_url=base, offers_path="/loop")
    route = HttpxTransport(Config())
    try:
        with pytest.raises(OlxError) as ei:
            await RestClient(cfg, transport=route, limiter=None).search(
                SearchFilters(query="x"), 5)
    finally:
        await route.aclose()
    assert not isinstance(ei.value, BlockedError)  # status=0 -> OlxError, not Blocked
    assert "httpx" in str(ei.value)  # our mapped message, not a bare httpx repr


async def test_html_chain_follows_a_redirect(local_server):
    """End to end: HtmlBackend.search() must reach the card page behind a 301, not
    hand BeautifulSoup an empty body — the exact 'found no cards' trap from the bug."""
    base, _ = local_server
    cfg = Config(base_url=base, curl_path="definitely-not-curl")
    chain = build_transport(cfg, names=html_routes(cfg))
    try:
        # search() requests {base}/uk/list/q-x/ which the local server 301s to /html
        ads = await HtmlBackend(cfg, transport=chain).search(SearchFilters(query="x"), 5)
    finally:
        await chain.aclose()
    assert len(ads) == 1 and ads[0].id == 1234567


async def test_rest_client_follows_a_redirect_to_json(local_server):
    """Public API: a REST route behind a 301 must return parsed ads, not raise the
    misleading 'non-JSON response' error. /apiredir -> 301 -> /apiok (one real offer)."""
    base, _ = local_server
    cfg = Config(base_url=base, offers_path="/apiredir")  # no config.py edits needed
    route = HttpxTransport(Config())
    try:
        ads = await RestClient(cfg, transport=route, limiter=None).search(
            SearchFilters(query="x"), 5)
    finally:
        await route.aclose()
    assert len(ads) == 1 and ads[0].id > 0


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


# --------------------------------------------------------------------------- #
# lifecycle: closed pools stay closed, cancelled curl dies (T-A2)
# --------------------------------------------------------------------------- #

async def test_httpx_aclose_twice_is_safe(local_server):
    """OlxService and both route chains may each call aclose() on the shared pool; the
    second (and third) call must be a silent no-op, not a double-close crash. This must
    actually exercise the _closed flag, not just the `if self._client is not None` guard
    (the old form was green even without _closed, because the first aclose already nulled
    _client). So: count real client.aclose() calls, assert _closed is latched True, and
    prove the route stays closed afterwards (a later fetch refuses instead of silently
    minting a brand-new owned pool nobody would ever close)."""
    base, _ = local_server
    route = HttpxTransport(Config())
    await route.fetch(f"{base}/ok")
    client = route._client
    assert client is not None
    closes: list[int] = []
    real_aclose = client.aclose

    async def spy_aclose():
        closes.append(1)
        await real_aclose()

    client.aclose = spy_aclose
    await route.aclose()
    assert len(closes) == 1 and route._closed is True and route._client is None
    await route.aclose()  # idempotent: no second client.aclose, no re-open
    assert len(closes) == 1
    assert route._closed is True and route._client is None
    # the closed state is latched by _closed, not merely by _client being None:
    with pytest.raises(TransportFailure):
        await route.fetch(f"{base}/ok")
    assert route._client is None


async def test_httpx_fetch_after_close_raises_and_never_reopens_the_pool(local_server):
    """The planner's repro: after aclose() cleared _client, the next fetch silently
    built a NEW owned pool that nobody would ever close. A closed route must refuse
    (TransportFailure status=0, chain-degradable) and leave _client None."""
    base, _ = local_server
    route = HttpxTransport(Config())
    await route.fetch(f"{base}/ok")
    await route.aclose()
    with pytest.raises(TransportFailure) as ei:
        await route.fetch(f"{base}/ok")
    assert ei.value.status == 0
    assert route._client is None  # no new owned pool created behind our back


async def test_chain_degrades_past_a_closed_httpx_route(local_server):
    """A closed route is just another failed route: the chain must move on to the
    next hop, not crash the caller."""
    base, _ = local_server
    dead = HttpxTransport(Config())
    await dead.fetch(f"{base}/ok")
    await dead.aclose()
    second = FakeRoute("jina", HttpResult(200, '{"data": []}', via="jina"))
    chain = ChainedTransport([dead, second])
    res = await chain.fetch(f"{base}/ok")
    assert res.via == "jina" and res.status_code == 200


@pytest.mark.skipif(sys.platform != "linux", reason="checks /proc")
@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
async def test_cancelled_curl_request_kills_the_subprocess(tmp_path):
    """A long-lived MCP server spawns one curl per request. If the request task is
    cancelled, the old code left the child alive until its --max-time expired.
    _run_curl must kill() the child on BaseException and re-raise the cancellation
    unchanged (CancelledError, not TransportFailure)."""
    pidfile = tmp_path / "pid"
    shim = tmp_path / "curl"  # stands in for curl: announces its pid, then sleeps
    shim.write_text(f"#!/bin/sh\necho $$ > {pidfile}\nsleep 3\n")
    shim.chmod(0o755)
    t = CurlTransport(Config(curl_path=str(shim)))
    task = asyncio.create_task(t.fetch("https://www.olx.ua/api/v1/offers"))
    while not pidfile.exists() and not task.done():
        await asyncio.sleep(0.02)
    assert pidfile.exists(), "shim never started"
    pid = int(pidfile.read_text().strip())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):  # cancellation must stay a cancellation
        await task
    # The child was killed, not orphaned: /proc/<pid> disappears once asyncio reaps
    # it — far before the shim's own `sleep 3` would have ended.
    deadline = time.monotonic() + 2.0
    while os.path.exists(f"/proc/{pid}"):
        if time.monotonic() > deadline:
            pytest.fail(f"cancelled curl (pid {pid}) is still alive")
        await asyncio.sleep(0.02)

    # The child is dead (its /proc entry is gone = asyncio's child watcher already reaped
    # it), but the SIGKILLed curl's subprocess transport is closed by that same watcher a
    # beat later. Yield to the loop so the transport is closed *inside* this test, before its
    # __del__ could emit a ResourceWarning under an unrelated test. (We deliberately do not
    # await proc.wait() inside _run_curl — it would swallow the re-raised CancelledError.)
    for _ in range(5):
        await asyncio.sleep(0.02)
    # Drop our last reference to the finished task and collect now, so the orphaned curl
    # transport's __del__ runs inside THIS test (where the filterwarnings mark applies),
    # not later under an unrelated test.
    del task
    gc.collect()
    for _ in range(5):
        await asyncio.sleep(0.02)


class SpyRoute:
    """Transport double that also implements aclose, so tests can see who closes what."""

    name = "spy"

    def __init__(self):
        self.closed = 0

    async def fetch(self, url, params=None, headers=None, *, expect_json=False):
        return HttpResult(200, '{"data": []}')

    async def aclose(self):
        self.closed += 1


async def test_rest_client_never_closes_injected_transport_or_client(monkeypatch):
    """OlxService owns the transport it injects into both backends (and the shared
    pool inside it); RestClient.aclose() must leave it alone — otherwise one backend
    would poison the other. Same rule for an injected httpx.AsyncClient."""
    injected = SpyRoute()
    await RestClient(Config(), transport=injected).aclose()
    assert injected.closed == 0

    import httpx
    client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"data": []})))
    try:
        rc = RestClient(Config(), client=client)
        await rc._get_json("https://www.olx.ua/api/v1/offers")
        await rc.aclose()
        assert not client.is_closed  # the client belongs to the caller
    finally:
        await client.aclose()


async def test_rest_client_closes_its_own_lazy_transport(monkeypatch):
    """RestClient(Config()) with no transport builds one for itself in _get_json —
    that one, and only that one, is its responsibility to close."""
    lazy = SpyRoute()
    monkeypatch.setattr("olxscraper.backends.transport.build_transport", lambda cfg, **kw: lazy)
    rc = RestClient(Config())
    await rc._get_json("https://www.olx.ua/api/v1/offers")
    assert rc._transport is lazy  # lazily created inside
    await rc.aclose()
    assert lazy.closed == 1


async def test_html_backend_closes_its_own_lazy_transport_not_the_injected_one(monkeypatch):
    injected = SpyRoute()
    await HtmlBackend(Config(), transport=injected).aclose()
    assert injected.closed == 0

    lazy = SpyRoute()
    monkeypatch.setattr("olxscraper.backends.transport.build_transport", lambda cfg, **kw: lazy)
    hb2 = HtmlBackend(Config())
    await hb2._get_html("https://www.olx.ua/uk/")  # triggers lazy creation
    assert hb2._transport is lazy
    await hb2.aclose()
    assert lazy.closed == 1


# --------------------------------------------------------------------------- #
# budgets: per-hop timeouts, redirect cap, chain deadline (T-A3)
# --------------------------------------------------------------------------- #

async def test_jina_route_runs_with_its_own_hop_timeout():
    """r.jina.ai is an external reader proxy (median latency ~8s), so it must not share
    the fast curl/httpx hop budget. JinaTransport re-derives the curl config with
    transport_hop_timeout_s := jina_hop_timeout_s and forwards the whole Config intact."""
    seen: list[dict] = []

    async def runner(url, headers, cfg):
        seen.append({"hop": cfg.transport_hop_timeout_s, "jina": cfg.jina_hop_timeout_s,
                     "chain": cfg.transport_chain, "headers": headers})
        return HttpResult(200, "Markdown Content:\n{}", via="curl")

    cfg = Config(transport_hop_timeout_s=8.0, jina_hop_timeout_s=18.0)
    res = await JinaTransport(cfg, runner=runner).fetch(
        "https://www.olx.ua/api/v1/offers", None, {}, expect_json=True)
    assert res.status_code == 200
    assert seen[0]["hop"] == 18.0  # jina sees the jina budget, not the fast one
    # dataclasses.replace on a frozen Config must keep everything else identical
    assert seen[0]["chain"] == cfg.transport_chain
    assert seen[0]["headers"] == cfg.headers


async def test_httpx_route_caps_redirect_hops(local_server):
    """/loop 302s to itself. With max_redirects the route gives up after that many hops
    instead of httpx's inherited default of 20 (up to 21 requests on ONE logical hop)."""
    base, seen = local_server
    route = HttpxTransport(Config(max_redirects=2))
    try:
        with pytest.raises(TransportFailure):  # TooManyRedirects -> route failure (status=0)
            await route.fetch(f"{base}/loop")
    finally:
        await route.aclose()
    # 1 initial request + at most max_redirects follow-ups -> NOT ~21
    assert 2 <= len(seen) <= 3


class SlowRoute:
    """A route that stalls. Records that its fetch was cancelled, so tests can prove
    wait_for tears it down (and, for curl, that the child dies) instead of waiting it out."""

    def __init__(self, name="slow", delay=30.0):
        self.name = name
        self.delay = delay
        self.cancelled = False
        self.calls = 0

    async def fetch(self, url, params=None, headers=None, *, expect_json=False):
        self.calls += 1
        try:
            await asyncio.sleep(self.delay)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return HttpResult(200, '{"data": []}')


async def test_chain_deadline_trips_on_a_stalled_route():
    """A slow route used to hold the whole chain open; now chain_deadline_s caps one pass
    through the routes and surfaces TransportFailure('... deadline ...'), returning well
    before the route itself would have finished."""
    slow = SlowRoute("curl", delay=30.0)
    chain = ChainedTransport([slow], cfg=Config(chain_deadline_s=0.3))
    t0 = time.monotonic()
    with pytest.raises(TransportFailure) as ei:
        await chain.fetch("https://www.olx.ua/api/v1/offers")
    dt = time.monotonic() - t0
    assert "deadline" in str(ei.value) and "0.3" in str(ei.value)
    assert dt < 0.3 + 1.5  # returns on the deadline, not after the 30s stall
    assert slow.cancelled  # the stalled route was cancelled, not left running


async def test_chain_deadline_reports_no_known_status_as_zero():
    """Nothing had answered yet when the deadline hit -> status=0, rest.py maps that to
    OlxError (not BlockedError), so the chain still degrades instead of falsely claiming
    OLX refused us."""
    slow = SlowRoute("curl", delay=30.0)
    chain = ChainedTransport([slow], cfg=Config(chain_deadline_s=0.3))
    with pytest.raises(TransportFailure) as ei:
        await chain.fetch("https://www.olx.ua/api/v1/offers")
    assert ei.value.status == 0


async def test_chain_deadline_keeps_last_known_status():
    """If curl was refused (429) and only the next hop stalls, the deadline failure must
    still carry the 429 so RetryTransport / the HTML fallback keep working off it."""
    chain = ChainedTransport([FakeRoute("curl", HttpResult(429, "")),
                              SlowRoute("httpx", delay=30.0)],
                             cfg=Config(chain_deadline_s=0.3))
    with pytest.raises(TransportFailure) as ei:
        await chain.fetch("https://www.olx.ua/api/v1/offers")
    assert ei.value.status == 429
    assert "429" in str(ei.value)


@pytest.mark.skipif(sys.platform != "linux", reason="checks /proc")
@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
async def test_cancelled_chain_request_kills_the_curl_child(tmp_path):
    """T-A2 killed a cancelled curl when fetched directly; the chain now wraps every pass
    in asyncio.wait_for. A cancellation of the whole chain.fetch must still reach the curl
    route's BaseException handler (child killed) and surface as CancelledError — the
    wait_for wrapper must not turn a cancellation into a TimeoutError/TransportFailure."""
    pidfile = tmp_path / "pid"
    shim = tmp_path / "curl"  # stands in for curl: announces its pid, then sleeps
    shim.write_text(f"#!/bin/sh\necho $$ > {pidfile}\nsleep 3\n")
    shim.chmod(0o755)
    chain = ChainedTransport([CurlTransport(Config(curl_path=str(shim)))],
                             cfg=Config(chain_deadline_s=30.0))  # generous: not a timeout
    task = asyncio.create_task(chain.fetch("https://www.olx.ua/api/v1/offers"))
    while not pidfile.exists() and not task.done():
        await asyncio.sleep(0.02)
    assert pidfile.exists(), "shim never started"
    pid = int(pidfile.read_text().strip())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):  # cancellation must stay a cancellation
        await task
    deadline = time.monotonic() + 2.0
    while os.path.exists(f"/proc/{pid}"):
        if time.monotonic() > deadline:
            pytest.fail(f"cancelled curl (pid {pid}) is still alive")
        await asyncio.sleep(0.02)

    # The child is dead (its /proc entry is gone = asyncio's child watcher already reaped
    # it), but the SIGKILLed curl's subprocess transport is closed by that same watcher a
    # beat later. Yield to the loop so the transport is closed *inside* this test, before its
    # __del__ could emit a ResourceWarning under an unrelated test. (We deliberately do not
    # await proc.wait() inside _run_curl — it would swallow the re-raised CancelledError.)
    for _ in range(5):
        await asyncio.sleep(0.02)
    # Drop our last reference to the finished task and collect now, so the orphaned curl
    # transport's __del__ runs inside THIS test (where the filterwarnings mark applies),
    # not later under an unrelated test.
    del task
    gc.collect()
    for _ in range(5):
        await asyncio.sleep(0.02)
