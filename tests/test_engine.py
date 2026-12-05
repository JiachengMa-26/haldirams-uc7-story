"""Filter logic tests with a fake clock. Run: python -m pytest -q"""
from datetime import datetime, timedelta, timezone

import pytest

from app.config import load_settings
from app.engine import Engine
from app.store import Store
from app.whatsapp import WhatsAppClient

# 2026-11-11 10:00 IST = 04:30 UTC -> inside Shift 1, not in the 11:00 break
START = datetime(2026, 11, 11, 4, 30, tzinfo=timezone.utc)


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, minutes):
        self.t += timedelta(minutes=minutes)


@pytest.fixture
def env(monkeypatch):
    monkeypatch.delenv("FORCE_SHIFT", raising=False)
    s = load_settings(env=False)
    s.time_scale = 1
    s.force_shift = None
    s.people = {k: {"name": k, "phone": f"1000000000{i}"} for i, k in enumerate(["a", "b", "c", "d", "e", "f"])}
    s.roles = dict(zip(["S1", "S2", "S3", "S4", "shift_in_charge", "plant_manager"], "abcdef"))
    clock = Clock(START)
    wa = WhatsAppClient("", "", dry_run=True)
    eng = Engine(s, Store(), wa, clock=clock)
    return eng, clock, wa, s


def feed(eng, clock, zone, count, minutes):
    out = []
    for _ in range(minutes):
        out += eng.ingest({"zone": zone, "type": "headcount", "count": count})
        clock.advance(1)
    return out


def sent(results):
    return [r for r in results if r.get("result") == "sent"]


def test_bathroom_dip_never_alerts(env):
    eng, clock, wa, _ = env
    assert not sent(feed(eng, clock, "Z1", 9, 9))
    assert not sent(feed(eng, clock, "Z1", 10, 2))
    assert wa.outbox == []


def test_r1_fires_at_15_min_even_if_short_by_one(env):
    eng, clock, wa, _ = env
    res = feed(eng, clock, "Z2", 24, 15)
    assert not sent(res)
    res = feed(eng, clock, "Z2", 24, 1)
    assert [r["rule"] for r in sent(res)] == ["R1"]
    assert wa.outbox[0]["template"]["name"] == "floor_alert_red"


def test_zone3_both_supervisors_get_it(env):
    eng, clock, wa, _ = env
    r = eng.ingest({"zone": "Z3", "type": "phone", "camera": "Cam 3B"})
    assert r[0]["to"] == ["S3", "S4"]
    assert len(wa.outbox) == 2


def test_r3_has_3_min_grace_and_suppresses_r1(env):
    eng, clock, wa, _ = env
    assert not sent(feed(eng, clock, "Z1", 0, 3))
    res = feed(eng, clock, "Z1", 0, 20)
    rules = [r["rule"] for r in sent(res)]
    assert rules == ["R3"]  # no R1 for the same empty zone


def test_r2_needs_5_min_and_own_colour_is_fine(env):
    eng, clock, _, _ = env
    for _ in range(10):
        assert not sent(eng.ingest({"zone": "Z3", "type": "apron", "color": "yellow"}))
        clock.advance(1)
    res = []
    for _ in range(6):
        res += eng.ingest({"zone": "Z3", "type": "apron", "color": "red"})
        clock.advance(1)
    assert [r["rule"] for r in sent(res)] == ["R2"]


def test_cooldown_blocks_repeat_for_30_min(env):
    eng, clock, wa, _ = env
    first = eng.ingest({"zone": "Z2", "type": "phone"})[0]
    eng.handle_button(f"RES|{first['incident']}", eng.s.phone_for_role("S2"))
    clock.advance(10)
    assert eng.ingest({"zone": "Z2", "type": "phone"})[0]["reason"] == "cooldown"
    clock.advance(21)
    assert eng.ingest({"zone": "Z2", "type": "phone"})[0]["result"] == "sent"


def test_open_incident_is_not_duplicated(env):
    eng, clock, _, _ = env
    feed(eng, clock, "Z2", 20, 16)
    res = feed(eng, clock, "Z2", 20, 40)
    assert not sent(res)
    assert any(r.get("reason") == "incident_already_open" for r in res)


