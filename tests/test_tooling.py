"""Claims the tooling docs make about the code, checked."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.unit
def test_nothing_uses_imagemath_while_its_advisory_is_ignored():
    """CI passes --ignore-vuln CVE-2026-137940 on the strength of this."""
    users = [
        str(path.relative_to(ROOT))
        for folder in ("app", "scripts")
        for path in (ROOT / folder).rglob("*.py")
        if re.search(r"\bImageMath\b", path.read_text())
    ]
    assert users == []
