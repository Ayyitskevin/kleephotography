"""What the browser sweep cannot name when it fails: which shell rule a page broke."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
ADMIN_PAGES = [
    path
    for path in sorted((ROOT / "templates/admin").glob("*.html"))
    if '{% extends "admin/base_admin.html" %}' in path.read_text()
]
pytestmark = pytest.mark.unit


@pytest.mark.parametrize("path", ADMIN_PAGES, ids=lambda path: path.name)
def test_admin_pages_fill_the_shell_instead_of_replacing_it(path):
    # base_admin puts the navigation in `content`; a page that overrides that block
    # renders without it (Announcements did).
    source = path.read_text()
    assert "{% block admin_body %}" in source
    assert "{% block content %}" not in source


def test_decline_does_not_wear_the_accept_button():
    # `.sr button[type="submit"]` paints every submit gold and outranks a plain class.
    css = (ROOT / "static/screening.css").read_text()
    rule = re.search(r'\.sr button\[type="submit"\]\.client-secondary-btn \{([^}]*)\}', css)
    assert rule and "background: none" in rule.group(1)
    markup = (ROOT / "templates/public/_proposal_state.html").read_text()
    assert '<button type="submit" class="client-secondary-btn">Decline</button>' in markup