def test_escalation_10_then_20_and_ack_stops_it(env):
    eng, clock, wa, s = env
    inc = eng.ingest({"zone": "Z2", "type": "phone"})[0]["incident"]
    clock.advance(10)
    assert [r["step"] for r in eng.tick() if r.get("result") == "escalated"] == [2]
    clock.advance(10)
    assert [r["step"] for r in eng.tick() if r.get("result") == "escalated"] == [3]
    clock.advance(30)
    assert not [r for r in eng.tick() if r.get("result") == "escalated"]

    inc2 = eng.ingest({"zone": "Z1", "type": "phone"})[0]["incident"]
    clock.advance(4)
    r = eng.handle_button(f"ACK|{inc2}", s.phone_for_role("S1"))
    assert r["result"] == "working_on_it"
    clock.advance(30)
    assert not [x for x in eng.tick() if x.get("incident") == inc2 and x.get("result") == "escalated"]


def test_emergency_hold_mutes_zone_30_min(env):
    eng, clock, _, s = env
    inc = eng.ingest({"zone": "Z1", "type": "phone"})[0]["incident"]
    eng.handle_button(f"HOLD|{inc}", s.phone_for_role("S1"))
    clock.advance(1)
    assert eng.ingest({"zone": "Z1", "type": "apron", "color": "red"}) == []  # timer starts
    clock.advance(6)
    r = eng.ingest({"zone": "Z1", "type": "apron", "color": "red"})
    assert r[0]["reason"] == "emergency_hold"
    clock.advance(25)
    eng.tick()
    r = eng.ingest({"zone": "Z1", "type": "apron", "color": "red"})
    assert r[0]["result"] == "sent"


def test_soft_cap_lets_critical_through_and_holds_the_rest(env):
    eng, clock, wa, s = env
    s.filters["cooldown_minutes"] = 0
    for _ in range(8):  # 8 phone alerts to S1 fill the cap
        inc = eng.ingest({"zone": "Z1", "type": "phone"})[0]["incident"]
        eng.handle_button(f"RES|{inc}", s.phone_for_role("S1"))
        clock.advance(1)
    r4 = eng.ingest({"zone": "Z1", "type": "phone"})[0]
    assert r4["result"] == "sent"  # critical still pushed
    eng.handle_button(f"RES|{r4['incident']}", s.phone_for_role("S1"))
    res = []
    for _ in range(6):
        res += eng.ingest({"zone": "Z1", "type": "apron", "color": "red"})
        clock.advance(1)
    assert [r["result"] for r in res if r.get("rule") == "R2"] == ["held_over_cap"]


def test_scheduled_break_suppresses(env):
    eng, clock, wa, _ = env
    clock.t = datetime(2026, 11, 11, 5, 30, tzinfo=timezone.utc)  # 11:00 IST break
    res = feed(eng, clock, "Z2", 10, 25)
    assert not sent(res)
    assert eng.ingest({"zone": "Z2", "type": "phone"})[0]["reason"] == "scheduled_break"


def test_outside_shifts_ignored(env):
    eng, clock, _, _ = env
    clock.t = datetime(2026, 11, 11, 0, 30, tzinfo=timezone.utc)  # 06:00 IST, uncovered gap
    assert eng.ingest({"zone": "Z1", "type": "phone"})[0]["result"] == "ignored"


def test_false_alert_feeds_precision(env):
    eng, clock, _, s = env
    a = eng.ingest({"zone": "Z1", "type": "phone"})[0]["incident"]
    b = eng.ingest({"zone": "Z2", "type": "phone"})[0]["incident"]
    clock.advance(3)
    eng.handle_button(f"RES|{a}", s.phone_for_role("S1"))
    eng.handle_button(f"FALSE|{b}", s.phone_for_role("S2"))
    m = eng.store.metrics()
    assert m["alert_precision"] == 0.5
    assert m["median_minutes_to_ack"] == 3


def test_stranger_cannot_press_buttons(env):
    eng, _, _, _ = env
    inc = eng.ingest({"zone": "Z1", "type": "phone"})[0]["incident"]
    assert eng.handle_button(f"ACK|{inc}", "19999999999")["result"] == "ignored"


def test_hourly_digest_numbers_net_of_grace(env):
    eng, clock, wa, s = env
    s.filters["hourly_digest_auto"] = True
    eng.tick()  # starts the digest clock
    feed(eng, clock, "Z1", 9, 5)    # 5 min dip: inside grace, not counted
    feed(eng, clock, "Z1", 10, 10)
    feed(eng, clock, "Z1", 8, 20)   # 20 min below plan: counted
    feed(eng, clock, "Z1", 10, 25)
    out = [r for r in eng.tick() if r.get("result") == "digest" and r["zone"] == "Z1"]
    assert out and out[0]["A2"] == 20
    roles_z2 = [r["to"] for r in eng.tick() if r.get("zone") == "Z2"]
    assert "S2" not in roles_z2  # S2 profile: Red only, no digest


