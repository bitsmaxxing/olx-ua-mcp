"""olxscraper: OLX.ua offers client (library, CLI, MCP server)."""
import re
from pathlib import Path

from .config import Config
from .models import AdFull, AdSummary, Category, SearchFilters
from .service import OlxService


def _read_version() -> str:
    """Single source of truth = ``[project].version`` in ``pyproject.toml``.

    This used to be a hand-maintained literal here (``0.1.0``) that silently drifted from the
    release version declared in ``pyproject.toml`` (``2.0.0``) — public metadata that would
    have become a visible lie on tag v2.0.0. Deriving it means the number is declared once.

    Resolved relative to this file rather than via ``importlib.metadata`` on purpose: in a
    shared venv ``metadata.version("olx-ua-mcp")`` reports whichever dist is installed there
    (e.g. ``1.1.0`` from another checkout), NOT this working tree, and an editable install
    still lags ``pyproject.toml`` until re-synced. A regex keeps it live in a src checkout and
    sidesteps ``tomllib``, which is 3.11+ (our floor is 3.10). A built wheel ships no
    ``pyproject.toml``, so there we fall back to the installed dist's metadata."""
    pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
    try:
        text = pyproject.read_text(encoding="utf-8")
    except OSError:  # wheel: pyproject.toml not on disk
        text = ""
    m = re.search(r'^version\s*=\s*["\']([^"\']+)["\']', text, re.MULTILINE)
    if m:
        return m.group(1)
    from importlib import metadata
    try:
        return metadata.version("olx-ua-mcp")
    except metadata.PackageNotFoundError:
        return "0.0.0+unknown"


__all__ = ["AdFull", "AdSummary", "Category", "Config", "OlxService", "SearchFilters"]
__version__ = _read_version()
