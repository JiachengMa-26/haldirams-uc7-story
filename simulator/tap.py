"""Pretend a supervisor tapped a button (DRY_RUN only).

    python simulator/tap.py ACK 1 919876543210
Actions: ACK, RES, FALSE, HOLD. The number is the incident id from /incidents.
"""
import os
import sys

import httpx

if len(sys.argv) != 4:
    sys.exit(__doc__)
action, incident, phone = sys.argv[1].upper(), sys.argv[2], sys.argv[3]
base = os.getenv("ALERT_BASE_URL", "http://127.0.0.1:8000")
print(httpx.post(f"{base}/dev/tap", json={"payload": f"{action}|{incident}", "phone": phone}, timeout=10).json())