# ---------------------------------------------------------------- Twilio Sandbox mode
from app.twilio_client import TwilioClient, render, valid_twilio_signature


@pytest.fixture
def tenv(monkeypatch):
    monkeypatch.delenv("FORCE_SHIFT", raising=False)
    s = load_settings(env=False)
    s.time_scale = 1
    s.force_shift = None
    s.people = {"jc": {"name": "JC", "phone": "15550001234"}}
    s.roles = {r: "jc" for r in ["S1", "S2", "S3", "S4", "shift_in_charge", "plant_manager"]}
    clock = Clock(START)
    tw = TwilioClient("", "", "+14155238886", dry_run=True)
    return Engine(s, Store(), tw, clock=clock), clock, tw


def test_render_red_has_numbered_options():
    text = render("floor_alert_red", ["R4", "Phone", "Zone 3", "Shift 1", "10:00 AM"],
                  ["ACK|7", "RES|7", "FALSE|7", "HOLD|7", "TR|7"])
    assert "incident #7" in text and "1 Working on it" in text and "4 Pause alerts 30 min" in text and "5 Translate" in text


def test_one_phone_two_roles_gets_one_message(tenv):
    eng, _, tw = tenv
    eng.ingest({"zone": "Z3", "type": "phone"})  # Z3 has S3 and S4, both are JC
    assert len(tw.outbox) == 1
    assert tw.outbox[0]["To"] == "whatsapp:+15550001234"


def test_reply_1_acks_latest_and_2_with_id_resolves(tenv):
    eng, clock, tw = tenv
    a = eng.ingest({"zone": "Z1", "type": "phone"})[0]["incident"]
    clock.advance(1)
    b = eng.ingest({"zone": "Z2", "type": "phone"})[0]["incident"]
    clock.advance(1)
    r = eng.handle_reply_text("1", "15550001234")
    assert r["incident"] == b and r["result"] == "working_on_it"
    r = eng.handle_reply_text("2 " + str(a), "15550001234")
    assert r["incident"] == a and r["result"] == "resolve"
    assert "Closed" in tw.outbox[-1]["Body"]


def test_reply_with_nothing_open(tenv):
    eng, _, tw = tenv
    assert eng.handle_reply_text("1", "15550001234")["result"] == "ignored"
    assert "no open alert" in tw.outbox[-1]["Body"]


def test_force_digest_one_message_per_zone_for_one_phone(tenv):
    eng, clock, tw = tenv
    for _ in range(5):
        eng.ingest({"zone": "Z3", "type": "headcount", "count": 48})
        clock.advance(1)
    out = eng.force_digest()
    assert len([o for o in out if o["zone"] == "Z3"]) == 1


def test_twilio_signature():
    import base64, hashlib, hmac
    url, params = "https://x.ngrok-free.app/twilio/inbound", {"Body": "1", "From": "whatsapp:+15550001234"}
    raw = url + "Body1Fromwhatsapp:+15550001234"
    sig = base64.b64encode(hmac.new(b"tok", raw.encode(), hashlib.sha1).digest()).decode()
    assert valid_twilio_signature("tok", url, params, sig)
    assert not valid_twilio_signature("tok", url, params, "bad")


# ---------------------------------------------------------------- alert frequency set on WhatsApp
JC = "15550001234"


def test_freq_command_shows_and_sets(tenv):
    eng, _, tw = tenv
    assert eng.handle_text("freq", JC)["frequency"] == "instant"
    r = eng.handle_text("freq daily", JC)
    assert r["result"] == "frequency_set" and r["frequency"] == "daily"
    assert "daily summary" in tw.outbox[-1]["Body"]
    assert eng.handle_text("Frequency  once a week", JC)["frequency"] == "weekly"
    assert eng.handle_text("freq sometimes", JC)["result"] == "frequency_unknown"


def test_daily_holds_r1_but_critical_still_arrives(tenv):
    eng, clock, tw = tenv
    eng.handle_text("freq daily", JC)
    before = len(tw.outbox)
    res = feed(eng, clock, "Z2", 18, 16)
    assert [r["result"] for r in res if r.get("rule") == "R1"] == ["batched_for_summary"]
    assert len(tw.outbox) == before  # nothing pushed for R1
    r4 = eng.ingest({"zone": "Z3", "type": "phone"})[0]
    assert r4["result"] == "sent"  # phone on the floor ignores the frequency
    assert "Red alert R4" in tw.outbox[-1]["Body"]


