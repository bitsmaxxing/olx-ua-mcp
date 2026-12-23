# Plan (from planner, 2026-12-15)

Goal: standalone repo olx-mcp — library + CLI + MCP server over OLX.ua.
Key decision: REST api/v1/offers is primary (full ads in one call); HTML parser fallback only.

Phases: 1 scaffold ✅ · 2 models+fixtures ✅ · 3 REST backend ✅ · 4 policy ✅ · 5 store ✅ ·
6 MCP server ✅ · 7 HTML fallback ✅ (parses verified selectors; deep browse unsupported by design) ·
8 CLI+docs+OpenCode wiring ✅ (live smoke pending cooldown) · 9 review (self-review done; external reviewer recommended).

Validated API facts: filter params without search[...] wrapper; city_id works; links.next is signed;
/api/v1/categories deprecated; single offer = /api/v1/offers/{id}; 403 on bursts = temporary IP backoff.

---

## Phase 10 — external review & hardening (2026-12-21, released as 2.0.0)

Order of work: PR #2 (rename MCP tools, drop the `olx_` prefix) → T-A1 + T-A9 (redirects,
exception taxonomy) → T-A2 (lifecycle) → T-A3 (time budgets; the post-review v2 of T-A3 added
`rest_phase_s` + `RestBudgetExhausted`).

What changed in behaviour:

- **PR #2 — REVERTED (never shipped)**: it renamed the tools to `categories|search|ad|…`, but
  the tools stay `olx_categories|olx_search|olx_ad|olx_watch_add|olx_watch_check|olx_watch_list`.
  The last tag (v1.1.0) predates the rename, so nothing downstream had the new names, yet dropping
  the prefix would break every user's `tools.include` / allowlist that pinned the published `olx_*`
  names — the `olx_` prefix is the contract. **Do NOT "clean up" the prefix again.**
- **T-A1** — redirects are followed (curl `-L`, httpx `follow_redirects`) and a bare 3xx now
  counts as a route failure, so a trailing-slash-less listing URL (a 301 + empty body) no
  longer reads as an empty page.
- **T-A9** — no raw tracebacks escape: httpx faults (`TooManyRedirects`, `InvalidURL`), a
  non-executable `curl_path`, fork/exec EAGAIN, temp-dir and body-read OSErrors all become
  `TransportFailure(status=0)` → `OlxError`, so the chain degrades instead of crashing.
- **T-A2** — everything owned gets closed: the shared httpx pool, each backend's own chain
  (`_owns_transport`), the SQLite store, and the curl child on cancel; MCP shutdown runs
  `aclose()` from the SDK lifespan. A closed httpx route refuses rather than reopening.
- **T-A3** — one logical call is bounded end to end: `timeout_s` is replaced by
  hop 5 s / jina hop 12 s / chain 22 s / rest phase 30 s / call 45 s, redirects are capped at 3,
  and retries go 4 → 2. The "429 everywhere" search went from 14 requests / ~290 s to ≤ 8
  requests / ≤ 45 s, and a spent budget is `RestBudgetExhausted` instead of a fake
  "HTTP 403, back off minutes".
- **T-A4 (follow-up, same day)** — `olx … --transport curl,httpx` (flag after the subcommand)
  overrides `OLX_TRANSPORT_CHAIN` per invocation; `OLX_API_VERSION` is a real `Version`-header
  override; an unknown route name exits 3 instead of raising `ValueError`; a single-route chain
  is now a real `ChainedTransport` (so it too pays the limiter and gets `chain_deadline_s`);
  HTML chain faults are typed honestly (only 401/403/429 → `BlockedError`); dead public
  `policy.RETRY_STATUS_HINT` deleted; mcp floor raised to `>=2.0,<3`.

Verified live 2026-12-21: curl + its own UA → 200 (API 0.91 s, listing 1.6–2.9 s, 1 redirect);
httpx + browser UA → 403.

Open list after the release:

- [ ] debug-log the intermediate route failures — the per-route verdicts currently surface only
      inside the final `all routes failed: …` message.
