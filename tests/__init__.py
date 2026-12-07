"""Make the standalone Spot control modules and HA test fixtures importable."""
from pathlib import Path
import sys

tests_dir = Path(__file__).resolve().parent
sys.path.extend((str(tests_dir), str(tests_dir.parent / 'managed_sources' / 'spot_control')))