def test_batched_incident_is_not_escalated_and_not_duplicated(tenv):
    eng, clock, tw = tenv
    eng.handle_text("freq daily", JC)
    res = feed(eng, clock, "Z2", 18, 40)
    assert len([r for r in res if r.get("result") == "batched_for_summary"]) == 1
    assert not [r for r in eng.tick() if r.get("result") == "escalated"]


def test_summary_on_demand_lists_held_alerts_and_allows_ack(tenv):
    eng, clock, tw = tenv
    eng.handle_text("freq daily", JC)
    res = feed(eng, clock, "Z2", 18, 16)
    inc = next(r["incident"] for r in res if r.get("result") == "batched_for_summary")
    r = eng.handle_text("summary", JC)
    assert r["result"] == "summary" and r["count"] == 1
    body = tw.outbox[-1]["Body"]
    assert "Summary: 1 alert(s)" in body and f"#{inc} R1 Zone 2, Packing" in body
    assert eng.handle_reply_text(f"1 {inc}", JC)["result"] == "working_on_it"
    assert eng.handle_text("summary", JC)["result"] == "summary_empty"


def test_daily_summary_goes_out_by_itself_after_a_day(tenv):
    eng, clock, tw = tenv
    eng.handle_text("freq daily", JC)
    feed(eng, clock, "Z2", 18, 16)
    assert not [r for r in eng.tick() if r.get("result") == "summary"]
    clock.advance(24 * 60)
    out = [r for r in eng.tick() if r.get("result") == "summary"]
    assert out and out[0]["title"] == "Daily summary"
    assert not [r for r in eng.tick() if r.get("result") == "summary"]  # sent once


def test_back_to_instant_flushes_waiting_alerts(tenv):
    eng, clock, tw = tenv
    eng.handle_text("freq hourly", JC)
    feed(eng, clock, "Z2", 18, 16)
    r = eng.handle_text("freq instant", JC)
    assert r["flushed"] is True
    assert "Summary: 1 alert(s)" in tw.outbox[-1]["Body"]
    res = feed(eng, clock, "Z1", 8, 16)  # new R1 now arrives at once
    assert [x["result"] for x in res if x.get("rule") == "R1"] == ["sent"]


def test_frequency_is_per_supervisor(env):
    eng, clock, wa, s = env
    eng.handle_text("freq weekly", s.phone_for_role("S2"))
    res = feed(eng, clock, "Z2", 18, 16) + feed(eng, clock, "Z1", 8, 16)
    by_zone = {r["zone"]: r["result"] for r in res if r.get("rule") == "R1"}
    assert by_zone == {"Z2": "batched_for_summary", "Z1": "sent"}  # S1 still on instant


def test_strangers_and_join_code_get_no_reply(tenv):
    eng, _, tw = tenv
    assert eng.handle_text("freq daily", "19999999999") is None
    assert eng.handle_reply_text("join hard-pretty", JC) is None
    assert tw.outbox == []


def test_help_and_unknown_text(tenv):
    eng, _, tw = tenv
    assert eng.handle_reply_text("help", JC)["result"] == "help"
    assert "freq instant" in tw.outbox[-1]["Body"]
    assert eng.handle_reply_text("hello there", JC)["result"] == "unknown_command"


def test_meta_summary_template_has_no_line_breaks_and_metrics_show_it(env):
    eng, clock, wa, s = env
    phone = s.phone_for_role("S2")
    eng.handle_text("freq daily", phone)
    feed(eng, clock, "Z2", 18, 16)
    eng.handle_text("summary", phone)
    tpl = wa.outbox[-1]["template"]
    assert tpl["name"] == "floor_alert_summary"
    assert all("\n" not in p["text"] for p in tpl["components"][0]["parameters"])
    m = eng.store.metrics()
    assert list(m["alert_frequency_by_phone"].values()) == ["daily"]
    assert m["waiting_for_summary"] == 0


def test_demo_clock_starts_at_demo_time(tenv):
    from datetime import time as dtime
    eng, clock, tw = tenv
    eng.s.demo_start = dtime(15, 15)
    feed(eng, clock, "Z2", 18, 16)
    assert "Detected at 3:30 PM" in tw.outbox[-1]["Body"]  # first event 3:15, R1 after 15 min