- [ ] delete the legacy `if self._client is not None` branch in `backends/rest.py`: it is the
      injected-mock path, duplicates the status→exception mapping, and ignores the `Config`
      hop budget and redirect cap (an injected client carries whatever its caller set). A twin of
      that branch exists in `backends/html.py`, so both backends carry it.
- [ ] request accounting: the budget tests count route *fetches*, not real requests — with one
      redirect per fetch (measured: 1 on listing URLs) 8 fetches ≈ 16 requests to OLX; the hard
      cap is `max_redirects` + 1 per fetch.
- [ ] optional insurance "auto-retry with curl's own UA": the conclusion
      *curl + own UA = 200, httpx = 403* is dated 2026-12 and was checked from one host.
- [ ] decide whether the config surface should be reachable from outside the library: budgets
      (`transport_hop_timeout_s` … `call_deadline_s`, `max_redirects`) and `curl_path` have no env
      var and no CLI/MCP argument, so a `uvx` user gets fixed numbers while the README documents
      them as knobs. Either add env plumbing or keep the README's "library-only" disclaimer — but
      this is a planner decision, not a docs one.
- [ ] re-check `jina_hop_timeout_s = 12`: it is justified by an external "median ~7.9 s" comment,
      while Jina's own `X-Timeout` default is 10 s and we never send `X-Timeout` — so the reserve
      over Jina's own page-load wait is only ~2 s. Verify on the first real `jina` hit; if it
      bites, either send `X-Timeout` explicitly or raise the hop (chain invariant permitting).
- [ ] fallback ids: live listing links carry short codes (`…-ID11tKAm.html`, `…-IDWNe8P.html`), and
      `_decode_slug_id` maps them to `0` — checked 2026-12-21 on a real listing page: 5 cards,
      `id: [0,0,0,0,0]` with correct `url`/title. `id=0` is a broken contract for agent use, so
      either recover the numeric id from the data the ad page embeds, or mark such a card
      "url-only" in the model so nobody mistakes 0 for an id. The ad page itself does yield the id
      (`olx ad "<short-code url>"` → `id=937999758`, live 2026-12-21; `_extract_ad_id` already reads
      it from the footer, and the archived detail fixture pins it in a test).
- [x] **P1 — closed (fix(html)):** parse_ad now also matches div[data-testid="ad-price-container"], and _parse_price() fills value/currency/negotiable from the label for both the detail and the cards (Price(value=...) never existed in html.py before). Proven by tests/test_html.py::test_ad_detail_price_from_the_fixture and ::test_listing_cards_carry_numeric_price (RED on the archived fixtures before the fix) and re-checked live 2026-12-23 (olx ad …IDXiXzd.html → value=459.0 currency=UAH).
      Original defect (now fixed): `parse_ad` read `h4[data-testid=ad-price]`, then `p[data-testid=ad-price]`, but a detail page
      carries no `data-testid="ad-price"` at all (0 occurrences in the archived
      `tests/fixtures/html_ad_detail.html`, vs 52 on the archived listing page) — so it returns
      `price.label = None` / `price.value = None` **offline, on the fixture**: this is a selector
      hole, not "an ad that happens to have no price" (the live probe of 2026-12-21 showed the same).
      The fixture does show the amount: `37 800 грн.` sits in a plain `<h3>` inside
      `div[data-testid="ad-price-container"]`. Impact: an agent asking "how much is this ad" silently
      gets `None` after a fallback. There is no price assertion for the detail in `tests/test_html.py`
      (`test_ad_detail_fixture_full_parse` checks id/title/description/photos only), so start with a
      test against the fixture, then confirm the selector on a live ad page before shipping.
- [ ] `check_watch` has no HTML fallback (REST + retries only), so blocked REST makes it fail while
      `search` degrades. Now stated in README; decide whether the asymmetry stays or `watch_check`
      gets a degraded path — noting HTML cards carry no decodable id, so such a path could not
      dedup anyway, which is presumably why it does not exist.
