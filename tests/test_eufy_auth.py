import shutil
import subprocess
from pathlib import Path

import pytest


def test_eufy_interactive_sign_in_protocol():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required to exercise Eufy authentication")
    fixture = Path(__file__).with_name("eufy_auth.test.mjs")
    subprocess.run([node, "--test", str(fixture)], check=True, timeout=30)
