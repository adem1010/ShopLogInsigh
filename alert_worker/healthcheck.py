"""Healthy when the last cycle finished less than 3 intervals ago."""
import os
import sys
import time

path = os.environ.get("HEARTBEAT_FILE", "/tmp/alert_worker.heartbeat")
limit = 3 * int(os.environ.get("ALERT_INTERVAL_SECONDS", "60")) + 30
try:
    sys.exit(0 if time.time() - float(open(path).read()) < limit else 1)
except (OSError, ValueError):
    sys.exit(1)
