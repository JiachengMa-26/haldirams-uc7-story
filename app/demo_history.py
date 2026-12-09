"""Sample history for the demo: a week of Zone 2 alerts, so the knowledge base and the learning loop have
something to show. Every row is sample data, not real plant data, and the demo says so.

  * three resolved alerts with the supervisor's own note on what fixed it (shown by "tips"),
    already reviewed by a leader as right;
  * three alerts the supervisor marked False alert, not reviewed yet (shown by "review").
"""
from __future__ import annotations

from datetime import datetime, timedelta

from .store import Store

FIXES = [
    (2, 6, "Moved 2 packers from Zone 1 until the agency sent replacements"),
    (4, 25, "Called the agency, 3 replacements arrived"),
    (6, 4, "Two workers were helping on the loading dock, sent them back"),
]
FALSE_MARKS = [1, 3, 5]  # days ago


def seed(store: Store, now: datetime, zone: str = "Z2", rule: str = "R1", plan: int = 25) -> dict:
    if store._all("SELECT 1 FROM notes WHERE text=?", (FIXES[0][2],)):
        return {"result": "already_loaded"}
    made = {"fixes": [], "to_review": []}
    for days, took, note in FIXES:
        at = now - timedelta(days=days) + timedelta(hours=5, minutes=15)  # about 3:15 PM in the plant
        inc = store.create_incident(zone, rule, f"Headcount 21 of {plan} planned for 15+ min", "sample", at)
        store.update_incident(inc, status="resolved", acked_at=at + timedelta(minutes=1), acked_by="Supervisor",
                              closed_at=at + timedelta(minutes=took))
        store.add_note(inc, "sample", note, at + timedelta(minutes=took))
        store.add_verdict(store.incident(inc), "right", "Shift in charge", at + timedelta(days=1))
        made["fixes"].append(inc)
    for days in FALSE_MARKS:
        at = now - timedelta(days=days) + timedelta(hours=5, minutes=40)  # about 3:40 PM in the plant
        inc = store.create_incident(zone, rule, f"Headcount 19 of {plan} planned for 15+ min", "sample", at)
        store.update_incident(inc, status="false_alert", acked_at=at + timedelta(minutes=2), acked_by="Supervisor",
                              closed_at=at + timedelta(minutes=2))
        made["to_review"].append(inc)
    return {"result": "loaded", **made}
