"""Client configuration. OLX rotates internal API versions — keep knobs here, not in code."""
import os
from dataclasses import dataclass, field

DEFAULT_TRANSPORT_CHAIN = ("curl", "httpx", "jina")


def parse_transport_chain(raw: str) -> tuple[str, ...]:
    """Normalise a comma-separated transport list ("curl, httpx") into lowercased, non-empty names."""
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
    # Time budgets, split from the old single timeout_s. A *_deadline_s is an ABSOLUTE budget for a
    # span, not a fresh timeout per attempt; the invariants tying them together are asserted in
    # tests/test_budgets.py and documented (defaults table + both rules) in README "Worst-case latency".
    transport_hop_timeout_s: float = 5.0
    jina_hop_timeout_s: float = 12.0
    chain_deadline_s: float = 22.0
    rest_phase_s: float = 30.0  # < 2*chain_deadline_s on purpose: slow REST hands off to the fallback
    call_deadline_s: float | None = 45.0  # None = no cap; the 45 s ceiling is an MCP contract, not the CLI's
    # httpx defaulted to 20 redirects and curl follows without limit; a real OLX redirect is 1 hop,
    # so 3 is generous and a redirect loop degrades to the next route fast.
    max_redirects: int = 3
    # Route order: curl (the stack OLX accepts on datacenter IPs), httpx (plain client), jina
    # (r.jina.ai proxy — last, because it hands the URL to a third party). Env: OLX_TRANSPORT_CHAIN.
    transport_chain: tuple[str, ...] = field(default_factory=_chain_from_env)
    curl_path: str = "curl"
    # curl's own UA passes OLX's filter; a browser UA off curl's TLS stack gets 403. Unset = curl's
    # default UA. Env: OLX_CURL_USER_AGENT.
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
