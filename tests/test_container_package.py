"""The container package keeps the properties that protect client data (ops/container/README.md)."""

import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

PACKAGE = Path(__file__).resolve().parent.parent / "ops" / "container"


def _settings(name: str) -> str:
    """File text without comments, so a rule explained in a comment cannot satisfy a check."""
    lines = (PACKAGE / name).read_text().splitlines()
    return "\n".join(line for line in lines if not line.lstrip().startswith("#"))


@pytest.mark.parametrize(
    ("env", "code", "message"),
    [
        ({"MISE_TUNNEL": "yes"}, 64, "must be on or off"),
        # Off loopback, client_ip() ignores CF-Connecting-IP and all visitors share one lockout.
        ({"MISE_TUNNEL": "on", "MISE_BIND": "0.0.0.0"}, 64, "needs MISE_BIND=127.0.0.1"),
        ({"MISE_TUNNEL": "on"}, 66, "missing"),
    ],
)
def test_start_refuses_unsafe_settings(env, code, message):
    result = subprocess.run(
        ["bash", str(PACKAGE / "start.sh")],
        env={"PATH": os.environ["PATH"], **env},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == code
    assert message in result.stderr


def test_live_site_opens_no_port():
    live = _settings("compose.yaml")
    assert "ports:" not in live
    assert "network_mode: service" not in live and "network_mode: host" not in live
    assert "MISE_BIND" not in live


def test_live_tunnel_is_off_unless_asked_for():
    assert 'MISE_TUNNEL: "${MISE_TUNNEL:-off}"' in _settings("compose.yaml")


def test_trial_cannot_reach_clients():
    trial = _settings("compose.test.yaml")
    assert 'MISE_TUNNEL: "off"' in trial
    for forbidden in ("mise.env", "env_file", "/run/tunnel", "STRIPE", "GMAIL", "QUO", "NOTION"):
        assert forbidden not in trial


def test_image_copies_named_folders_only():
    copies = [line for line in _settings("Dockerfile").splitlines() if line.startswith("COPY")]
    assert copies
    for line in copies:
        assert line.split()[-2] not in {".", "./", "*"}
        assert ".env" not in line


def test_backup_has_no_network():
    backup = _settings("compose.yaml").split("\n  backup:\n")[1]
    assert "network_mode: none" in backup
    assert "mise.env" not in backup
    assert "/run/tunnel" not in backup
