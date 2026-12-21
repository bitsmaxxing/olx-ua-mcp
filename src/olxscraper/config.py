"""Client configuration. OLX rotates internal API versions — keep knobs here, not in code."""
import os
from dataclasses import dataclass, field

DEFAULT_TRANSPORT_CHAIN = ("curl", "httpx", "jina")


def _chain_from_env() -> tuple[str, ...]:
    raw = os.environ.get("OLX_TRANSPORT_CHAIN", "").strip()
    if not raw:
        return DEFAULT_TRANSPORT_CHAIN
    return tuple(part.strip().lower() for part in raw.split(",") if part.strip())


@dataclass(frozen=True)
class Config:
    base_url: str = "https://www.olx.ua"
    offers_path: str = "/api/v1/offers"
    # Internal mobile API version header; OLX may bump it. Override via env OLX_API_VERSION.
    api_version: str = "v1.21"
    sitecode: str = "olxua"
    language: str = "uk"
    user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0 Safari/537.36"
    )
    # Time budgets. These replace the old single timeout_s, which conflated "one hop",
    # "one chain pass" and "one logical call". Split out so the MCP contract (a client
    # kills an unknown tool at ~60s) can be guaranteed while OLX's own endpoints stay fast:
    #   transport_hop_timeout_s — curl --max-time and the httpx client for a *single*
    #     OLX request. OLX/curl answer in well under a second on a good hop, so 8s is a
    #     generous network allowance, not a tuning knob.
    #   jina_hop_timeout_s — the r.jina.ai reader proxy is a separate third-party service
    #     (its documented median read latency is ~7.9s), so it gets its own, larger hop
    #     budget instead of being strangled by the fast OLX one.
    #   chain_deadline_s — one walk through the whole route chain (curl→httpx→jina). With
    #     the hop budgets above a slow chain can't exceed this before we give up and let the
    #     caller fall back.
    #   call_deadline_s — the ENTIRE logical call (route-chain retries AND the HTML
    #     fallback). This is the number MCP sees, so it stays comfortably under the ~60s
    #     most clients use to abort an unresponsive tool.
    transport_hop_timeout_s: float = 8.0
    jina_hop_timeout_s: float = 18.0
    chain_deadline_s: float = 18.0
    call_deadline_s: float = 40.0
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
