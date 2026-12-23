# olx-ua-mcp

[![PyPI](https://img.shields.io/pypi/v/olx-ua-mcp)](https://pypi.org/project/olx-ua-mcp/)
[![Python](https://img.shields.io/pypi/pyversions/olx-ua-mcp)](https://pypi.org/project/olx-ua-mcp/)
[![CI](https://img.shields.io/github/actions/workflow/status/maxkondor/olx-ua-mcp/ci.yml?label=CI)](https://github.com/maxkondor/olx-ua-mcp/actions)

OLX.ua offers client for your AI agent: **MCP server**, **CLI** and **Python library**.

MCP tools: `olx_categories` · `olx_search` · `olx_ad` · `olx_watch_add` · `olx_watch_check` ·
`olx_watch_list` — the `olx_` prefix is the published v1.1.0 contract, so in clients the tools
read as `mcp__olx__olx_search`.
Primary backend is OLX's internal mobile REST API — one request per page of 40 ads, so a search of
up to 40 ads costs one call (the hard cap is 100). The HTML parser is the resilience fallback and
it is weaker by construction: a fallback card has no numeric ad id, though both a card's and a
fallback detail's `price` carry a numeric `value` alongside the display `label` (see *Status / limitations*).
**No seller phones are ever fetched.**

## Quick start: add to your AI agent

No install step — the client runs the server on demand with
[uv](https://docs.astral.sh/uv/): `uvx olx-ua-mcp` (first run downloads it, then it is cached).
Pick your agent:

<details open>
<summary><b>Claude Code</b></summary>

One command, user-wide:

```shell
claude mcp add --scope user olx -- uvx olx-ua-mcp
```

Or per-project — `.mcp.json` in the repo root (gets shared with teammates):

```json
{ "mcpServers": { "olx": { "command": "uvx", "args": ["olx-ua-mcp"] } } }
```

Verify with `claude mcp list`, remove with `claude mcp remove olx`.
</details>

<details>
<summary><b>Claude Desktop</b></summary>

`claude_desktop_config.json`:

```json
{ "mcpServers": { "olx": { "command": "uvx", "args": ["olx-ua-mcp"] } } }
```

Restart the app to pick it up.
</details>

<details>
<summary><b>OpenCode</b></summary>

`~/.config/opencode/opencode.json`:

```json
{
  "mcp": {
    "olx": {
      "type": "local",
      "command": ["uvx", "olx-ua-mcp"],
      "enabled": true
    }
  }
}
```
</details>

<details>
<summary><b>Hermes Agent</b> (Nous Research)</summary>

`~/.hermes/config.yaml`, top-level `mcp_servers` key (YAML, `command` is a string, `args` a list):

```yaml
mcp_servers:
  olx:
    command: "uvx"
    args: ["olx-ua-mcp"]
    enabled: true
    tools:
      include: [olx_categories, olx_search, olx_ad, olx_watch_add, olx_watch_check, olx_watch_list]
```

Or add it from the shell (`--args` must come last), then pick the tools interactively:

```shell
hermes mcp add olx --command uvx --args olx-ua-mcp
```

After editing `config.yaml` by hand, run `/reload mcp` inside a live Hermes session (or restart `hermes chat`) to register the server.
</details>

Then just ask your agent:

> *Find LCD monitors under 5000 грн in Kyiv, newest first.*
> *Add a watch for "rtx 3060" in Lviv and tell me when something new appears.*

Watch dedup is persistent: `olx_watch_check` returns only never-seen ads (local SQLite,
`~/.local/share/olx-mcp/`).

## Use it as a CLI

```shell
uv tool install olx-ua-mcp      # or: pipx install olx-ua-mcp

olx search "монітор LCD" --limit 10 --json
olx ad 941340660
olx watch add gpu --query "rtx 3060" --city-id 268
olx watch check gpu             # only never-seen ads
```

The library reads exactly three environment variables, all of them when a `Config` object is built:

| Var | Effect |
|---|---|
| `OLX_TRANSPORT_CHAIN` | route order, e.g. `curl,httpx` (see *How requests are made*) |
| `OLX_API_VERSION` | the `Version:` request header (default `v1.21`) |
| `OLX_CURL_USER_AGENT` | let the curl route send `-A …`; unset means curl's own UA (see *How requests are made* for why that matters) |

## Breaking changes in 2.0.0

### MCP tool names: unchanged from 1.1.0

The MCP tool names did **not** change in 2.0.0 relative to 1.1.0 — they are still
`olx_categories` · `olx_search` · `olx_ad` · `olx_watch_add` · `olx_watch_check` ·
`olx_watch_list` — so no allowlist or `tools.include` edits are needed. (An unreleased branch
briefly stripped the `olx_` prefix, but that rename was never published and has been reverted
because it would have broken pinned allowlists; see `docs/PLAN.md`, Phase 10.)

### `Config.timeout_s` is removed

One knob used to mean "one hop", "one chain pass" and "one logical call" at the same time.
It is now five budgets plus a redirect cap:

| Knob | Default | Bounds |
|---|---|---|
| `transport_hop_timeout_s` | 5.0 | one request to OLX on one route — curl `--max-time`, the httpx client |
| `jina_hop_timeout_s` | 12.0 | one request to `r.jina.ai` (separate third-party hop, documented median ~7.9 s) |
| `chain_deadline_s` | 22.0 | one walk through the whole route chain |
| `rest_phase_s` | 30.0 | both REST attempts + their backoff, together |
| `call_deadline_s` | 45.0 | the entire logical call — the number an MCP client waits on |
| `max_redirects` | 3 | redirects followed inside one hop (httpx defaulted to 20, curl followed without limit) |

Two invariants hold those numbers together, and both are asserted in `tests/test_budgets.py`:

- `chain_deadline_s >= 2*transport_hop_timeout_s + jina_hop_timeout_s` — otherwise a slow
  first hop starves a later route before it ever gets its own hop budget;
- `call_deadline_s - rest_phase_s >= 2*transport_hop_timeout_s` — any reserve the code
  advertises (here: the HTML fallback, 45 − 30 = 15 s) must have a real chance to run,
  or it is dead code.

**Do not raise `transport_hop_timeout_s` on its own — that breaks both invariants.** A slow
hop is supposed to degrade to the next route, not to demand a bigger timeout; real OLX
failures are fast (a 403 lands in ~1 s, the API answers in ~0.9 s).

Apart from the route chain (`OLX_TRANSPORT_CHAIN` / `--transport`), `OLX_API_VERSION` and
`OLX_CURL_USER_AGENT`, nothing here is reachable from outside code: no budget has an env var, and
neither `olx` nor `olx-ua-mcp` takes config arguments — a `uvx`/pip install runs with exactly the
numbers in the table. Retuning them (or `curl_path`) means using the library and passing your own
`Config`.

### `RetryTransport` makes 2 attempts, not 4

`OlxService` builds `RetryTransport(max_attempts=2)` instead of the library default of 4, so
one logical call is at most **8 requests** to OLX (2 attempts × 3 REST routes + 2 HTML
fallback routes) where the same scenario measured 14 before. Counted in route fetches: every
redirect inside a fetch is a real request on top, capped by `max_redirects`.

### Exception taxonomy

- Calling the service after shutdown raises `OlxError` ("OlxService is closed (server
  shutting down); reconnect and retry"). Before 2.0.0 it was a raw `sqlite3.ProgrammingError`
  that neither `cli.py` (exit 3) nor `mcp_server` (`ToolError`) caught — and `search()` on the
  default chain went to the network *before* dying in SQLite.
- New `RestBudgetExhausted(OlxError)`: the REST phase spent `rest_phase_s` without a usable
  answer. It is deliberately **not** a `BlockedError` — a timeout must not be reported as a
  block — and for calls that have a fallback (`olx_search`, `olx_ad <url>`) it is the fallback trigger.
- Failure text now matches the cause: a timeout says "did not answer the API within the 30s
  REST time budget … retry shortly", a real refusal says "OLX refused the API (HTTP 429,
  likely a temporary rate-limit) … back off". Previously any fallback failure could be
  reported as "HTTP 403, back off minutes" even when nothing refused.
- The same honesty now applies to the HTML backend: a chain fault there becomes
  `BlockedError` only when the status really is 401/403/429; a timeout or network fault is an
  `OlxError`. Before T-A4 every HTML fault looked like a block.

### `policy.RETRY_STATUS_HINT` is deleted

`olxscraper.policy.RETRY_STATUS_HINT` (the string `"429/5xx"`) was public, never read by the
library, and described a policy the code does not implement — the service retries **only** 429.
Breaking for anyone who imported it; there is no replacement constant.

### Worst-case latency

Every network tool call — `olx_search`, `olx_ad`, `olx_categories`, `olx_watch_check` — is bounded
end to end. Over **MCP** that bound is `call_deadline_s` (45 s): the call returns with data or an
`OlxError` inside the ~60 s at which typical MCP clients abort an unresponsive tool, with no
unbounded hang (the "429 everywhere" search used to run ~290 s). Typical calls are still fast; only
the pathological case is capped.

The **CLI** has no client-abort contract to satisfy, so it does not use the 45 s ceiling — but that
is *not* "unbounded": a spent REST phase still hands off to the HTML fallback at `rest_phase_s`
(30 s), and each fallback fetch is bounded by `chain_deadline_s` (22 s), so the worst case for
`olx search` / `olx ad <url>` is ~52–55 s — still far below the ~290 s the pre-budget 1.1.0 path
could reach.

The two local-only tools, `olx_watch_add` and `olx_watch_list`, are uncapped by design, not by
oversight: they are a synchronous SQLite call and `asyncio.wait_for` cannot interrupt one, so a
deadline there would be an illusion — a wedged disk surfaces as an SQLite error instead.

## How requests are made (transport chain)

Plain Python HTTP is not the first choice here: OLX's bot filter checks whether the client
looks *consistent* — the TLS stack and the `User-Agent` have to belong to the same program.
From a datacenter host the very same `GET /api/v1/offers` answers **200** to system `curl`
(HTTP/2) and **403** `Request blocked` to `httpx`, `urllib` or `requests`, even with
`http2=True`; `curl --http1.1` gets 403 too, and `curl` wearing a browser `User-Agent` gets
403 on `/api/v1/offers/<id>` (200 with curl's own UA). Falling back to the HTML parser in that
situation still yields a usable card — title, `url`, price label — but a degraded one: its `id` is
**0** (live OLX listing links carry short codes such as `-ID11tKAm.html`, which are not numerically
decodable), while `price` carries both the display `label` and a numeric `value`/`currency`, and the `city` field holds OLX's
combined *location-date* text. So the REST call itself has to go through a transport that works.
Routes are tried in order:

| Route | What it does |
|---|---|
| `curl` (default, first) | shells out to system `curl` with its own `User-Agent` (HTTP/2 by default) + `X-Sitecode`/`Version` headers |
| `httpx` (default, second) | the plain client — right choice on a residential IP, and the route that keeps working when no curl binary is installed |
| `jina` (default, last) | retries the same URL through the `r.jina.ai` reader proxy, which fetches from its own IP. Last on purpose: it hands the URL to a third party and gets its own, larger hop budget (see below) |

A route is skipped when it answers 3xx (a redirect it did not follow), 401/403/429/5xx,
errors out, or returns a body that is not JSON (an interstitial page). `404` is a real
answer and is passed straight through.
When every route fails, the error names each one: `all routes failed: curl: HTTP 403; jina: ...`.
Redirects *are* followed (curl `-L`, httpx `follow_redirects=True`) but capped at
`max_redirects` (3): a real OLX redirect is one hop, so a loop costs a few requests and
degrades to the next route instead of burning httpx's default 20+.
Rate limiting: `RestClient` acquires a token before the first REST hop, and a chain acquires
before every hop after the first one it walks — and, since T-A4, before a lone route's only hop
too (a chain pinned to one name is still a chain, so it also gets `chain_deadline_s`). One
logical call never becomes a burst.
The HTML fallback scrapes with the same chain minus `jina` (the proxy returns markdown,
which the BeautifulSoup selectors cannot read) and always keeps `httpx` last. `curl` is
used when it is on `PATH` (or set `Config(curl_path=...)`); without it the chain moves on
to `httpx`.

Every span above is on a clock, and a `*_deadline_s` is an **absolute** budget for that span,
not a fresh timeout handed to each attempt:

| Span | Default | What happens on expiry |
|---|---|---|
| one hop: curl `--max-time` + httpx client timeout (curl `--connect-timeout` = min(5 s, hop)) | `transport_hop_timeout_s` 5.0; the jina hop 12.0 | route fails with `status=0`, the chain moves to the next route |
| one walk through the chain | `chain_deadline_s` 22.0 | `chain: deadline 22s exceeded: curl: …; httpx: …` — routes that already failed are named |
| both REST attempts + their backoff | `rest_phase_s` 30.0 | `RestBudgetExhausted` (only when `rest_phase_s < call_deadline_s`, i.e. a fallback reserve exists) |
| the whole logical call, fallback included | `call_deadline_s` 45.0 | `OlxError`: "gave up after the 45s call budget" → CLI exit 3 / MCP `ToolError` |

```shell
OLX_TRANSPORT_CHAIN=curl,httpx,jina olx search "монітор LCD"   # default
OLX_TRANSPORT_CHAIN=curl,httpx        olx search "монітор LCD"  # no third-party hop
olx search "монітор LCD" --transport curl,httpx                 # same, one command only
```

The chain is set by env var, by `Config(transport_chain=...)`, or per command with
`olx … --transport curl,httpx` (the flag goes *after* the subcommand, like `--json`), which
overrides `OLX_TRANSPORT_CHAIN` for that invocation only. Valid names: `curl`, `httpx`, `jina`
— a typo is reported as `error: unknown transport …` with exit 3, not a traceback. The HTML
route list is *derived* from the chain, not copied (`html_routes()`): `jina` is dropped and
`httpx` is always appended. So `--transport jina` proxies only the REST calls; `categories()`
and every HTML fallback still go out over `httpx`.

### `jina` is a third-party hop — what that costs

- The route fetches `https://r.jina.ai/<full target URL>`: the URL — including your query,
  `city_id` and price filters — leaves your machine and is served by someone else's IP.
- Keyless `r.jina.ai` is limited to 20 requests/minute per IP; with a key, 500. The 10M free
  tokens a new key ships with are **CC-BY-NC: non-commercial use only** — production use
  needs a paid plan (jina.ai/reader, checked 2026-12-21).
- Reader is not a protection bypass: Jina states it "does not actively circumvent or bypass
  any website defense mechanisms, anti-bot systems, or access controls", and a paid key does
  not unlock sites that block it. When OLX refuses the proxy too, the route fails with a
  non-200 and the chain moves on — the same as for `curl`/`httpx`.
- `jina` stays in the default chain on purpose: it is the only route left when OLX has
  IP-banned *you*. Turn it off with `OLX_TRANSPORT_CHAIN=curl,httpx`.

## Development

```shell
git clone https://github.com/maxkondor/olx-ua-mcp && cd olx-ua-mcp
uv sync --dev
uv run pytest                   # offline tests, no network (CI: Python 3.10, 3.12–3.14)
uv run python scripts/smoke_mcp.py
```

To make an agent use a local clone instead of PyPI, replace `uvx olx-ua-mcp`
with `uv run --directory /path/to/olx-ua-mcp olx-mcp`.

### Release flow

`git tag vX.Y.Z && git push origin main vX.Y.Z` → GitHub Action builds with `uv build`,
attaches sdist+wheel to the **GitHub Release**, and publishes to **PyPI** via
[trusted publishing](https://docs.pypi.org/trusted-publishers/). The PyPI page's README and
version badges are rendered from the tagged commit, so a README change needs a release
(bump the patch version) to appear on PyPI.

### Layout

```
src/olxscraper/
  models.py      pydantic models (REST JSON mapping)
  config.py      endpoint/version/headers + time-budget knobs (hop/jina/chain/rest/call)
  backends/      rest.py (primary), html.py (fallback), transport.py (curl/httpx/jina chain), base.py (protocol)
  policy.py      rate limiter, retry, TTL cache (injectable clocks for tests)
  store.py       SQLite: seen-ads dedup + saved watches
  service.py     facade shared by CLI and MCP: budgets, fallbacks, shutdown guard
  cli.py         `olx` command
  mcp_server.py  `olx-mcp` / `olx-ua-mcp` commands (mcp SDK 2.x MCPServer)
```

## API notes (verified 2026-12)

- `GET /api/v1/offers` + `GET /api/v1/offers/<id>` with headers `X-Sitecode: olxua`, `Version: v1.21`
  (`OLX_API_VERSION` overrides the header when OLX bumps it).
- Filter params are NOT wrapped in `search[...]` — the wrapped form is silently ignored.
- `city_id` works; pagination by `offset` (links.next hrefs are signed/short-lived — do not chase them).
- Rate limiting: OLX publishes no docs/headers (no Retry-After / X-RateLimit-*). Empirically
  (2026-12-15): ~15-20 rapid requests within 30 min trigger an IP-level 403 lasting ~30 min.
  Client defense: 1.2s min spacing (+0.3s jitter), TTL cache 10 min, retry ONLY on 429 —
  a 403 is an IP ban, and retrying only deepens it. A 5xx is not retried by the service
  either; the route chain just moves on to the next hop.

## Status / limitations

- Watch dedup is per local SQLite; views/ratings/seller-reviews are JS-only and unsupported.
- The HTML fallback covers search and ad details — details only when you pass a URL: a bare
  numeric id has no HTML path, so it raises instead. A fallback **card** carries the right `url`,
  title and price label but its `id` is `0`, because live OLX listing links use short codes
  (`…-ID11tKAm.html`) that are not numerically decodable — after a fallback, follow the `url`
  instead of passing an id to `olx_ad`. The ad *page* does recover the real numeric id from its footer
  (re-checked on a live ad 2026-12-21: `id=937999758`). Fixed: the fallback detail reads
  `div[data-testid="ad-price-container"]` and yields `label` + numeric `value` (test:
  `tests/test_html.py::test_ad_detail_price_from_the_fixture`).
- Fallback cards are never written to SQLite and `check_watch` has no HTML fallback at all, so a
  degraded listing cannot poison watch dedup — a blocked `check_watch` fails outright instead.
- The category catalog is **not** a fallback at all: `/api/v1/categories` is dead (answers
  "access denied") and `RestClient.categories()` raises `NotImplementedError`, so categories are
  parsed out of the home page's top menu (`home-categories-menu-row`), promo links skipped — 16 of
  them in the archived capture the parser is tested against.
- Sub-category browse exists in **neither** backend: pick a top-level `category_id` and filter it
  with `olx_search`. The set is OLX's home menu, so it moves when OLX moves it.
