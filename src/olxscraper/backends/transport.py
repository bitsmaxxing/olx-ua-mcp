"""HTTP transports with an ordered fallback chain.

Why this module exists
----------------------
OLX.ua sits behind a bot filter that checks whether the client *looks consistent*:
the TLS/ALPN stack and the User-Agent have to belong to the same program. Verified
2026-12 from a datacenter host, same URL, same IP:

* ``httpx``, ``urllib``, ``requests`` -> **403** ``Request blocked`` (919 B) with
  every header combination tried, even with ``http2=True``;
* system ``curl`` (HTTP/2 by default) -> **200**;
* ``curl --http1.1`` -> **403**, so the subprocess call must keep curl's default ALPN;
* ``curl -A 'Mozilla/5.0 … Chrome/125'`` -> **403 on ``/api/v1/offers/<id>``** while the
  same call with curl's own UA returns **200**. The search endpoint tolerates the
  mismatch, the detail endpoint does not — so the curl route must not wear a browser UA.

Consequences for the client: plain ``httpx`` hits 403 on the very first request,
``OlxService`` then silently falls back to the HTML parser and returns degraded ads
(``id=0``, no numeric price, date glued to the city name, watch dedup broken). So the
primary route is a ``curl`` subprocess with curl's own UA; ``httpx`` stays as the second
route (it is the right choice on a residential IP and keeps the library working where no
curl binary exists), and the r.jina.ai reader proxy is the last resort when OLX
rate-limits *this* IP — it answers from its own egress IP, at the cost of sending the
URL to a third party. ``expect_json=True`` makes a route validate the body, so an
interstitial page counts as a failure and the chain moves on instead of returning junk.

The chain order is set by ``Config.transport_chain`` (env
``OLX_TRANSPORT_CHAIN=curl,httpx,jina``).
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import tempfile
from dataclasses import dataclass, replace
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlencode

from ..config import Config
from .base import OlxError

FAILURE_STATUSES = (401, 403, 429)
JINA_MARKER = "Markdown Content:"


class TransportFailure(Exception):
    """A route could not deliver a usable response. ``status`` is the HTTP
    status that killed it (403/429 = OLX refused, 0 = network/parse)."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def _is_route_failure(status: int) -> bool:
    """Statuses that mean a route did *not* deliver a usable answer, so the chain
    should move to the next hop: a bare 3xx (a redirect the route did not follow —
    curl runs with ``-L`` and httpx with ``follow_redirects``, so neither should
    surface one, but if one arrives the page behind it was never fetched), the
    refusal codes (401/403/429) and any 5xx. Other 4xx — notably 404 — are real
    answers and are NOT a route failure."""
    return 300 <= status < 400 or status in FAILURE_STATUSES or status >= 500


@dataclass
class HttpResult:
    status_code: int
    text: str
    via: str = ""

    def json(self) -> Any:
        return json.loads(self.text)


@runtime_checkable
class Transport(Protocol):
    name: str

    async def fetch(self, url: str, params: dict | None = None,
                    headers: dict | None = None, *,
                    expect_json: bool = False) -> HttpResult: ...


def _full_url(url: str, params: dict | None) -> str:
    if not params:
        return url
    sep = "&" if "?" in url else "?"
    return url + sep + urlencode(params)


# --------------------------------------------------------------------------- #
# curl (primary)
# --------------------------------------------------------------------------- #

def _read_text(path: str) -> str:
    with open(path, encoding="utf-8", errors="replace") as fh:
        return fh.read()


