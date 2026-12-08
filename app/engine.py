"""The alert filter. Sensor readings go in, at most a few useful WhatsApp messages come out.

Pipeline for every reading:
  0. normalise         every sensor becomes (zone, kind, value, time)
  1. outside shift?    05:00 to 07:00 is ignored
  2. scheduled break?  timers reset, nothing alerts, excluded from KPIs
  3. persistence       R1 below plan 15 min, R2 foreign apron 5 min, R3 empty 3 min, R4 phone at once
                       (dips under the 10 minute bathroom grace never reach R1)
  4. pause             zone paused for 30 min after a supervisor replies 4 (Pause alerts 30 min)
  5. de-duplication    one live incident per zone and rule; 30 min cooldown before a repeat
  6. soft cap          8 Red per supervisor per shift; past it only critical rules (R3, R4) are pushed,
                       the rest are kept for the hourly digest
  7. routing           every supervisor of the zone whose profile takes Red
  8. escalation        no ack in 10 min -> shift in charge, 20 min -> plant manager

Replies on WhatsApp: 1 Working on it, 2 Resolved, 3 False alert, 4 Pause alerts 30 min,
5 Translate (the same alert in English, Hindi and Marathi; the alert does not change).

AI (optional, NLU_PROVIDER=anthropic): a message the fixed commands cannot read goes to nlu.py, which only
classifies it. Alert actions are never executed from AI output; the supervisor confirms with the number.

Alert frequency: each supervisor chooses on WhatsApp how often non critical alerts reach them
(freq instant | hourly | daily | weekly). Critical rules (R3 zone empty, R4 phone on the floor)
always arrive at once; R1 and R2 wait for that supervisor's summary.
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from . import i18n, nlu
from .config import Settings
from .store import Store, parse
from .whatsapp import WhatsAppClient

log = logging.getLogger("engine")

TEMPLATE_RED = "floor_alert_red"
TEMPLATE_ESCALATION = "floor_alert_escalation"
TEMPLATE_DIGEST = "floor_hourly_digest"
TEMPLATE_SUMMARY = "floor_alert_summary"

# frequency -> configured minutes between summaries (0 = every alert at once)
FREQUENCIES = {"instant": 0, "hourly": 60, "daily": 1440, "weekly": 10080}
FREQUENCY_ALIASES = {
    "instant": "instant", "now": "instant", "immediate": "instant", "immediately": "instant", "direct": "instant",
    "directly": "instant", "live": "instant", "realtime": "instant", "real-time": "instant",
    "hourly": "hourly", "hour": "hourly", "1h": "hourly",
    "daily": "daily", "day": "daily", "once a day": "daily",
    "weekly": "weekly", "week": "weekly", "once a week": "weekly",
}
SUMMARY_TITLES = {"hourly": "Hourly summary", "daily": "Daily summary", "weekly": "Weekly summary"}
MAX_SUMMARY_ITEMS = 10
HELP_TEXT = (
    "Commands:\n"
    "1 to 5: act on the latest alert (1 Working on it, 2 Resolved, 3 False alert, 4 Pause alerts 30 min, "
    "5 Translate)\n"
    "status: live headcount for your zones\n"
    "freq: see or change how often alerts reach you (freq instant, hourly, daily or weekly)\n"
    "summary: get the alerts waiting for your summary right now\n"
    "You can also write in your own words."
)

ACTIONS = {"ACK": "working_on_it", "RES": "resolve", "FALSE": "false_alert", "HOLD": "pause",
           "TR": "translate"}
ACTION_NUMBERS = {"ACK": 1, "RES": 2, "FALSE": 3, "HOLD": 4, "TR": 5}
ACTION_NAMES = {"ACK": "Working on it", "RES": "Resolved", "FALSE": "False alert",
                "HOLD": "Pause alerts 30 min", "TR": "Translate"}
UNKNOWN = object()  # marker: the fixed commands did not understand the message


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class Sample:
    at: datetime
    count: int
    plan: int
    in_break: bool


@dataclass
class ZoneState:
    count: int | None = None
    below_since: datetime | None = None
    empty_since: datetime | None = None
    apron_since: datetime | None = None
    apron_color: str | None = None
    hold_until: datetime | None = None
    samples: list[Sample] = field(default_factory=list)


class Engine:
    def __init__(self, settings: Settings, store: Store, wa: WhatsAppClient, clock=utcnow,
                 interpreter: nlu.Interpreter | None = None):
        self.s = settings
        self.nlu = interpreter if interpreter is not None else nlu.from_env()
        self.store = store
        self.wa = wa
        self.clock = clock
        self.zones = {zid: ZoneState() for zid in settings.zones}
        self.last_digest_at: datetime | None = None
        self.demo_anchor: datetime | None = None  # first event seen, when DEMO_START_TIME is set
        self.lock = threading.RLock()

    # ------------------------------------------------------------------ helpers
    def _mins_between(self, a: datetime, b: datetime) -> float:
        """Elapsed configured minutes between two instants (accounts for time_scale)."""
        return (b - a).total_seconds() * self.s.time_scale / 60

    def _fmt_time(self, now: datetime) -> str:
        if self.s.demo_start:
            # Demo clock: DEMO_START_TIME at the first event, then configured minutes from there, so the
            # times on screen match the forced shift instead of the real time in India.
            anchor = self.demo_anchor or now
            base = datetime(2000, 1, 1, self.s.demo_start.hour, self.s.demo_start.minute)
            return (base + timedelta(minutes=self._mins_between(anchor, now))).strftime("%I:%M %p").lstrip("0")
        return self.s.local(now).strftime("%I:%M %p").lstrip("0")

    def _param(self, zid: str, rule: str, param: str) -> int:
        """A rule setting for one zone, from plant.yaml."""
        if param == "escalate_after":
            return int(self.s.escalation[0]["after_minutes"])
        return int(self.s.rules[rule].get(param, 0) or 0)

    def _suppress(self, zone: str, rule: str, reason: str, now: datetime) -> dict:
        self.store.log_suppressed(zone, rule, reason, now)
        return {"zone": zone, "rule": rule, "result": "suppressed", "reason": reason}

    # ------------------------------------------------------------------ input
    def ingest(self, event: dict) -> list[dict]:
        """event = {"zone": "Z2", "type": "headcount"|"apron"|"phone", ...}"""
        with self.lock:
            now = self.clock()
            self.demo_anchor = self.demo_anchor or now
            zid = event.get("zone")
            if zid not in self.zones:
                return [{"result": "rejected", "reason": f"unknown zone {zid}"}]
            shift = self.s.current_shift(now)
            if not shift:
                return [{"zone": zid, "result": "ignored", "reason": "outside tracked shifts"}]

            st = self.zones[zid]
            zone = self.s.zones[zid]
            on_break = self.s.in_break(now)
            kind = event.get("type")

            if kind == "headcount":
                count = int(event["count"])
                st.count = count
                st.samples.append(Sample(now, count, zone.planned_headcount, on_break))
                if on_break:
                    st.below_since = st.empty_since = None
                    return [self._suppress(zid, "R1", "scheduled_break", now)] if count < zone.planned_headcount else []
                st.below_since = (st.below_since or now) if count < zone.planned_headcount else None
                st.empty_since = (st.empty_since or now) if count == 0 else None
                if count >= zone.planned_headcount:
                    self._auto_clear(zid, "R1", now)
                if count > 0:
                    self._auto_clear(zid, "R3", now)
                return self._evaluate_headcount(zid, now)

            if kind == "apron":
                color = (event.get("color") or "").lower()
                foreign = bool(event.get("present", True)) and color and color != zone.apron
                if on_break or not foreign:
                    st.apron_since = None
                    if not foreign:
                        self._auto_clear(zid, "R2", now)
                    return []
                st.apron_since = st.apron_since or now
                st.apron_color = color
                need = self._param(zid, "R2", "min_minutes")
                if self._mins_between(st.apron_since, now) >= need:
                    detail = f"{color.capitalize()} apron in {zone.apron} zone for {need}+ min"
                    facts = {"color": color, "zone_apron": zone.apron, "minutes": need}
                    return [self._fire(zid, "R2", detail, now, facts)]
                return []

            if kind == "phone":
                if on_break:
                    return [self._suppress(zid, "R4", "scheduled_break", now)]
                cam = event.get("camera", "camera")
                return [self._fire(zid, "R4", f"Phone detected on floor, {cam}", now, {"camera": cam})]

            return [{"result": "rejected", "reason": f"unknown type {kind}"}]

    def _evaluate_headcount(self, zid: str, now: datetime) -> list[dict]:
        st, zone = self.zones[zid], self.s.zones[zid]
        out = []
        if st.empty_since and self._mins_between(st.empty_since, now) >= self.s.rules["R3"]["min_minutes"]:
            out.append(self._fire(zid, "R3", f"Zone empty during shift, 0 of {zone.planned_headcount}", now,
                                  {"plan": zone.planned_headcount}))
            return out  # R3 takes over; do not also send R1 for the same empty zone
        if st.below_since:
            need = max(self._param(zid, "R1", "min_minutes"), self.s.filters["bathroom_grace_minutes"])
            if self._mins_between(st.below_since, now) >= need:
                detail = f"Headcount {st.count} of {zone.planned_headcount} planned for {int(need)}+ min"
                out.append(self._fire(zid, "R1", detail, now,
                                      {"count": st.count, "plan": zone.planned_headcount, "minutes": int(need)}))
        return out

    def _auto_clear(self, zid: str, rule: str, now: datetime):
        """Condition is gone. An unacknowledged incident closes quietly so nobody is escalated for nothing."""
        inc = self.store.active_incident(zid, rule)
        if inc and inc["status"] == "open":
            self.store.update_incident(inc["id"], status="auto_cleared", closed_at=now)

    # ------------------------------------------------------------------ firing
    def _fire(self, zid: str, rule: str, detail: str, now: datetime, facts: dict | None = None) -> dict:
        st, zone = self.zones[zid], self.s.zones[zid]
        f = self.s.filters

        if st.hold_until and now < st.hold_until:
            return self._suppress(zid, rule, "emergency_hold", now)

        if self.store.active_incident(zid, rule):
            return self._suppress(zid, rule, "incident_already_open", now)

        last = self.store.last_incident(zid, rule)
        if last and self._mins_between(parse(last["created_at"]), now) < f["cooldown_minutes"]:
            return self._suppress(zid, rule, "cooldown", now)

        shift_key = self.s.shift_key(now)
        critical = bool(self.s.rules[rule].get("critical"))
        targets, held_for, batched_for = [], [], []
        for role in zone.supervisors:
            if not self.s.profiles.get(role, {}).get("red", True):
                continue
            if not self.s.phone_for_role(role):
                continue  # role not mapped in contacts.yaml: nobody to send to
            if critical:
                targets.append(role)  # critical rules ignore the cap and the chosen frequency
                continue
            phone = self.s.phone_for_role(role)
            if self.store.red_count(role, shift_key) >= f["soft_cap_red_per_shift"]:
                held_for.append(role)
            elif phone and self.frequency_for(phone) != "instant":
                batched_for.append(role)
            else:
                targets.append(role)

        pushed = bool(targets)
        inc_id = self.store.create_incident(zid, rule, detail, shift_key, now, pushed=pushed)
        self.store.set_facts(inc_id, facts)
        shift_label = self.s.current_shift(now).label
        sent_to: dict[str, str] = {}  # phone -> message id; one phone playing two roles gets one message
        for role in targets:
            phone = self.s.phone_for_role(role)
            if not phone:
                log.warning("No phone for role %s", role)
                continue
            if phone in sent_to:
                self.store.log_message(f"{sent_to[phone]}#{role}", inc_id, role, phone, "red", shift_key, now)
                continue
            wamid = self.wa.send_template(
                phone, TEMPLATE_RED,
                [rule, detail, zone.name, shift_label, self._fmt_time(now)],
                [f"ACK|{inc_id}", f"RES|{inc_id}", f"FALSE|{inc_id}", f"HOLD|{inc_id}", f"TR|{inc_id}"],
            )
            sent_to[phone] = wamid
            self.store.log_message(wamid, inc_id, role, phone, "red", shift_key, now)
        batched_phones = set()
        for role in batched_for:
            phone = self.s.phone_for_role(role)
            if phone in sent_to or phone in batched_phones:
                continue  # this phone already has it, through another role
            batched_phones.add(phone)
            self.store.add_batched(inc_id, phone, role, now)
        if pushed:
            result = "sent"
        elif batched_phones:
            result = "batched_for_summary"  # stays open, goes out in the supervisor's next summary
        else:
            result = "held_over_cap"
            self.store.update_incident(inc_id, status="held")  # over soft cap: goes into the hourly digest
        return {"zone": zid, "rule": rule, "result": result,
                "incident": inc_id, "to": targets, "held_for": held_for, "batched_for": batched_for}

    # ------------------------------------------------------------------ periodic
    def tick(self) -> list[dict]:
        """Run every few seconds: escalation, hold expiry, hourly digest."""
        with self.lock:
            now = self.clock()
            out = []
            for inc in self.store.open_unacked_pushed():
                age = self._mins_between(parse(inc["created_at"]), now)
                for esc in self.s.escalation:
                    if esc["step"] > inc["escalation_step"] and age >= self._esc_after(inc, esc):
                        out.append(self._escalate(inc, esc, now))
            for st in self.zones.values():
                if st.hold_until and now >= st.hold_until:
                    st.hold_until = None
            out += self._maybe_digest(now)
            out += self._due_summaries(now)
            return out

    def _esc_after(self, inc, esc: dict) -> int:
        """Minutes before this escalation step."""
        return int(esc["after_minutes"])

    def _escalate(self, inc, esc: dict, now: datetime) -> dict:
        zone = self.s.zones[inc["zone"]]
        phone = self.s.phone_for_role(esc["role"])
        sup_names = ", ".join(self.s.name_for_role(r) for r in zone.supervisors)
        if phone:
            wamid = self.wa.send_template(
                phone, TEMPLATE_ESCALATION,
                [esc["step"], self.s.rules[inc["rule"]]["name"], zone.name, self._esc_after(inc, esc), sup_names],
                [f"ACK|{inc['id']}", f"RES|{inc['id']}", f"TR|{inc['id']}"],
            )
            self.store.log_message(wamid, inc["id"], esc["role"], phone, "escalation", inc["shift_key"], now)
        self.store.update_incident(inc["id"], escalation_step=esc["step"])
        return {"incident": inc["id"], "result": "escalated", "step": esc["step"], "to": esc["role"]}

    def force_digest(self) -> list[dict]:
        """Send the hourly digest right now (demo helper)."""
        with self.lock:
            now = self.clock()
            if self.last_digest_at is None:
                self.last_digest_at = now - self.s.minutes(60)
            return self._digest(self.last_digest_at, now)

    def _maybe_digest(self, now: datetime) -> list[dict]:
        if not self.s.filters.get("hourly_digest_auto", True):
            return []
        period = self.s.minutes(60)
        if self.last_digest_at is None:
            self.last_digest_at = now
            return []
        if now - self.last_digest_at < period:
            return []
        return self._digest(self.last_digest_at, now)

    def _digest(self, start: datetime, now: datetime) -> list[dict]:
        self.last_digest_at = now
        shift = self.s.current_shift(now)
        if not shift:
            return []
        out = []
        label = f"{self._fmt_time(start)} to {self._fmt_time(now)}"
        for zid, zone in self.s.zones.items():
            st = self.zones[zid]
            samples = [x for x in st.samples if start <= x.at < now]
            st.samples = [x for x in st.samples if x.at >= now]
            a1, a2 = self.digest_numbers(samples)
            if a1 is None:
                continue
            reds = len(self.store.incidents_between(zid, start, now))
            phones_done = set()
            for role in zone.supervisors:
                if not self.s.profiles.get(role, {}).get("hourly_digest"):
                    continue
                phone = self.s.phone_for_role(role)
                if not phone or phone in phones_done:
                    continue
                phones_done.add(phone)
                wamid = self.wa.send_template(phone, TEMPLATE_DIGEST,
                                              [zone.name, label, a1, zone.planned_headcount, a2, reds])
                self.store.log_message(wamid, None, role, phone, "digest", self.s.shift_key(now), now)
                out.append({"zone": zid, "result": "digest", "to": role, "A1": a1, "A2": a2, "red": reds})
        return out

    # ------------------------------------------------------------------ alert frequency
    def frequency_for(self, phone: str) -> str:
        """The supervisor's own choice, else the profile default of their first role, else instant."""
        chosen = self.store.frequency(phone)
        if chosen:
            return chosen
        for role in self.s.roles_for_phone(phone):
            freq = self.s.profiles.get(role, {}).get("frequency")
            if freq in FREQUENCIES:
                return freq
        return "instant"

    def _due_summaries(self, now: datetime) -> list[dict]:
        out = []
        for phone in self.store.phones_with_pending_batches():
            freq = self.frequency_for(phone)
            period = FREQUENCIES[freq]
            pending = self.store.pending_batched(phone)
            last = self.store.last_summary_at(phone) or parse(pending[0]["created_at"])
            if period == 0 or now - last >= self.s.minutes(period):
                r = self._send_summary(phone, now, SUMMARY_TITLES.get(freq, "Summary"))
                if r:
                    out.append(r)
        return out

    def send_summaries_now(self) -> list[dict]:
        """Send every waiting summary at once (demo helper)."""
        with self.lock:
            now = self.clock()
            return [r for p in self.store.phones_with_pending_batches()
                    if (r := self._send_summary(p, now, "Summary"))]

    def _send_summary(self, phone: str, now: datetime, title: str) -> dict | None:
        rows = self.store.pending_batched(phone)
        if not rows:
            return None
        states = {"open": "still open", "acknowledged": "acknowledged", "resolved": "resolved",
                  "false_alert": "marked false", "auto_cleared": "cleared on its own", "held": "on hold"}
        items = []
        for r in rows[:MAX_SUMMARY_ITEMS]:
            zone = self.s.zones[r["zone"]].name
            at = self._fmt_time(parse(r["created_at"]))
            items.append(f"#{r['incident_id']} {r['rule']} {zone}, {r['detail']}, at {at}, "
                         f"{states.get(r['status'], r['status'])}")
        if len(rows) > MAX_SUMMARY_ITEMS:
            items.append(f"and {len(rows) - MAX_SUMMARY_ITEMS} more")
        since = self._fmt_time(parse(rows[0]["created_at"]))
        # Meta template parameters cannot hold line breaks, so items are joined with " ; "
        wamid = self.wa.send_template(phone, TEMPLATE_SUMMARY, [title, len(rows), since, " ; ".join(items)])
        shift_key = self.s.shift_key(now)
        for r in rows:  # lets the supervisor act on these incidents with "1 <id>"
            self.store.log_message(f"{wamid}#{r['incident_id']}", r["incident_id"], "summary", phone,
                                   "summary", shift_key, now)
        self.store.mark_batched_sent(phone, now)
        if self.store.frequency(phone) is None:
            self.store.set_frequency(phone, self.frequency_for(phone), now)
        else:
            self.store.touch_summary(phone, now)
        return {"result": "summary", "to": phone, "count": len(rows), "title": title}

    def digest_numbers(self, samples: list[Sample]) -> tuple[float | None, int]:
        """A1 = average headcount, A2 = minutes below plan net of breaks and of dips under the grace window."""
        working = [x for x in samples if not x.in_break]
        if not working:
            return None, 0
        a1 = round(sum(x.count for x in working) / len(working), 1)
        grace = self.s.filters["bathroom_grace_minutes"]
        a2, run_start, run_end = 0.0, None, None
        for x in samples:
            below = (not x.in_break) and x.count < x.plan
            if below:
                run_start = run_start or x.at
                run_end = x.at
            elif run_start:
                length = self._mins_between(run_start, x.at)
                a2 += length if length >= grace else 0
                run_start = run_end = None
        if run_start and run_end:
            length = self._mins_between(run_start, run_end)
            a2 += length if length >= grace else 0
        return a1, int(round(a2))

    # ------------------------------------------------------------------ buttons
    def handle_button(self, payload: str, phone: str) -> dict:
        """payload like 'ACK|12' from a quick reply button."""
        with self.lock:
            now = self.clock()
            try:
                code, raw_id = payload.split("|", 1)
                inc_id = int(raw_id)
            except ValueError:
                return {"result": "ignored", "reason": "bad payload"}
            inc = self.store.incident(inc_id)
            if not inc or code not in ACTIONS:
                return {"result": "ignored", "reason": "unknown incident or action"}
            if phone not in self.store.recipients(inc_id):
                return {"result": "ignored", "reason": "sender never received this incident"}

            self.store.log_action(inc_id, ACTIONS[code], phone, now)
            zone = self.s.zones[inc["zone"]]
            who = ", ".join(dict.fromkeys(self.s.name_for_role(r) for r in self.s.roles_for_phone(phone))) or phone
            age = self._mins_between(parse(inc["created_at"]), now)

            if code == "TR":
                # Translate changes nothing: the alert stays as it is and 1 to 4 still work afterwards
                reply = i18n.translations(inc_id, inc["rule"], zone.name, inc["detail"], self.store.facts(inc))
            elif code == "ACK":
                if inc["status"] != "open":
                    reply = f"Already {inc['status'].replace('_', ' ')}."
                else:
                    self.store.update_incident(inc_id, status="acknowledged", acked_at=now, acked_by=who)
                    reply = f"Got it. {who} is working on it ({age:.0f} min after the alert). Escalation stopped."
            elif code == "RES":
                self.store.update_incident(inc_id, status="resolved", closed_at=now,
                                           acked_at=inc["acked_at"] or now, acked_by=inc["acked_by"] or who)
                reply = f"Closed. {inc['rule']} in {zone.name} resolved in {age:.0f} min."
            elif code == "FALSE":
                self.store.update_incident(inc_id, status="false_alert", closed_at=now,
                                           acked_at=inc["acked_at"] or now, acked_by=inc["acked_by"] or who)
                reply = "Marked as false alert. Thank you, this is used to tune the detection."
            else:  # HOLD
                self.zones[inc["zone"]].hold_until = now + self.s.minutes(self.s.filters["emergency_hold_minutes"])
                self.store.update_incident(inc_id, status="held", closed_at=now,
                                           acked_at=inc["acked_at"] or now, acked_by=inc["acked_by"] or who)
                reply = (f"Alerts paused. {zone.name} alerts are paused for "
                         f"{self.s.filters['emergency_hold_minutes']} min.")

            wamid = self.wa.send_text(phone, reply)  # free form is fine: the tap opened the 24 hour window
            self.store.log_message(wamid, inc_id, "reply", phone, "reply", inc["shift_key"], now)
            return {"incident": inc_id, "result": ACTIONS[code], "by": who, "reply": reply}

    def handle_reply_text(self, text: str, phone: str) -> dict | None:
        """Numbered replies for providers without buttons (Twilio Sandbox).

        '1' acts on the newest live incident sent to this phone; '1 12' or 'ack 12' targets incident 12.
        1 Working on it, 2 Resolved, 3 False alert, 4 Pause alerts 30 min, 5 Translate.
        """
        words = text.strip().lower().replace("#", " ").split()
        if not words:
            return None
        aliases = {"1": "ACK", "ack": "ACK", "acknowledge": "ACK", "2": "RES", "resolved": "RES", "resolve": "RES",
                   "3": "FALSE", "false": "FALSE", "4": "HOLD", "pause": "HOLD", "hold": "HOLD",
                   "5": "TR", "translate": "TR"}
        code = aliases.get(words[0])
        if not code:
            return self.handle_text(text, phone)
        inc_id = next((int(w) for w in words[1:] if w.isdigit()), None)
        if inc_id is None:
            inc_id = self.store.latest_live_incident_for_phone(phone)
            if inc_id is None:
                self.wa.send_text(phone, "There is no open alert to act on.")
                return {"result": "ignored", "reason": "no live incident for phone"}
        return self.handle_button(f"{code}|{inc_id}", phone)

    def handle_text(self, text: str, phone: str) -> dict | None:
        """Supervisor and leader commands typed on WhatsApp. Anything the fixed commands cannot read goes to
        the AI fallback (when it is on), outside the engine lock."""
        t = " ".join(text.strip().lower().split())
        if not t or t.startswith("join "):
            return None  # empty, or the Twilio Sandbox join code
        with self.lock:
            if not self.s.roles_for_phone(phone):
                return None  # strangers get no answer at all, and never reach the AI
            result = self._command(t, text.strip(), phone)
        if result is not UNKNOWN:
            return result
        return self._ai_fallback(text.strip(), phone)

    def _command(self, t: str, raw: str, phone: str):
        """Run one fixed command. Returns UNKNOWN (and sends nothing) if the text is not a command."""
        words = t.split()
        roles = set(self.s.roles_for_phone(phone))
        now = self.clock()
        if t in {"status", "headcount"}:
            lines = []
            for zid, zone in self.s.zones.items():
                if roles & set(zone.supervisors) or roles & {"shift_in_charge", "plant_manager"}:
                    c = self.zones[zid].count
                    lines.append(f"{zone.name}: {'no data' if c is None else c} of {zone.planned_headcount}")
            reply = "\n".join(lines) or "You are not assigned to a zone."
            self.wa.send_text(phone, reply)
            return {"result": "status_reply", "reply": reply}

        if words[0] in {"freq", "frequency", "alerts", "settings", "setting"}:
            choice = " ".join(words[1:])
            if not choice:
                reply = (f"Your alert frequency: {self.frequency_for(phone)}.\n"
                         "Change it by replying: freq instant, freq hourly, freq daily or freq weekly.\n"
                         "Critical alerts (zone empty, phone on the floor) always arrive at once.")
                self.wa.send_text(phone, reply)
                return {"result": "frequency_shown", "frequency": self.frequency_for(phone)}
            freq = FREQUENCY_ALIASES.get(choice)
            if not freq:
                if self.nlu.enabled:
                    return UNKNOWN  # e.g. "freq har do ghante": let the AI try
                reply = "Sorry, I did not get that. Reply freq instant, freq hourly, freq daily or freq weekly."
                self.wa.send_text(phone, reply)
                return {"result": "frequency_unknown", "text": choice}
            self.store.set_frequency(phone, freq, now)
            if freq == "instant":
                reply = "Done. Alert frequency: instant. Every alert reaches you as it happens."
            else:
                reply = (f"Done. Alert frequency: {freq}.\n"
                         "Critical alerts (zone empty, phone on the floor) still arrive at once. "
                         f"Headcount and apron alerts will come together in one {freq} summary.\n"
                         "Reply summary any time to get it now.")
            self.wa.send_text(phone, reply)
            sent = self._send_summary(phone, now, "Summary") if freq == "instant" else None
            return {"result": "frequency_set", "frequency": freq, "flushed": bool(sent)}

        if t in {"summary", "summary now"}:
            r = self._send_summary(phone, now, "Summary")
            if not r:
                self.wa.send_text(phone, "Nothing is waiting for your summary.")
                return {"result": "summary_empty"}
            return r

        if t in {"help", "menu", "commands", "?"}:
            self.wa.send_text(phone, HELP_TEXT)
            return {"result": "help"}

        return UNKNOWN

    # ------------------------------------------------------------------ AI fallback
    def _ai_fallback(self, text: str, phone: str) -> dict:
        with self.lock:
            if not self.nlu.enabled or not self.nlu.allow(phone):
                self.wa.send_text(phone, "Sorry, I did not get that. Reply help to see what I can do.")
                return {"result": "unknown_command", "text": text.lower()}
            live = self.store.live_incidents_for_phone(phone)
            open_alerts = [{"id": r["id"], "rule": r["rule"], "zone": self.s.zones[r["zone"]].name} for r in live]

        res = self.nlu.interpret(text, open_alerts)  # network call, outside the lock

        with self.lock:
            meta = {"ai_intent": res.intent, "ai_confidence": res.confidence}
            if res.error or res.intent == "unknown":
                self.wa.send_text(phone, "Sorry, I did not get that. Reply help to see what I can do.")
                return {"result": "unknown_command", **meta}

            if res.intent in nlu.ALERT_INTENTS:
                code = nlu.ALERT_INTENTS[res.intent]
                num = ACTION_NUMBERS[code]
                if not open_alerts:
                    self.wa.send_text(phone, "There is no open alert to act on.")
                    return {"result": "ignored", "reason": "no live incident for phone", **meta}
                inc_id = res.incident_id
                if inc_id is None and not res.invalid_incident and len(open_alerts) == 1:
                    inc_id = open_alerts[0]["id"]
                if inc_id is None:
                    # never guess: a named alert that is not theirs, or more than one open alert
                    listing = ", ".join(f"#{a['id']} {a['rule']} {a['zone']}" for a in open_alerts[:5])
                    self.wa.send_text(phone, f"Which alert? Reply {num} followed by the alert number. "
                                             f"Open alerts: {listing}.")
                    return {"result": "ai_asked_which", "action": code, **meta}
                alert = next(a for a in open_alerts if a["id"] == inc_id)
                self.wa.send_text(phone, f"I understood: {ACTION_NAMES[code]} for alert #{inc_id} "
                                         f"({self.s.rules[alert['rule']]['name']}, {alert['zone']}). "
                                         f"Reply {num} {inc_id} to confirm.")
                return {"result": "ai_confirm_requested", "action": code, "incident": inc_id, **meta}

            if res.intent == "translate":
                inc_id = res.incident_id or (open_alerts[0]["id"] if open_alerts else
                                             self.store.latest_incident_for_phone(phone))
                if inc_id is None:
                    self.wa.send_text(phone, "There is no alert to translate yet.")
                    return {"result": "ignored", "reason": "nothing to translate", **meta}
                return {**self.handle_button(f"TR|{inc_id}", phone), **meta}

            command = {"status": "status", "summary": "summary", "help": "help", "show_frequency": "freq",
                       "set_frequency": f"freq {res.value}"}[res.intent]
            out = self._command(command, command, phone)
            if out is UNKNOWN:
                self.wa.send_text(phone, "Sorry, I did not get that. Reply help to see what I can do.")
                return {"result": "unknown_command", **meta}
            return {**out, **meta}
