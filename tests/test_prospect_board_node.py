"""Behavioral JavaScript contract: outbound sales Kanban drag and 409 refusal handling."""

import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.unit
def test_prospect_board_contract_in_node():
    root = Path(__file__).resolve().parents[1]
    node = shutil.which("node")
    assert node, "Node.js is required to run the prospect board JS contract"

    result = subprocess.run(
        [node, "--test", str(root / "tests/js/prospect-board.test.mjs")],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stdout + result.stderr