def _curl_args(url: str, headers: dict, cfg, body_path: str) -> list[str]:
    """curl argv for one request (no shell — passed to ``exec``, not to ``sh -c``).

    ``-A`` is deliberately absent: OLX 403s a browser User-Agent coming off curl's TLS
    stack on ``/api/v1/offers/<id>`` (200 with curl's own UA). Only the API headers are
    forwarded. Likewise no ``--http1.1`` — that ALPN gets 403 everywhere.

    Budgets (T-A3): ``--max-time`` is the per-hop budget; ``--connect-timeout`` is capped
    at 5s so a stalled TCP handshake can't eat the whole hop; ``--max-redirs`` replaces
    curl's default of following redirects without limit.
    """
    hop = cfg.transport_hop_timeout_s
    args = [
        cfg.curl_path, "-sS", "--compressed", "-L",
        "--connect-timeout", f"{min(5.0, hop):g}",
        "--max-time", f"{hop:g}",
        "--max-redirs", f"{cfg.max_redirects:g}",
        "-o", body_path, "-w", "%{http_code}",
    ]
    if cfg.curl_user_agent:
        args += ["-A", cfg.curl_user_agent]
    for key, value in headers.items():
        if key.lower() == "user-agent":
            continue  # curl's own UA unless curl_user_agent says otherwise
        args += ["-H", f"{key}: {value}"]
    # `--` is curl's option terminator: everything after it is a URL, never a flag. A
    # target URL that begins with "-" (e.g. a crafted `?x=-o/etc/passwd` host that resolves
    # to "-foo") would otherwise be parsed as an option — defense-in-depth against argv
    # injection through the URL. Deliberately NO `--proto-redir`: curl >= 7.65 already
    # confines redirects to http(s) by default, so pinning it is dead weight on our floor.
    args += ["--", url]
    return args


