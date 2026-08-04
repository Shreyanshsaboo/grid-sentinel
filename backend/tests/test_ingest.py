"""Ingest filter tests.

At-least-once delivery, six hours of retries, ±90 s of clock skew and a `seq`
that resets to zero on boot. These are the rules that keep a stale message from
rewriting the present.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime

from app.core.ingest import normalize, parse_ts
from app.core.state import DARK, LIVE, SILENT
from tests.conftest import fresh_state, straight_line


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).isoformat().replace("+00:00", "Z")


def payload(pole="P-005", event="power_lost", energized=False, seq=10, ts=None, **kw):
    return {"device_id": "KSPDB-TEST-P-005", "pole_id": pole, "event": event,
            "energized": energized, "ts": iso(ts if ts is not None else time.time()),
            "seq": seq, "battery_mv": 3480, "rssi": -91, "fw": "1.4.2", **kw}


def test_normalize_accepts_the_documented_payload():
    msg = normalize({
        "device_id": "KSPDB-SD07-D0112-4431", "pole_id": "P-024431",
        "event": "power_lost", "energized": False,
        "ts": "2026-07-29T02:14:07.412Z", "seq": 88213,
        "battery_mv": 3480, "rssi": -91, "fw": "1.4.2",
    }, time.time())
    assert msg is not None
    assert msg["pole_id"] == "P-024431" and msg["event"] == "power_lost"
    assert msg["energized"] is False
    assert parse_ts("2026-07-29T02:14:07.412Z") == msg["_ts_epoch"]


def test_normalize_rejects_what_it_cannot_use():
    now = time.time()
    assert normalize({"ts": iso(now)}, now) is None                 # no pole
    assert normalize({"pole_id": "P-005"}, now) is None             # no timestamp
    assert normalize({"pole_id": "P-005", "ts": "not-a-date"}, now) is None


def test_duplicate_delivery_is_dropped():
    """At-least-once means the same message arrives twice. It must not count
    twice, and it must not re-open a state transition."""
    g = straight_line(8)
    now = time.time()
    state = fresh_state(g, now)

    first = state.apply(normalize(payload(seq=10), now), now)
    second = state.apply(normalize(payload(seq=10), now + 3), now + 3)

    assert first.accepted and first.changed
    assert not second.accepted and second.reason == "duplicate"
    assert state.counters["duplicate"] == 1


def test_out_of_order_arrival_does_not_rewrite_the_present():
    """A `power_lost` overtaken by the `power_restored` that followed it.

    The restore has the higher seq, so once it lands the earlier loss must be
    refused - otherwise a restored pole flips back to dark.
    """
    g = straight_line(8)
    now = time.time()
    state = fresh_state(g, now)

    state.apply(normalize(payload(event="power_restored", energized=True, seq=12,
                                  ts=now + 60), now + 60), now + 60)
    late = state.apply(normalize(payload(seq=11, ts=now + 30), now + 61), now + 61)

    assert not late.accepted and late.reason == "out_of_order"
    assert state.states["P-005"].status == LIVE


def test_six_hour_old_retry_is_archived_but_never_applied():
    """A device that was offline retries for up to six hours. That message is
    history, not news."""
    g = straight_line(8)
    now = time.time()
    state = fresh_state(g, now)

    stale = state.apply(normalize(payload(seq=99, ts=now - 7 * 3600), now), now)

    assert not stale.accepted and stale.reason == "stale"
    assert state.states["P-005"].status == LIVE


def test_boot_resets_the_sequence_counter():
    """`seq` resets to 0 on boot, so a lower seq after a boot is legitimate."""
    g = straight_line(8)
    now = time.time()
    state = fresh_state(g, now)

    state.apply(normalize(payload(seq=5000), now), now)
    assert state.states["P-005"].status == DARK

    boot = state.apply(normalize(payload(event="boot", energized=True, seq=0,
                                         ts=now + 120), now + 120), now + 120)
    assert boot.accepted, "a boot must be accepted even though its seq went backwards"
    assert state.states["P-005"].status == LIVE
    assert state.states["P-005"].boots == 1


def test_clock_skew_is_recorded_and_never_used_for_ordering():
    """The device clock is 85 s fast. Ordering must come from our own receive
    time and from `seq`, so the message is still accepted."""
    g = straight_line(8)
    now = time.time()
    state = fresh_state(g, now)

    res = state.apply(normalize(payload(seq=10, ts=now + 85), now), now)

    assert res.accepted
    assert res.clock_skew_s < -80
    assert state.states["P-005"].clock_skew_s < -80


def test_unknown_pole_is_rejected_not_crashed():
    g = straight_line(8)
    now = time.time()
    state = fresh_state(g, now)
    res = state.apply(normalize(payload(pole="P-999"), now), now)
    assert not res.accepted and res.reason == "unknown_pole"


def test_silence_threshold_turns_live_into_unknown_not_dark():
    """The single most important line in the state machine: a pole that stops
    talking becomes *unknown*, never dark."""
    g = straight_line(8)
    now = time.time()
    state = fresh_state(g, now)
    state.states["P-005"].last_msg_at = now - state.silence_threshold_s - 10

    assert state.effective_status("P-005", now) == SILENT
    assert state.evidence("P-005", now).value == "unknown"


def test_state_change_marks_only_the_affected_transformer_dirty():
    """Detection is dirty-driven; a message that changes nothing must not cost
    a pass over the subdivision."""
    g = straight_line(8)
    now = time.time()
    state = fresh_state(g, now)
    state.take_dirty()

    state.apply(normalize(payload(event="heartbeat", energized=True, seq=11), now), now)
    assert state.take_dirty() == set(), "a heartbeat from a live pole changes nothing"

    state.apply(normalize(payload(seq=12), now + 1), now + 1)
    assert state.take_dirty() == {"D-0001"}
