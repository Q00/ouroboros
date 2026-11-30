"""Make the checked-in runtime snapshot importable from a plain pytest run."""

from pathlib import Path
import sys

SNAPSHOT_ROOT = Path(__file__).parents[1] / "snapshot"
if str(SNAPSHOT_ROOT) not in sys.path:
    sys.path.insert(0, str(SNAPSHOT_ROOT))