async def _run_curl(url: str, headers: dict, cfg) -> HttpResult:
    """Run curl once and turn *any* route-level fault into ``TransportFailure(status=0)``.

    ``status=0`` is what ``rest.py`` maps to ``OlxError`` (not ``BlockedError``) and what
    makes ``ChainedTransport`` move to the next route. Only ``FileNotFoundError`` keeps
    its own message (``curl not found: ...``). Every other failure to *run* the route —
    ``PermissionError`` (curl_path exists but is not +x), other ``OSError`` from fork/exec
    (e.g. EAGAIN when the process table is full on a long-lived MCP server that spawns one
    subprocess per request), a failing ``TemporaryDirectory`` (read-only / vanished
    ``$TMPDIR``) and an ``OSError`` while reading the body — is the same class of hole as
    the httpx ``TooManyRedirects`` one: the chain must degrade, not crash the caller with a
    raw traceback that ``cli.py`` / ``mcp_server`` never catch. ``asyncio.CancelledError``
    is a ``BaseException``: it is passed straight back to the canceller (only after the
    child curl is killed, see below); ``status == 0`` semantics are unchanged."""
    try:
        tmp = tempfile.TemporaryDirectory(prefix="olx-curl-")
    except OSError as exc:  # $TMPDIR read-only or vanished: cannot even stage the body
        raise TransportFailure(f"curl: cannot create temp dir: {exc}", status=0) from exc
    try:
        body_path = os.path.join(tmp.name, "body")
        args = _curl_args(url, headers, cfg, body_path)
        try:
            proc = await asyncio.create_subprocess_exec(
                *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        except FileNotFoundError as exc:
            raise TransportFailure(f"curl not found: {cfg.curl_path}", status=0) from exc
        except OSError as exc:  # PermissionError (no +x), fork/exec EAGAIN, ...
            raise TransportFailure(f"curl failed to start: {exc}", status=0) from exc
        try:
            out, err = await proc.communicate()
        except BaseException:
            # A long-lived MCP server spawns one curl per request; when the request
            # task is cancelled, asyncio only cancels the *await* and leaves the
            # child running until its --max-time expires. Kill it, then re-raise —
            # deliberately NOT folded into TransportFailure: asyncio.CancelledError
            # is a BaseException and must stay a cancellation.
            with contextlib.suppress(ProcessLookupError):  # child died in the meantime
                proc.kill()
            raise
        code_text = (out or b"").decode("utf-8", "replace").strip()
        try:
            status = int(code_text or "0")
        except ValueError:
            status = 0
        text = ""
        if os.path.exists(body_path):
            try:
                text = await asyncio.to_thread(_read_text, body_path)
            except OSError as exc:  # body vanished / unreadable between write and read
                raise TransportFailure(f"curl: cannot read body: {exc}", status=0) from exc
        if status == 0:
            detail = (err or b"").decode("utf-8", "replace").strip()[:200]
            raise TransportFailure(f"curl failed: {detail or 'no response'}", status=0)
        return HttpResult(status, text, via="curl")
    finally:
        try:
            tmp.cleanup()
        except OSError:
            # cleanup() itself can raise OSError (e.g. permissions on the dir contents);
            # a failure to delete a throwaway directory must not mask the route error above.
            pass


class CurlTransport:
    """Shell out to system curl (curl's own UA, HTTP/2 by default). ``runner`` is
    injectable for offline tests."""

    name = "curl"

    def __init__(self, cfg, runner=None):
        self.cfg = cfg
        self._runner = runner or _run_curl

    async def fetch(self, url: str, params: dict | None = None,
                    headers: dict | None = None, *,
                    expect_json: bool = False) -> HttpResult:
        res = await self._runner(_full_url(url, params), headers or self.cfg.headers, self.cfg)
        if expect_json and res.status_code == 200:
            _require_json(res, self.name)
        return res


# --------------------------------------------------------------------------- #
# r.jina.ai reader proxy (last resort: different egress IP, third-party hop)
# --------------------------------------------------------------------------- #

def extract_jina_json(text: str) -> Any | None:
    """r.jina.ai wraps JSON bodies as ``Markdown Content:\\n{...}``."""
    body = text
    idx = text.find(JINA_MARKER)
    if idx >= 0:
        body = text[idx + len(JINA_MARKER):].lstrip()
    else:
        body = text.lstrip()
    if body[:1] in "{[":
        try:
            return json.loads(body)
        except ValueError:
            pass
    decoder = json.JSONDecoder()
    attempts = 0
    for pos, ch in enumerate(body[:20000]):
        if ch not in "{[":
            continue
        attempts += 1
        try:
            return decoder.raw_decode(body[pos:])[0]
        except ValueError:
            if attempts >= 20:
                break
    return None


class JinaTransport:
    """GET <jina_base>/<target url> — the reader proxy fetches the page from its
    own IP and returns markdown (HTML targets) or the raw JSON body (API)."""

    name = "jina"

    def __init__(self, cfg, runner=None):
        self.cfg = cfg
        self._runner = runner or _run_curl

    async def fetch(self, url: str, params: dict | None = None,
                    headers: dict | None = None, *,
                    expect_json: bool = False) -> HttpResult:
        target = f"{self.cfg.jina_base.rstrip('/')}/{_full_url(url, params)}"
        # r.jina.ai is an external reader proxy, not OLX — give curl the dedicated jina hop
        # budget. dataclasses.replace keeps transport_chain/headers/... identical otherwise.
        jina_cfg = replace(self.cfg, transport_hop_timeout_s=self.cfg.jina_hop_timeout_s)
        # the proxy fetches with its own client; only the API headers are forwarded
        res = await self._runner(target, headers or self.cfg.headers, jina_cfg)
        if res.status_code != 200:
            raise TransportFailure(f"jina: HTTP {res.status_code}", status=res.status_code)
        if expect_json:
            data = extract_jina_json(res.text)
            if data is None:
                raise TransportFailure("jina: response is not JSON", status=0)
            # re-serialise so callers parse one shape regardless of the route
            return HttpResult(200, json.dumps(data, ensure_ascii=False), via="jina")
        return HttpResult(200, res.text, via="jina")


# --------------------------------------------------------------------------- #
# plain httpx (residential IPs, and hosts with no curl binary)
# --------------------------------------------------------------------------- #

class HttpxTransport:
    """One lazily created ``httpx.AsyncClient`` per route instance — connection reuse,
    like the client ``RestClient`` used to hold itself."""

    name = "httpx"

    def __init__(self, cfg, client=None):
        self.cfg = cfg
        self._client = client
        self._owns_client = False
        self._closed = False

    async def _client_or_new(self):
        if self._client is None:
            import httpx
            # follow_redirects=True: OLX answers trailing-slash-less listing URLs (e.g.
            # /uk/list/q-noutbuk) with a bare 301 and an empty body; without it httpx
            # hands that stub back and the caller reads an empty page.
            # max_redirects caps the hop: httpx's default of 20 let a redirect loop cost
            # up to 21 requests on ONE route (see Config.max_redirects, T-A3).
            self._client = httpx.AsyncClient(
                timeout=self.cfg.transport_hop_timeout_s, follow_redirects=True,
                max_redirects=self.cfg.max_redirects)
            self._owns_client = True
        return self._client

    async def aclose(self) -> None:
        """Close the owned pool. Idempotent: OlxService owns the shared route, but
        every ChainedTransport wrapping it also aclose()s its links, so one route
        legitimately gets closed several times. A closed route stays closed —
        fetch() refuses instead of minting a new pool nobody would ever close."""
        if self._closed:
            return
        self._closed = True
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None
            self._owns_client = False

    async def fetch(self, url: str, params: dict | None = None,
                    headers: dict | None = None, *,
                    expect_json: bool = False) -> HttpResult:
        if self._closed:
            # status=0 like any network fault: RestClient maps it to OlxError and
            # ChainedTransport degrades past this link — but the point of refusing
            # (not reopening) is that a closed service cannot resurrect its pool.
            raise TransportFailure("httpx: transport is closed", status=0)
        import httpx
        client = await self._client_or_new()
        try:
            resp = await client.get(url, params=params, headers=headers or self.cfg.headers)
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            # With follow_redirects on, a redirect loop (captive portal / bad Location)
            # makes httpx raise TooManyRedirects (MRO RequestError -> HTTPError, not
            # TransportError); catching only TransportError would let it escape the
            # chain — losing the jina fallback and surfacing a raw httpx traceback in
            # cli.py / mcp_server. httpx.HTTPError is the common base of every request
            # and transport error; InvalidURL is a plain Exception, so it is named too.
            # status=0 like any network failure, so rest.py maps it to OlxError (not
            # BlockedError) and ChainedTransport moves on to the next route.
            raise TransportFailure(f"httpx: {exc}", status=0) from exc
        res = HttpResult(resp.status_code, resp.text, via="httpx")
        if expect_json and res.status_code == 200:
            _require_json(res, self.name)
        return res


def _require_json(res: HttpResult, route: str) -> None:
    try:
        json.loads(res.text)
    except ValueError as exc:
        raise TransportFailure(f"{route}: response is not JSON", status=0) from exc


# --------------------------------------------------------------------------- #
# chain
# --------------------------------------------------------------------------- #

class ChainedTransport:
    """Try routes in order; move on when a route is refused (401/403/429), stalls on
    a redirect it did not follow (3xx), or errors out (5xx, network, non-JSON body).
    404 and other 4xx are real answers and are returned as-is.

    ``before_route`` (e.g. ``RateLimiter.acquire``) is awaited before every hop
    after the first: one logical call may become N requests to OLX, and the
    politeness budget has to pay for each of them."""

    name = "chain"

    def __init__(self, links: list[Transport], before_route=None, cfg=None):
        self.links = list(links)
        self._before_route = before_route
        # cfg is only needed for chain_deadline_s. OlxService/build_transport pass their
        # own; a chain built without one (a handful of unit tests) falls back to the
        # Config default of 18s, which is generous for the in-memory stubs they drive.
        self.cfg = cfg if cfg is not None else Config()

    async def _next_hop(self) -> None:
        if self._before_route is not None:
            await self._before_route()

    async def fetch(self, url: str, params: dict | None = None,
                    headers: dict | None = None, *,
                    expect_json: bool = False) -> HttpResult:
        # One walk through the route chain is capped by chain_deadline_s. The walk reports
        # its progress through `seen`/`status` so that when wait_for cancels it we can still
        # name the routes that already failed and the last HTTP status we saw.
        #
        # asyncio.wait_for raises asyncio.TimeoutError — which on Python 3.11+ is a subclass
        # of OSError (it is NOT on 3.10). We convert it HERE, at the wrapper, into our own
        # TransportFailure so the timeout never reaches the `except OSError` handlers inside
        # the curl route or in rest.py; that is what keeps the chain's behaviour identical on
        # every interpreter in the CI matrix (see tests/test_budgets.py). asyncio.CancelledError
        # is a BaseException and is deliberately NOT caught here: it propagates so a cancelled
        # curl child still reaches _run_curl's kill-on-cancel path (T-A2).
        seen: list[str] = []
        status: list[int | None] = [None]
        try:
            return await asyncio.wait_for(
                self._walk(url, params, headers, seen, status, expect_json=expect_json),
                self.cfg.chain_deadline_s,
            )
        except asyncio.TimeoutError as exc:
            detail = "; ".join(seen) if seen else "no route reported yet"
            raise TransportFailure(
                f"chain: deadline {self.cfg.chain_deadline_s:g}s exceeded: {detail}",
                status=status[0] or 0,
            ) from exc

    async def _walk(self, url: str, params: dict | None, headers: dict | None,
                    seen: list[str], status: list[int | None], *,
                    expect_json: bool) -> HttpResult:
        # A lone route has no "next hop", so a chain built for one route would never call
        # before_route at all — silently escaping the politeness budget when the operator
        # pins OLX_TRANSPORT_CHAIN to a single name. Treat the single hop as a hop to pay
        # for too; for the multi-route case hop 1 stays the caller's (RestClient.acquire)
        # exactly as test_chain_uses_the_rate_limiter_between_hops pins.
        lone_route = len(self.links) == 1
        for index, link in enumerate(self.links):
            if index or lone_route:
                await self._next_hop()
            # route_names already tolerates a nameless link with getattr(..., "?"); the
            # aggregate-failure text must not be the one place a missing .name crashes.
            name = getattr(link, "name", "?")
            try:
                res = await link.fetch(url, params, headers, expect_json=expect_json)
            except TransportFailure as exc:
                seen.append(f"{name}: {exc}")
                status[0] = exc.status
                continue
            if _is_route_failure(res.status_code):
                seen.append(f"{name}: HTTP {res.status_code}")
                status[0] = res.status_code
                continue
            return res
        if not seen:
            seen.append("no transports configured")
        # every route's verdict in one line: "all routes failed: curl: HTTP 403; jina: ..."
        raise TransportFailure("all routes failed: " + "; ".join(seen), status=status[0])

    async def aclose(self) -> None:
        """aclose() every link that supports it. Links may be shared between chains
        (one httpx pool serves both rest and html), so closes overlap — that is safe
        because HttpxTransport.aclose() is idempotent and a closed route stays closed."""
        for link in self.links:
            close = getattr(link, "aclose", None)
            if close is not None:
                await close()

    @property
    def route_names(self) -> list[str]:
        return [getattr(link, "name", "?") for link in self.links]


def build_transport(cfg, names: tuple[str, ...] | list[str] | None = None,
                    before_route=None, http_route=None) -> Transport:
    """Instantiate the configured routes into a :class:`ChainedTransport`.

    ``names`` overrides ``cfg.transport_chain`` (the HTML backend drops ``jina``: the
    proxy returns markdown, which the BeautifulSoup scrapers cannot read).
    ``before_route`` rate-limits every hop the chain walks, ``http_route`` shares one
    httpx connection pool between two chains.

    The result is ALWAYS a ``ChainedTransport``, even for a single configured route.
    Returning a bare link (the pre-T-A4 special case) was itself the footgun: a lone
    route silently carried neither ``before_route`` nor ``chain_deadline_s``, so
    ``OLX_TRANSPORT_CHAIN=httpx`` bypassed the politeness budget and the per-call cap.
    An unrecognised route name raises :class:`OlxError` (not ``ValueError``) so ``cli``
    turns a typo in ``OLX_TRANSPORT_CHAIN`` / ``--transport`` into exit 3, not a traceback.
    """
    order = list(names if names is not None else cfg.transport_chain)
    links: list[Transport] = []
    for name in order:
        key = name.strip().lower()
        if not key:
            continue
        if key == "curl":
            links.append(CurlTransport(cfg))
        elif key == "jina":
            links.append(JinaTransport(cfg))
        elif key == "httpx":
            links.append(http_route if http_route is not None else HttpxTransport(cfg))
        else:
            raise OlxError(
                f"unknown transport {name!r} — valid routes are curl, httpx, jina "
                "(set OLX_TRANSPORT_CHAIN=curl,httpx,jina or pass --transport)")
    if not links:
        links.append(http_route if http_route is not None else HttpxTransport(cfg))
    return ChainedTransport(links, before_route=before_route, cfg=cfg)
