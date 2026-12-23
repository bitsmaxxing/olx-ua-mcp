"""Client configuration. OLX rotates internal API versions — keep knobs here, not in code."""
import os
from dataclasses import dataclass, field

DEFAULT_TRANSPORT_CHAIN = ("curl", "httpx", "jina")


def parse_transport_chain(raw: str) -> tuple[str, ...]:
    """Normalise a comma-separated transport list ("curl, httpx") into a tuple of
    lowercased names, dropping blanks. Shared by the env path (_chain_from_env) and the
    CLI --transport override so both accept exactly the same syntax."""
    return tuple(part.strip().lower() for part in raw.split(",") if part.strip())


def _chain_from_env() -> tuple[str, ...]:
    raw = os.environ.get("OLX_TRANSPORT_CHAIN", "").strip()
    if not raw:
        return DEFAULT_TRANSPORT_CHAIN
    return parse_transport_chain(raw)


@dataclass(frozen=True)
class Config:
    base_url: str = "https://www.olx.ua"
    offers_path: str = "/api/v1/offers"
    # Internal mobile API version header; OLX may bump it. Override via env OLX_API_VERSION.
    api_version: str = field(default_factory=lambda: os.environ.get("OLX_API_VERSION", "v1.21"))
    sitecode: str = "olxua"
    language: str = "uk"
    user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0 Safari/537.36"
    )
    # Time budgets. These replace the old single timeout_s, which conflated "one hop",
    # "one chain pass" and "one logical call". Split out so the MCP contract (a client
    # kills an unknown tool at ~60s) can be guaranteed while OLX's own endpoints stay fast.
    #
    # THE RULE (learned the hard way): a *_deadline_s is an ABSOLUTE budget for a span,
    # NOT a fresh timeout handed to each attempt. Two consequences encoded below, and both
    # are asserted as TESTS in tests/test_budgets.py so nobody re-ships the old mistake:
    #   * chain_deadline_s >= transport_hop_timeout_s*2 + jina_hop_timeout_s — otherwise a
    #     slow first hop starves a later route before it ever gets its own hop budget;
    #   * call_deadline_s - rest_phase_s >= transport_hop_timeout_s*2 — every reserve we
    #     advertise (here: the HTML fallback) must have a real chance to run, or it is
    #     dead code.
    # Real OLX failure mode is FAST (measured 2026-12: /api/v1/offers 0.9s, listing 2.9s,
    # even a 403 lands in ~1s); slow timeouts are a rare tail — so retry/backoff must not
    # eat the budget we reserved for the fallback.
    #   transport_hop_timeout_s — curl --max-time and the httpx client for ONE OLX request:
    #     ~2x the worst measured OLX/curl latency (0.9 / 2.9 s).
    #   jina_hop_timeout_s — r.jina.ai is a separate third-party reader proxy (documented
    #     median ~7.9 s), so it needs its own, larger hop budget.
    #   chain_deadline_s — one walk through the whole chain (curl,httpx,jina) = 5+5+12 so
    #     no route starves on the first pass.
    #   rest_phase_s — absolute budget for BOTH REST attempts + their backoff together. NOTE:
    #     rest_phase_s(30) < 2*chain_deadline_s(44), so under *sustained* slowness the 2nd
    #     attempt is truncated and we hand off to the HTML fallback on purpose — do NOT "fix"
    #     this by raising rest_phase_s: that would starve the fallback (see the reserve test).
    #     Real OLX failures are fast, so both attempts normally complete well inside the budget.
    #   call_deadline_s — the ENTIRE logical call; the number MCP sees, kept under ~60s.
    #     45 - rest_phase(30) = 15 s is guaranteed to the HTML fallback. ``None`` disables the
    #     cap entirely: a cap is an MCP contract (a client aborts an unresponsive tool at ~60 s),
    #     and the CLI has no such contract — `olx search` should run as long as the endpoints
    #     take rather than be cut off mid-call. Default 45.0 (the MCP value) is unchanged.
    transport_hop_timeout_s: float = 5.0
    jina_hop_timeout_s: float = 12.0
    chain_deadline_s: float = 22.0
    rest_phase_s: float = 30.0
    call_deadline_s: float | None = 45.0
    # Redirect cap. httpx defaulted to 20 (→ up to 21 requests on ONE hop, and curl follows
    # every redirect by default); a real OLX redirect is 1 hop, so 3 is already generous and
    # a redirect loop degrades to the next route fast instead of looping ~20 times.
    max_redirects: int = 3
    # HTTP routes in order of preference (see backends/transport.py): "curl" shells
    # out to system curl (the stack OLX accepts on datacenter IPs), "httpx" is the
    # plain client (fine on a residential IP), "jina" retries through the r.jina.ai
    # reader proxy — a different egress IP, but the URL leaves your machine, so it
    # is last by default. Env: OLX_TRANSPORT_CHAIN=curl,httpx,jina | httpx.
    transport_chain: tuple[str, ...] = field(default_factory=_chain_from_env)
    curl_path: str = "curl"
    # curl's own UA is what passes OLX's filter; a browser UA off curl's TLS stack is
    # 403'd on /api/v1/offers/<id> (verified 2026-12). Set only if OLX starts refusing
    # curl's default UA too. Env: OLX_CURL_USER_AGENT.
    curl_user_agent: str | None = field(
        default_factory=lambda: os.environ.get("OLX_CURL_USER_AGENT") or None
    )
    jina_base: str = "https://r.jina.ai"
    # polite default: >=1 request per rate_interval_s
    rate_interval_s: float = 1.2
    cache_ttl_s: float = 600.0
    max_ads_default: int = 40
    max_ads_hard_limit: int = 100
    extra_headers: dict = field(default_factory=dict)

    @property
    def headers(self) -> dict:
        return {
            "User-Agent": self.user_agent,
            "X-Sitecode": self.sitecode,
            "Version": self.api_version,
            "Accept-Language": self.language,
            **self.extra_headers,
        }
