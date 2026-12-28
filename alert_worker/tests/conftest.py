import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]  # repo root locally, /app in the container
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
