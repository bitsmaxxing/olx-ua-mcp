"""__version__ vs pyproject.toml (T-A5 §2): guard against the drift that left __init__.py at
0.1.0 while the release sat at 2.0.0 — public metadata that becomes a lie on the tag."""
import re
from pathlib import Path

import olxscraper


def test_dunder_version_matches_pyproject():
    """Independent regex check of the top-level ``[project].version`` (no ``tomllib``, so it
    runs on the 3.10 floor). It compares against ``olxscraper.__version__`` rather than a
    hardcoded string: the test goes red if EITHER side drifts again, or if the version moves
    out of the place ``__init__._read_version`` reads."""
    pyproject = Path(olxscraper.__file__).resolve().parents[2] / "pyproject.toml"
    m = re.search(r'^version\s*=\s*["\']([^"\']+)["\']',
                  pyproject.read_text(encoding="utf-8"), re.MULTILINE)
    assert m, "no top-level [project].version line found in pyproject.toml"
    assert olxscraper.__version__ == m.group(1)
