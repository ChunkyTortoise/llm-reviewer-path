"""The suite must still load where only pytest is installed; see conftest.py."""

import subprocess
import sys
from pathlib import Path

WITHOUT_PSYCOPG = """
import sys
sys.modules["psycopg"] = None  # Python then treats it as not installed
import pytest
sys.exit(pytest.main(["--collect-only", "-q", "-p", "no:cacheprovider", "tests"]))
"""


def test_every_file_loads_or_is_skipped_without_psycopg() -> None:
    done = subprocess.run(
        [sys.executable, "-c", WITHOUT_PSYCOPG],
        cwd=Path(__file__).parents[1],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stdout[-2000:] + done.stderr[-2000:]
