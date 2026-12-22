"""What the browser sweep cannot name when it fails: which shell rule a page broke."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
pytestmark = pytest.mark.unit


def test_decline_does_not_wear_the_accept_button():
    # `.sr button[type="submit"]` paints every submit gold and outranks a plain class.
    css = (ROOT / "static/screening.css").read_text()
    rule = re.search(r'\.sr button\[type="submit"\]\.client-secondary-btn \{([^}]*)\}', css)
    assert rule and "background: none" in rule.group(1)
    markup = (ROOT / "templates/public/_proposal_state.html").read_text()
    assert '<button type="submit" class="client-secondary-btn">Decline</button>' in markup
