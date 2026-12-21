"""CLI lifecycle: OlxService is always aclose()d, exit codes stay unchanged (T-A2)."""
import os
import subprocess
import sys
from pathlib import Path

from olxscraper import cli
from olxscraper.backends.base import OlxError

SRC = Path(__file__).resolve().parents[1] / "src"


def install_fake_service(monkeypatch, outcome):
    """Replace cli.OlxService with a recorder: outcome is an awaitable result or an
    exception raised by svc.search(). Returns the mutable state counter."""
    state = {"created": 0, "closes": 0}

    class FakeService:
        def __init__(self, cfg=None, *, http_client=None, db_path=None):
            state["created"] += 1

        async def aclose(self):
            state["closes"] += 1

        async def search(self, filters, max_ads=None):
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

    monkeypatch.setattr(cli, "OlxService", FakeService)
    return state


# sync on purpose: cli.main() runs asyncio.run(), which cannot nest in a live loop
def test_cli_closes_service_on_success(monkeypatch, capsys):
    state = install_fake_service(monkeypatch, [])
    rc = cli.main(["search", "x", "--db", ":memory:"])
    assert rc == 0  # exit code preserved
    assert state["created"] == 1 and state["closes"] == 1


def test_cli_closes_service_when_olxerror_raises(monkeypatch, capsys):
    state = install_fake_service(monkeypatch, OlxError("boom"))
    rc = cli.main(["search", "x", "--db", ":memory:"])
    assert rc == 3  # OlxError -> 3, unchanged by the try/finally
    assert state["closes"] == 1  # the finally ran even on the error path
    assert "error: boom" in capsys.readouterr().err


def test_cli_closes_service_on_keyboard_interrupt(monkeypatch):
    state = install_fake_service(monkeypatch, KeyboardInterrupt())
    rc = cli.main(["search", "x", "--db", ":memory:"])
    assert rc == 130  # Ctrl+C -> 130, unchanged
    assert state["closes"] == 1


# --------------------------------------------------------------------------- #
# p.3 (T-A4): --transport override + a typo becomes exit 3, never a traceback
# --------------------------------------------------------------------------- #

def test_cli_transport_flag_unknown_name_exits_3_without_traceback(monkeypatch, capsys):
    # The REAL OlxService is constructed (no monkeypatching of it) — build_transport
    # validates the --transport override and raises OlxError, which cli.main turns into
    # exit 3. Construction does no HTTP, so this needs no network. setenv (rather than a
    # bare delenv) registers the key so monkeypatch restores it even though cli._run
    # mutates os.environ directly during the run.
    monkeypatch.setenv("OLX_TRANSPORT_CHAIN", "curl,httpx,jina")
    rc = cli.main(["search", "x", "--transport", "curl,jinaa", "--db", ":memory:"])
    err = capsys.readouterr().err
    assert rc == 3
    assert "error: unknown transport" in err
    assert "Traceback" not in err


def test_cli_transport_flag_overrides_env_and_builds_the_chain(monkeypatch):
    # --transport httpx must rewrite the chain for THIS command, beating the env value.
    # Subclassing keeps the real __init__ (so build_transport sees the override) but stubs
    # search -> zero network. The captured route proves the override landed.
    from olxscraper.service import OlxService as RealService

    captured: dict = {}

    class _NoNetService(RealService):
        async def search(self, filters, max_ads=None, *, use_cache=True):
            captured["route"] = self.rest._transport.route_names
            return []

    monkeypatch.setenv("OLX_TRANSPORT_CHAIN", "curl,httpx,jina")
    monkeypatch.setattr(cli, "OlxService", _NoNetService)
    rc = cli.main(["search", "x", "--transport", "httpx", "--db", ":memory:"])
    assert rc == 0
    assert captured["route"] == ["httpx"]  # env override applied (env said curl,httpx,jina)


# The real CLI in a child process with -W error::ResourceWarning: before T-A2 the
# httpx keep-alive pool created by OlxService was never closed, so its sockets
# died in gc and emitted ResourceWarning (which also lands on stderr and can
# corrupt `olx search --json | jq` consumers). Served by a local HTTP server —
# no OLX, no internet.
_CLI_GATE_RUNNER = '''
import gc, sys, threading
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b'{"data": []}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *args):
        pass

server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
base = "http://127.0.0.1:%d" % server.server_address[1]

from olxscraper import cli
from olxscraper.config import Config
# real OlxService, real shared HttpxTransport — only the endpoint is local
cli.OlxService = partial(cli.OlxService, Config(base_url=base, transport_chain=("httpx",)))
rc = cli.main(["search", "x", "--db", ":memory:", "--json"])
server.shutdown()
server.server_close()
gc.collect()  # with -W error::ResourceWarning a leaked pool reports right here
sys.exit(rc)
'''


def test_cli_run_leaves_no_resource_warning(tmp_path):
    runner = tmp_path / "cli_gate.py"
    runner.write_text(_CLI_GATE_RUNNER, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    proc = subprocess.run(
        [sys.executable, "-W", "error::ResourceWarning", str(runner)],
        capture_output=True, text=True, timeout=90, env=env, check=False)
    assert "[]" in proc.stdout  # the CLI really ran and served the answer
    assert "ResourceWarning" not in proc.stderr, proc.stderr
    assert proc.returncode == 0, proc.stderr
