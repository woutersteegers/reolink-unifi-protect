"""Run the Reolink sender-side box policy tests."""

import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(shutil.which("node") is None, reason="requires Node.js")
def test_reolink_sidecar_box_policy():
    subprocess.run(
        [
            "node",
            "--test",
            str(Path(__file__).with_name("reolink-box-policy.test.mjs")),
        ],
        check=True,
    )
