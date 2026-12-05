"""Fake CCTV feed. Posts sensor readings to the running service.

Usage (service must be running):
    python simulator/simulate.py --scenario r1          # Zone 2 short by 7 for 15+ min
    python simulator/simulate.py --scenario all --speed 60

--speed must match time_scale in config/plant.yaml (60 = one configured minute per real second).
Scenarios:
    bathroom  Zone 1 dips by 1 for 6 min, then recovers  -> no alert (grace window)
    r1        Zone 2 at 18 of 25 for 16 min, stays short -> R1, stays open so it escalates until answered
    r2        Red apron seen in Zone 3 for 6 min          -> R2
    r3        Zone 1 empty for 4 min                      -> R3
    r4        Phone detected in Zone 3                    -> R4 at once
    spam      Zone 2 phone detected 3 times in 5 min      -> 1 alert, 2 suppressed (incident still open)
    all       every scenario above, one after another
"""
from __future__ import annotations

import argparse
import os
import sys
import time

import httpx

BASE = os.getenv("ALERT_BASE_URL", "http://127.0.0.1:8000")
HEADERS = {"X-API-Key": os.getenv("INGEST_API_KEY", "")}
PLAN = {"Z1": 10, "Z2": 25, "Z3": 50}


def post(events):
    r = httpx.post(f"{BASE}/events", json=events, headers=HEADERS, timeout=10)
    r.raise_for_status()
    for res in r.json()["results"]:
        if res.get("result") not in (None,):
            print("   ", res)


def minute_loop(minutes: int, speed: float, make_events, label: str):
    print(f"\n== {label} ({minutes} simulated min)")
    for m in range(minutes + 1):
        post(make_events(m))
        time.sleep(60 / speed)


def normal(zones=("Z1", "Z2", "Z3")):
    return [{"zone": z, "type": "headcount", "count": PLAN[z]} for z in zones]


def run(name: str, speed: float):
    if name == "bathroom":
        minute_loop(8, speed, lambda m: [{"zone": "Z1", "type": "headcount", "count": 9 if m < 6 else 10}],
                    "Bathroom dip, expect NO alert")
    elif name == "r1":
        post(normal(("Z2",)))  # start from a full zone
        minute_loop(16, speed, lambda m: [{"zone": "Z2", "type": "headcount", "count": 18}],
                    "Zone 2 at 18 of 25, expect R1 at minute 15")
        # No recovery: the zone stays short, so the alert stays open and escalates until someone answers.
    elif name == "r2":
        minute_loop(6, speed, lambda m: [{"zone": "Z3", "type": "apron", "color": "red", "present": True}],
                    "Red apron in yellow Zone 3, expect R2 at minute 5")
        post([{"zone": "Z3", "type": "apron", "color": "red", "present": False}])
    elif name == "r3":
        minute_loop(4, speed, lambda m: [{"zone": "Z1", "type": "headcount", "count": 0}],
                    "Zone 1 empty, expect R3 at minute 3")
        post(normal(("Z1",)))
    elif name == "r4":
        print("\n== Phone on floor in Zone 3, expect R4 at once")
        post([{"zone": "Z3", "type": "phone", "camera": "Camera 3B, Line 2, Station 4"}])
    elif name == "spam":
        print("\n== Phone seen 3 times in Zone 2, expect 1 alert and 2 suppressed")
        for _ in range(3):
            post([{"zone": "Z2", "type": "phone", "camera": "Camera 2A"}])
            time.sleep(120 / speed)
    else:
        sys.exit(f"unknown scenario {name}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--scenario", default="all")
    ap.add_argument("--speed", type=float, default=60.0)
    a = ap.parse_args()
    names = ["bathroom", "r1", "r2", "r3", "r4", "spam"] if a.scenario == "all" else [a.scenario]
    for n in names:
        run(n, a.speed)
    print("\nDone. See http://127.0.0.1:8000/incidents and /metrics")
