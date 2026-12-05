"""SQLite log of incidents, outgoing messages, delivery statuses and supervisor actions.

Everything the success metrics need (precision, Red per supervisor per shift,
median time to acknowledge) can be computed from these tables.
"""
from __future__ import annotations

import json
import sqlite3
import statistics
import threading
from datetime import datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS incidents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    zone TEXT NOT NULL,
    rule TEXT NOT NULL,
    detail TEXT,
    shift_key TEXT,
    status TEXT NOT NULL,              -- open, acknowledged, resolved, false_alert, held, batched, auto_cleared
    pushed INTEGER NOT NULL DEFAULT 1, -- 0 = nobody got it at once (soft cap or summary frequency)
    created_at TEXT NOT NULL,
    acked_at TEXT,
    acked_by TEXT,
    closed_at TEXT,
    escalation_step INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS messages (
    wamid TEXT PRIMARY KEY,
    incident_id INTEGER,
    role TEXT,
    phone TEXT,
    kind TEXT,                         -- red, escalation, digest, summary, reply
    shift_key TEXT,
    sent_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS statuses (
    wamid TEXT,
    status TEXT,                       -- sent, delivered, read, failed
    at TEXT,
    error TEXT
);
CREATE TABLE IF NOT EXISTS actions (
    incident_id INTEGER,
    action TEXT,
    phone TEXT,
    at TEXT
);
CREATE TABLE IF NOT EXISTS suppressed (
    zone TEXT, rule TEXT, reason TEXT, at TEXT
);
CREATE TABLE IF NOT EXISTS preferences (
    phone TEXT PRIMARY KEY,
    frequency TEXT NOT NULL,           -- instant, hourly, daily, weekly (set by the supervisor on WhatsApp)
    updated_at TEXT NOT NULL,
    last_summary_at TEXT
);
CREATE TABLE IF NOT EXISTS batched (
    incident_id INTEGER,
    phone TEXT,
    role TEXT,
    created_at TEXT NOT NULL,
    sent_at TEXT                       -- NULL until it goes out in a summary
);
CREATE TABLE IF NOT EXISTS notes (     -- what the supervisor said about an alert, in their own words
    incident_id INTEGER,
    phone TEXT,
    text TEXT NOT NULL,
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS verdicts (  -- a leader's review of a supervisor's response (learning loop)
    incident_id INTEGER PRIMARY KEY,
    zone TEXT, rule TEXT,
    response TEXT,                     -- what the supervisor did: resolved or false_alert
    verdict TEXT NOT NULL,             -- right or wrong
    reviewer TEXT,
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS proposals ( -- rule change suggestions; nothing changes until approved
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    zone TEXT, rule TEXT,
    kind TEXT,                         -- escalate_sooner, wait_longer, check_camera
    param TEXT, old_value INTEGER, new_value INTEGER,
    evidence TEXT,
    source TEXT,                       -- ai or rules
    status TEXT NOT NULL,              -- pending, approved, rejected, reverted
    created_at TEXT NOT NULL,
    decided_by TEXT, decided_at TEXT
);
CREATE TABLE IF NOT EXISTS overrides ( -- approved rule settings per zone
    zone TEXT, rule TEXT, param TEXT, value INTEGER, proposal_id INTEGER,
    PRIMARY KEY (zone, rule, param)
);
"""


def iso(dt: datetime) -> str:
    return dt.isoformat()


def parse(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s) if s else None


class Store:
    def __init__(self, path: str | Path = ":memory:"):
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock:
            self.db.executescript(SCHEMA)
            cols = {r[1] for r in self.db.execute("PRAGMA table_info(incidents)")}
            if "facts" not in cols:  # older alerts.db files: add the column in place
                self.db.execute("ALTER TABLE incidents ADD COLUMN facts TEXT")
                self.db.commit()

    def _x(self, sql: str, args: tuple = ()):
        with self.lock:
            cur = self.db.execute(sql, args)
            self.db.commit()
            return cur

    def _all(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    # ---------- incidents ----------
    def create_incident(self, zone, rule, detail, shift_key, now, pushed=True) -> int:
        cur = self._x("INSERT INTO incidents (zone, rule, detail, shift_key, status, pushed, created_at) "
                      "VALUES (?,?,?,?,?,?,?)", (zone, rule, detail, shift_key, "open", int(pushed), iso(now)))
        return cur.lastrowid

    def incident(self, incident_id: int):
        rows = self._all("SELECT * FROM incidents WHERE id=?", (incident_id,))
        return rows[0] if rows else None

    def active_incident(self, zone, rule):
        rows = self._all("SELECT * FROM incidents WHERE zone=? AND rule=? AND status IN ('open','acknowledged') "
                         "ORDER BY id DESC LIMIT 1", (zone, rule))
        return rows[0] if rows else None

    def last_incident(self, zone, rule):
        rows = self._all("SELECT * FROM incidents WHERE zone=? AND rule=? ORDER BY id DESC LIMIT 1", (zone, rule))
        return rows[0] if rows else None

    def open_unacked_pushed(self):
        return self._all("SELECT * FROM incidents WHERE status='open' AND pushed=1")

    def update_incident(self, incident_id: int, **fields):
        cols = ", ".join(f"{k}=?" for k in fields)
        vals = tuple(iso(v) if isinstance(v, datetime) else v for v in fields.values())
        self._x(f"UPDATE incidents SET {cols} WHERE id=?", vals + (incident_id,))

    def incidents_between(self, zone, start, end):
        return self._all("SELECT * FROM incidents WHERE zone=? AND created_at>=? AND created_at<?",
                         (zone, iso(start), iso(end)))

    # ---------- messages ----------
    def log_message(self, wamid, incident_id, role, phone, kind, shift_key, now):
        self._x("INSERT OR REPLACE INTO messages VALUES (?,?,?,?,?,?,?)",
                (wamid, incident_id, role, phone, kind, shift_key, iso(now)))

    def red_count(self, role: str, shift_key: str) -> int:
        rows = self._all("SELECT COUNT(*) AS n FROM messages WHERE role=? AND kind='red' AND shift_key=?",
                         (role, shift_key))
        return rows[0]["n"]

    def recipients(self, incident_id: int) -> set[str]:
        return {r["phone"] for r in self._all("SELECT phone FROM messages WHERE incident_id=?", (incident_id,))}

    def latest_live_incident_for_phone(self, phone: str) -> int | None:
        rows = self._all("SELECT m.incident_id FROM messages m JOIN incidents i ON i.id = m.incident_id "
                         "WHERE m.phone=? AND m.kind IN ('red','escalation','summary') "
                         "AND i.status IN ('open','acknowledged') ORDER BY m.sent_at DESC, i.id DESC LIMIT 1",
                         (phone,))
        return rows[0]["incident_id"] if rows else None

    def incident_for_wamid(self, wamid: str):
        rows = self._all("SELECT incident_id FROM messages WHERE wamid=?", (wamid,))
        return rows[0]["incident_id"] if rows else None

    def log_status(self, wamid, status, at, error=None):
        self._x("INSERT INTO statuses VALUES (?,?,?,?)", (wamid, status, at, error))

    def log_action(self, incident_id, action, phone, now):
        self._x("INSERT INTO actions VALUES (?,?,?,?)", (incident_id, action, phone, iso(now)))

    def log_suppressed(self, zone, rule, reason, now):
        self._x("INSERT INTO suppressed VALUES (?,?,?,?)", (zone, rule, reason, iso(now)))

    # ---------- alert frequency (chosen by each supervisor) ----------
    def frequency(self, phone: str) -> str | None:
        rows = self._all("SELECT frequency FROM preferences WHERE phone=?", (phone,))
        return rows[0]["frequency"] if rows else None

    def set_frequency(self, phone: str, frequency: str, now: datetime):
        self._x("INSERT INTO preferences (phone, frequency, updated_at, last_summary_at) VALUES (?,?,?,?) "
                "ON CONFLICT(phone) DO UPDATE SET frequency=excluded.frequency, updated_at=excluded.updated_at, "
                "last_summary_at=excluded.last_summary_at", (phone, frequency, iso(now), iso(now)))

    def last_summary_at(self, phone: str) -> datetime | None:
        rows = self._all("SELECT last_summary_at FROM preferences WHERE phone=?", (phone,))
        return parse(rows[0]["last_summary_at"]) if rows else None

    def touch_summary(self, phone: str, now: datetime):
        self._x("UPDATE preferences SET last_summary_at=? WHERE phone=?", (iso(now), phone))

    def add_batched(self, incident_id: int, phone: str, role: str, now: datetime):
        self._x("INSERT INTO batched (incident_id, phone, role, created_at) VALUES (?,?,?,?)",
                (incident_id, phone, role, iso(now)))

    def pending_batched(self, phone: str):
        return self._all("SELECT b.incident_id, b.created_at, i.zone, i.rule, i.detail, i.status "
                         "FROM batched b JOIN incidents i ON i.id = b.incident_id "
                         "WHERE b.phone=? AND b.sent_at IS NULL ORDER BY b.created_at", (phone,))

    def mark_batched_sent(self, phone: str, now: datetime):
        self._x("UPDATE batched SET sent_at=? WHERE phone=? AND sent_at IS NULL", (iso(now), phone))

    def phones_with_pending_batches(self) -> list[str]:
        return [r["phone"] for r in self._all("SELECT DISTINCT phone FROM batched WHERE sent_at IS NULL")]

    def frequencies(self) -> dict[str, str]:
        return {r["phone"]: r["frequency"] for r in self._all("SELECT phone, frequency FROM preferences")}

    # ---------- metrics ----------
    def metrics(self, time_scale: float = 1.0) -> dict:
        closed = self._all("SELECT status FROM incidents WHERE status IN ('resolved','false_alert')")
        false_n = sum(1 for r in closed if r["status"] == "false_alert")
        precision = (len(closed) - false_n) / len(closed) if closed else None

        ack_minutes = []
        for r in self._all("SELECT created_at, acked_at FROM incidents WHERE acked_at IS NOT NULL AND pushed=1"):
            ack_minutes.append((parse(r["acked_at"]) - parse(r["created_at"])).total_seconds() * time_scale / 60)

        per_sup = self._all("SELECT role, shift_key, COUNT(*) AS n FROM messages WHERE kind='red' "
                            "GROUP BY role, shift_key ORDER BY shift_key, role")
        supp = self._all("SELECT reason, COUNT(*) AS n FROM suppressed GROUP BY reason")
        return {
            "alert_precision": None if precision is None else round(precision, 3),
            "target_precision": 0.8,
            "median_minutes_to_ack": round(statistics.median(ack_minutes), 2) if ack_minutes else None,
            "target_median_minutes_to_ack": 10,
            "red_per_supervisor_per_shift": [dict(r) for r in per_sup],
            "soft_cap_per_shift": 8,
            "suppressed_by_reason": {r["reason"]: r["n"] for r in supp},
            "alert_frequency_by_phone": {"*" * max(0, len(p) - 4) + p[-4:]: f  # last 4 digits only
                                         for p, f in self.frequencies().items()},
            "waiting_for_summary": self._all("SELECT COUNT(*) AS n FROM batched WHERE sent_at IS NULL")[0]["n"],
            "incidents_by_status": {r["status"]: r["n"] for r in
                                    self._all("SELECT status, COUNT(*) AS n FROM incidents GROUP BY status")},
        }

    def set_facts(self, incident_id: int, facts: dict | None):
        if facts:
            self._x("UPDATE incidents SET facts=? WHERE id=?", (json.dumps(facts), incident_id))

    def facts(self, inc) -> dict | None:
        return json.loads(inc["facts"]) if inc["facts"] else None

    # ---------- notes (knowledge base) ----------
    def add_note(self, incident_id: int, phone: str, text: str, now: datetime):
        self._x("INSERT INTO notes (incident_id, phone, text, at) VALUES (?,?,?,?)",
                (incident_id, phone, text.strip()[:300], iso(now)))

    def past_fixes(self, zone: str, rule: str, limit: int = 5):
        """Closed alerts of this zone and rule that have a supervisor note, newest first."""
        return self._all(
            "SELECT i.id, i.zone, i.rule, i.created_at, i.closed_at, i.status, n.text FROM incidents i "
            "JOIN notes n ON n.incident_id = i.id WHERE i.zone=? AND i.rule=? AND i.status='resolved' "
            "ORDER BY i.created_at DESC LIMIT ?", (zone, rule, limit))

    def latest_incident_for_phone(self, phone: str) -> int | None:
        rows = self._all("SELECT incident_id FROM messages WHERE phone=? AND incident_id IS NOT NULL "
                         "ORDER BY sent_at DESC LIMIT 1", (phone,))
        return rows[0]["incident_id"] if rows else None

    def live_incidents_for_phone(self, phone: str):
        return self._all(
            "SELECT DISTINCT i.* FROM incidents i JOIN messages m ON m.incident_id = i.id "
            "WHERE m.phone=? AND i.status IN ('open','acknowledged') ORDER BY i.id DESC", (phone,))

    # ---------- verdicts (learning loop) ----------
    def unreviewed_responses(self, since: datetime, limit: int = 10):
        return self._all(
            "SELECT i.* FROM incidents i LEFT JOIN verdicts v ON v.incident_id = i.id "
            "WHERE v.incident_id IS NULL AND i.status IN ('resolved','false_alert') AND i.created_at >= ? "
            "ORDER BY i.id LIMIT ?", (iso(since), limit))

    def add_verdict(self, inc, verdict: str, reviewer: str, now: datetime):
        self._x("INSERT OR REPLACE INTO verdicts (incident_id, zone, rule, response, verdict, reviewer, at) "
                "VALUES (?,?,?,?,?,?,?)", (inc["id"], inc["zone"], inc["rule"], inc["status"], verdict,
                                           reviewer, iso(now)))

    def verdicts_since(self, since: datetime):
        return self._all("SELECT * FROM verdicts WHERE at >= ?", (iso(since),))

    # ---------- proposals and overrides ----------
    def add_proposal(self, zone, rule, kind, param, old, new, evidence, source, now) -> int:
        cur = self._x("INSERT INTO proposals (zone, rule, kind, param, old_value, new_value, evidence, source, "
                      "status, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (zone, rule, kind, param, old, new, evidence, source, "pending", iso(now)))
        return cur.lastrowid

    def proposal(self, pid: int):
        rows = self._all("SELECT * FROM proposals WHERE id=?", (pid,))
        return rows[0] if rows else None

    def open_proposal(self, zone: str, rule: str, kind: str):
        rows = self._all("SELECT * FROM proposals WHERE zone=? AND rule=? AND kind=? AND status IN "
                         "('pending','approved') ORDER BY id DESC LIMIT 1", (zone, rule, kind))
        return rows[0] if rows else None

    def decide_proposal(self, pid: int, status: str, who: str, now: datetime):
        self._x("UPDATE proposals SET status=?, decided_by=?, decided_at=? WHERE id=?", (status, who, iso(now), pid))

    def set_override(self, zone, rule, param, value, pid):
        self._x("INSERT OR REPLACE INTO overrides (zone, rule, param, value, proposal_id) VALUES (?,?,?,?,?)",
                (zone, rule, param, value, pid))

    def clear_override(self, zone, rule, param):
        self._x("DELETE FROM overrides WHERE zone=? AND rule=? AND param=?", (zone, rule, param))

    def override(self, zone: str, rule: str, param: str) -> int | None:
        rows = self._all("SELECT value FROM overrides WHERE zone=? AND rule=? AND param=?", (zone, rule, param))
        return rows[0]["value"] if rows else None
