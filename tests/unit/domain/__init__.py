"""Pure domain contract checks."""

import os
from pathlib import Path
import sys


# Isolated unittest discovery adds the repository root but omits its src directory.
_source = str(Path(__file__).resolve().parents[3] / "src")
if os.environ.get("PVSYST_TEST_INSTALLED") != "1" and _source not in sys.path:
    sys.path.insert(0, _source)
