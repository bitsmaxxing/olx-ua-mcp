import json
from pathlib import Path

import httpx
import pytest

FIXTURES = Path(__file__).parent / "fixtures"


def load(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture
def fixtures_dir():
    return FIXTURES


def make_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class FakeClock:
    def __init__(self, t: float = 0.0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


def make_sleep(clock: FakeClock):
    async def _sleep(dt: float) -> None:
        clock.advance(dt)
    return _sleep


class RecordingSleep:
    def __init__(self):
        self.calls: list[float] = []

    async def __call__(self, dt: float) -> None:
        self.calls.append(dt)


@pytest.fixture
def local_server():
    """A tiny local HTTP server, no OLX and no internet. Routes:

    * ``/ok``         -> 200 ``{"data": []}``
    * ``/redir``      -> 301 ``Location: /ok`` (bare redirect, empty body)
    * ``/loop``       -> 302 ``Location: /loop`` (redirect loop -> httpx TooManyRedirects)
    * ``/apiok``      -> 200 REST body with ONE real offer (from the fixture files)
    * ``/apiredir``   -> 301 ``Location: /apiok`` (the REST path behind a redirect)
    * ``/html``       -> 200 a listing page with one ``l-card``
    * ``/uk/list/...``-> 301 ``Location: /html`` (HtmlBackend.search's URL, redirected)
    * anything else   -> 403
    Records every User-Agent it received. ``/ok`` keeps its exact shape — four other
    tests depend on its empty-data JSON."""
    import json as _json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    seen: list[str] = []
    one_offer = _json.dumps({"data": load("rest_q_noutbuk.json")["data"][:1]}).encode()
    card_page = ('<div data-testid="l-card"><div data-testid="ad-card-title"><h6>t</h6></div>'
                 '<a data-testid="card-title-link" href="/d/uk/obyavlenie/x-ID1234567.html">x</a>'
                 '<p data-testid="ad-price">1 грн.</p></div>').encode()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.headers.get("User-Agent", ""))
            if self.path.startswith("/loop"):  # self-redirect: httpx raises TooManyRedirects
                self.send_response(302)
                self.send_header("Location", "/loop")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path.startswith("/redir"):  # bare 301 to /ok, like olx.ua without slash
                self.send_response(301)
                self.send_header("Location", "/ok")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path.startswith("/apiredir"):  # 301 into the one-offer REST body
                self.send_response(301)
                self.send_header("Location", "/apiok")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path.startswith("/uk/list/"):  # HtmlBackend.search's URL -> card page
                self.send_response(301)
                self.send_header("Location", "/html")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path.startswith("/apiok"):
                body, status, ctype = one_offer, 200, "application/json"
            elif self.path.startswith("/html"):
                body, status, ctype = card_page, 200, "text/html; charset=utf-8"
            elif self.path.startswith("/ok"):
                body, status, ctype = b'{"data": []}', 200, "application/json"
            else:
                body, status, ctype = b"Request blocked", 403, "application/json"
            self.send_response(status)
            self.send_header("Content-Type", ctype)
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
