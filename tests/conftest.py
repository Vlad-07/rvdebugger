import sys
from pathlib import Path

# Make the repo-root ``rvdebugger`` package importable without installing it.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
