"""Learning loop: leaders review supervisors' responses, the system learns where supervisors often go
wrong, and suggests a rule change that only the plant manager can approve.

  1. Review. A leader (shift in charge or plant manager) replies "review" on WhatsApp and gets the
     week's closed alerts with what the supervisor did (Resolved or False alert). The leader marks
     each one right or wrong: "right 31", "wrong 31", or several at once, "wrong 31 32 33".
  2. Learn. For each zone and rule, the verdicts are counted. Two patterns lead to a suggestion:
       * supervisors keep marking real gaps as false (leaders say wrong): the people side needs help,
         so the alert should reach the shift in charge sooner;
       * supervisors mark alerts false and leaders agree (right): the rule is too sensitive, so it
         should wait longer before it alerts (zone empty and phone on the floor only get a camera check).
     When more than one zone and rule qualifies, the AI picks which to raise first, from this fixed list.
     If the AI is off or fails, the strongest pattern goes first.
  3. Approve. The suggestion goes to the plant manager: "approve T1" applies it, "reject T1" drops it,
     "revert T1" undoes it. Nothing changes without that approval.

Guardrails: changes stay inside fixed limits (escalation never under 5 minutes, R1 wait at most
30 minutes, R2 at most 15), so a rule can never be switched off. One open suggestion per zone, rule and
kind. Only roles in filters.tuning_approvers (default plant_manager) can approve.
"""
from __future__ import annotations

from dataclasses import dataclass

MIN_VERDICTS = 3        # at least this many verdicts of the same kind in the window
MIN_SHARE = 0.6         # and at least this share of that zone and rule's reviewed false alerts
WINDOW_DAYS = 7
ESCALATE_FLOOR = 5      # minutes: escalation is never sooner than this
WAIT_STEP = {"R1": 5, "R2": 3}
WAIT_CAP = {"R1": 30, "R2": 15}
CRITICAL = {"R3", "R4"}


@dataclass
class Candidate:
    zone: str
    rule: str
    kind: str                 # escalate_sooner, wait_longer, check_camera
    param: str | None
    old_value: int | None
    new_value: int | None
    count: int
    reviewed: int

    @property
    def strength(self) -> float:
        return self.count + self.count / max(self.reviewed, 1)


def candidates(verdicts, current) -> list[Candidate]:
    """verdicts: rows of the verdicts table. current(zone, rule, param) -> the setting in force today."""
    groups: dict[tuple[str, str], list] = {}
    for v in verdicts:
        groups.setdefault((v["zone"], v["rule"]), []).append(v)
    out = []
    for (zone, rule), rows in groups.items():
        false_rows = [r for r in rows if r["response"] == "false_alert"]
        if not false_rows:
            continue
        wrong = sum(1 for r in false_rows if r["verdict"] == "wrong")
        right = len(false_rows) - wrong
        if wrong >= MIN_VERDICTS and wrong / len(false_rows) >= MIN_SHARE:
            old = current(zone, rule, "escalate_after")
            new = max(ESCALATE_FLOOR, old - 5)
            if new < old:
                out.append(Candidate(zone, rule, "escalate_sooner", "escalate_after", old, new, wrong,
                                     len(false_rows)))
        if right >= MIN_VERDICTS and right / len(false_rows) >= MIN_SHARE:
            if rule in CRITICAL:
                out.append(Candidate(zone, rule, "check_camera", None, None, None, right, len(false_rows)))
            else:
                old = current(zone, rule, "min_minutes")
                new = min(WAIT_CAP[rule], old + WAIT_STEP[rule])
                if new > old:
                    out.append(Candidate(zone, rule, "wait_longer", "min_minutes", old, new, right,
                                         len(false_rows)))
    return sorted(out, key=lambda c: c.strength, reverse=True)


def evidence(c: Candidate, zone_name: str, rule_name: str) -> str:
    if c.kind == "escalate_sooner":
        return (f"Supervisors in {zone_name} marked '{rule_name}' as a false alert {c.reviewed} times. "
                f"Leaders reviewed them and found a real problem {c.count} times.")
    return (f"Supervisors in {zone_name} marked '{rule_name}' as a false alert {c.reviewed} times, "
            f"and leaders agreed {c.count} times.")


def change(c: Candidate) -> str:
    if c.kind == "escalate_sooner":
        return (f"send these alerts to the shift in charge after {c.new_value} min with no reply, "
                f"instead of {c.old_value} min")
    if c.kind == "wait_longer":
        return f"wait {c.new_value} min before alerting, instead of {c.old_value} min"
    return "check the camera angle in this zone (critical rules are never relaxed)"
