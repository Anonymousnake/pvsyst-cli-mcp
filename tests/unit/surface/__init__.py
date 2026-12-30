"""Offline product surface tests."""

import os
from pathlib import Path
import sys


# Match scripts/run_tests.py when isolated unittest discovery only adds the repository root.
source = str(Path(__file__).resolve().parents[3] / "src")
if os.environ.get("PVSYST_TEST_INSTALLED") != "1" and source not in sys.path:
    sys.path.insert(0, source)
