"""Config knobs that read the environment (T-A4 §3).

Config is frozen, so each assertion builds a FRESH Config AFTER monkeypatching the env —
the field's default_factory runs at __init__, which is exactly when it captures os.environ.
"""
from olxscraper.config import Config


def test_api_version_defaults_without_env(monkeypatch):
    monkeypatch.delenv("OLX_API_VERSION", raising=False)
    assert Config().api_version == "v1.21"
    # the version header is what actually goes out on every request
    assert Config().headers["Version"] == "v1.21"


def test_api_version_env_override_reaches_the_header(monkeypatch):
    """The comment on Config.api_version PROMISES 'Override via env OLX_API_VERSION'. Before
    T-A4 the code never read it, so the promise was a lie (unlike the sibling
    OLX_TRANSPORT_CHAIN / OLX_CURL_USER_AGENT overrides). Now the env value must flow through
    to request headers."""
    monkeypatch.setenv("OLX_API_VERSION", "v9.99")
    cfg = Config()
    assert cfg.api_version == "v9.99"
    assert cfg.headers["Version"] == "v9.99"
