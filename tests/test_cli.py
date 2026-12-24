"""CLI lifecycle: OlxService is always aclose()d, and exit codes stay unchanged."""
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
# the --transport override: a typo becomes exit 3, never a traceback
# --------------------------------------------------------------------------- #

def test_cli_transport_flag_unknown_name_exits_3_without_traceback(monkeypatch, capsys):
    # Real OlxService: build_transport validates the name and raises, cli.main turns it into exit 3
    # (construction does no HTTP). A valid OLX_TRANSPORT_CHAIN is set so the failure is the bad
    # --transport name, not the env.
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


# the --transport override must NOT leak into a later run in the same process
def test_cli_transport_flag_does_not_leak_into_next_call(monkeypatch):
    """--transport must not mutate the environment: a second cli.main() with NO flag must fall back
    to the default chain, not inherit the first call's. olxscraper is importable, so an env write
    would span the whole process (a one-shot console run would hide it)."""
    from olxscraper.service import OlxService as RealService

    chains: list[list[str]] = []

    class _CaptureService(RealService):
        # real __init__ (so build_transport really runs on the passed cfg), search stubbed
        # -> zero network; each construction records the chain it actually wired.
        def __init__(self, cfg=None, *, http_client=None, db_path=None):
            super().__init__(cfg, http_client=http_client, db_path=db_path)
            chains.append(self.rest._transport.route_names)

        async def search(self, filters, max_ads=None, *, use_cache=True):
            return []

    monkeypatch.delenv("OLX_TRANSPORT_CHAIN", raising=False)
    monkeypatch.setattr(cli, "OlxService", _CaptureService)

    # 1st run: explicit override -> curl,httpx
    assert cli.main(["search", "x", "--transport", "curl,httpx", "--db", ":memory:"]) == 0
    # 2nd run: NO flag -> must fall back to the DEFAULT chain, not inherit call #1
    assert cli.main(["search", "x", "--db", ":memory:"]) == 0

    assert chains == [["curl", "httpx"], ["curl", "httpx", "jina"]]


# The real CLI in a child process under -W error::ResourceWarning, served by a local HTTP server
# (no OLX, no internet): an unclosed httpx/sqlite resource would print a ResourceWarning and fail.
_CLI_GATE_RUNNER = '''
import gc, sys, threading
from dataclasses import replace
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
# real OlxService, only the endpoint is local. cli._run always passes a positional Config now, so
# force base_url/chain onto whatever it hands us (keeping its other knobs, e.g. call_deadline_s=None).
_RealService = cli.OlxService
def _local_service(cfg=None, *, http_client=None, db_path=None):
    forced = replace(cfg or Config(), base_url=base, transport_chain=("httpx",))
    return _RealService(forced, http_client=http_client, db_path=db_path)
cli.OlxService = _local_service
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


# the CLI must build its service with call_deadline_s=None (no MCP-style client-abort cap)
def test_cli_builds_the_service_without_a_call_cap(monkeypatch):
    """`olx …` has no ~60s client that aborts an unresponsive tool, so unlike MCP it must not
    impose a call deadline on the user. _run hands OlxService a Config with call_deadline_s=None.
    Capture that Config (real __init__ keeps it a genuine service; search stubbed -> no network)
    and assert the cap is off with AND without --transport, since both branches are unified."""
    from olxscraper.service import OlxService as RealService

    caps: list = []

    class _NoCapService(RealService):
        def __init__(self, cfg=None, *, http_client=None, db_path=None):
            caps.append(cfg.call_deadline_s if cfg is not None else "NO-CFG")
            super().__init__(cfg, http_client=http_client, db_path=db_path)

        async def search(self, filters, max_ads=None, *, use_cache=True):
            return []

    monkeypatch.delenv("OLX_TRANSPORT_CHAIN", raising=False)
    monkeypatch.setattr(cli, "OlxService", _NoCapService)

    assert cli.main(["search", "x", "--db", ":memory:"]) == 0
    assert cli.main(["search", "x", "--transport", "httpx", "--db", ":memory:"]) == 0
    assert caps == [None, None], "CLI must pass call_deadline_s=None, with and without --transport"
