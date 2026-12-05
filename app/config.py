"""Loads plant.yaml, contacts.yaml and .env into one Settings object."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent


def _hhmm(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


@dataclass
class Shift:
    id: int
    label: str
    start: time
    end: time

    def contains(self, t: time) -> bool:
        if self.start < self.end:
            return self.start <= t < self.end
        return t >= self.start or t < self.end  # crosses midnight

    def start_datetime(self, local_now: datetime) -> datetime:
        """Start of the shift instance that contains local_now."""
        start = local_now.replace(hour=self.start.hour, minute=self.start.minute, second=0, microsecond=0)
        if start > local_now:
            start -= timedelta(days=1)
        return start


@dataclass
class Zone:
    id: str
    name: str
    apron: str
    planned_headcount: int
    supervisors: list[str]


@dataclass
class Settings:
    tz: ZoneInfo
    shifts: list[Shift]
    breaks: dict[int, list[tuple[time, int]]]
    zones: dict[str, Zone]
    profiles: dict[str, dict]
    escalation: list[dict]
    rules: dict[str, dict]
    filters: dict
    time_scale: float
    people: dict[str, dict] = field(default_factory=dict)
    roles: dict[str, str] = field(default_factory=dict)
    # env
    phone_number_id: str = ""
    access_token: str = ""
    api_version: str = "v23.0"
    verify_token: str = ""
    app_secret: str = ""
    ingest_api_key: str = ""
    dry_run: bool = True
    force_shift: int | None = None
    demo_start: time | None = None  # DEMO_START_TIME: clock shown in messages starts here at the first event

    # ---------- time helpers ----------
    def minutes(self, m: float) -> timedelta:
        """A configured duration in minutes, shortened by time_scale for demos."""
        return timedelta(seconds=m * 60 / self.time_scale)

    def local(self, now_utc: datetime) -> datetime:
        return now_utc.astimezone(self.tz)

    def current_shift(self, now_utc: datetime) -> Shift | None:
        if self.force_shift:
            return next(s for s in self.shifts if s.id == self.force_shift)
        t = self.local(now_utc).time()
        return next((s for s in self.shifts if s.contains(t)), None)

    def shift_key(self, now_utc: datetime) -> str | None:
        """Identifies one shift instance, e.g. '2026-11-11#2'. Used for the per shift cap."""
        s = self.current_shift(now_utc)
        if not s:
            return None
        if self.force_shift:
            return f"{self.local(now_utc).date()}#{s.id}"
        return f"{s.start_datetime(self.local(now_utc)).date()}#{s.id}"

    def in_break(self, now_utc: datetime) -> bool:
        s = self.current_shift(now_utc)
        return self._break_check(s, now_utc) if s else False

    def _break_check(self, s: Shift, now_utc: datetime) -> bool:
        local = self.local(now_utc)
        for start, length in self.breaks.get(s.id, []):
            b0 = local.replace(hour=start.hour, minute=start.minute, second=0, microsecond=0)
            for day_shift in (0, -1):  # handle breaks after midnight in shift 3
                b = b0 + timedelta(days=day_shift)
                if b <= local < b + timedelta(minutes=length):
                    return True
        return False

    # ---------- people ----------
    def phone_for_role(self, role: str) -> str | None:
        person = self.roles.get(role)
        return self.people.get(person, {}).get("phone") if person else None

    def name_for_role(self, role: str) -> str:
        person = self.roles.get(role)
        return self.people.get(person, {}).get("name", role) if person else role

    def roles_for_phone(self, phone: str) -> list[str]:
        keys = [k for k, p in self.people.items() if p.get("phone") == phone]
        return [r for r, k in self.roles.items() if k in keys]


def load_settings(plant_path: Path | None = None, contacts_path: Path | None = None,
                  env: bool = True) -> Settings:
    if env:
        load_dotenv(ROOT / ".env")
    plant = yaml.safe_load((plant_path or ROOT / "config" / "plant.yaml").read_text(encoding="utf-8"))

    contacts_file = contacts_path or ROOT / "config" / "contacts.yaml"
    if not contacts_file.exists():
        contacts_file = ROOT / "config" / "contacts.example.yaml"
    contacts = yaml.safe_load(contacts_file.read_text(encoding="utf-8"))

    force = os.getenv("FORCE_SHIFT", "").strip()
    return Settings(
        tz=ZoneInfo(plant.get("timezone", "Asia/Kolkata")),
        shifts=[Shift(s["id"], s["label"], _hhmm(s["start"]), _hhmm(s["end"])) for s in plant["shifts"]],
        breaks={int(k): [(_hhmm(b["start"]), int(b["minutes"])) for b in v]
                for k, v in (plant.get("breaks") or {}).items()},
        zones={z["id"]: Zone(z["id"], z["name"], z["apron"], int(z["planned_headcount"]), list(z["supervisors"]))
               for z in plant["zones"]},
        profiles=plant["profiles"],
        escalation=sorted(plant["escalation"], key=lambda e: e["after_minutes"]),
        rules=plant["rules"],
        filters=plant["filters"],
        time_scale=float(os.getenv("TIME_SCALE", "").strip() or plant.get("time_scale", 1) or 1),
        people=contacts.get("people", {}),
        roles=contacts.get("roles", {}),
        phone_number_id=os.getenv("WA_PHONE_NUMBER_ID", ""),
        access_token=os.getenv("WA_ACCESS_TOKEN", ""),
        api_version=os.getenv("WA_API_VERSION", "v23.0"),
        verify_token=os.getenv("WA_VERIFY_TOKEN", ""),
        app_secret=os.getenv("WA_APP_SECRET", ""),
        ingest_api_key=os.getenv("INGEST_API_KEY", ""),
        dry_run=os.getenv("DRY_RUN", "true").strip().lower() != "false",
        force_shift=int(force) if force else None,
        demo_start=_hhmm(os.getenv("DEMO_START_TIME").strip()) if os.getenv("DEMO_START_TIME", "").strip() else None,
    )
