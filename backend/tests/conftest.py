"""Test fixtures: hand-built networks small enough to reason about on paper.

The eval harness (`scripts/eval_localization.py`) measures the localizer
statistically over the full synthetic network. These tests do the other half of
the job: pin down exact behaviour on topologies where the right answer is
obvious by inspection, so a regression names itself instead of showing up as a
two-point drop in an accuracy number.
"""

from __future__ import annotations

import time

from app.core.geo import metres_per_degree
from app.core.ingest import normalize
from app.core.state import StateStore
from app.core.topology import DT, Feeder, NetworkGraph, Pole

BASE_LAT, BASE_LON = 12.9352, 77.6120
SPAN_M = 35.0


def _at(index: int, branch: int = 0) -> tuple[float, float]:
    """Lay poles on a grid: `index` runs north, `branch` runs east."""
    mlat, mlon = metres_per_degree(BASE_LAT)
    return (BASE_LAT + index * SPAN_M / mlat, BASE_LON + branch * SPAN_M * 3 / mlon)


def make_pole(pid: str, index: int, branch: int = 0, *, dt_id: str = "D-0001",
              feeder_id: str = "F-01-01", parent: str | None = None,
              seq: int | None = None, device: bool = True,
              pole_type: str = "LT-9m-PCC") -> Pole:
    lat, lon = _at(index, branch)
    return Pole(
        pole_id=pid, lat=lat, lon=lon, feeder_id=feeder_id, dt_id=dt_id,
        seq_on_line=seq, parent_pole_id=parent, pole_type=pole_type,
        ward="W-001", pincode="560078",
        device_id=f"KSPDB-TEST-{pid}" if device else "",
    )


def straight_line(n: int = 8, *, dt_id: str = "D-0001", feeder_id: str = "F-01-01",
                  no_device: set[int] | None = None, surveyed: bool = True) -> NetworkGraph:
    """DT -> P-001 -> P-002 -> ... -> P-00n, one pole every 35 m."""
    no_device = no_device or set()
    poles = []
    for i in range(1, n + 1):
        poles.append(make_pole(
            f"P-{i:03d}", i, dt_id=dt_id, feeder_id=feeder_id,
            parent=f"P-{i - 1:03d}" if (i > 1 and surveyed) else None,
            seq=i if surveyed else None,
            device=i not in no_device,
        ))
    g = NetworkGraph()
    dt_lat, dt_lon = _at(0)
    g.load(poles,
           [DT(dt_id=dt_id, feeder_id=feeder_id, substation_id="SS-01",
               lat=dt_lat, lon=dt_lon, capacity_kva=250, households_served=200,
               ward="W-001", pincode="560078")],
           [Feeder(feeder_id=feeder_id, substation_id="SS-01",
                   substation_lat=dt_lat - 0.01, substation_lon=dt_lon)])
    g.build()
    return g


def branched_line() -> NetworkGraph:
    """A main run with a spur, so a fault can be on one branch and not the other.

        DT -> P-001 -> P-002 -> P-003 -> P-004 -> P-005
                          \\-> P-101 -> P-102 -> P-103
    """
    poles = [make_pole(f"P-{i:03d}", i, parent=f"P-{i - 1:03d}" if i > 1 else None, seq=i)
             for i in range(1, 6)]
    for j in range(1, 4):
        poles.append(make_pole(
            f"P-1{j:02d}", 2 + j, branch=1,
            parent="P-002" if j == 1 else f"P-1{j - 1:02d}", seq=10 + j))
    g = NetworkGraph()
    dt_lat, dt_lon = _at(0)
    g.load(poles,
           [DT(dt_id="D-0001", feeder_id="F-01-01", substation_id="SS-01",
               lat=dt_lat, lon=dt_lon, capacity_kva=250, households_served=200,
               ward="W-001", pincode="560078")],
           [Feeder(feeder_id="F-01-01", substation_id="SS-01",
                   substation_lat=dt_lat - 0.01, substation_lon=dt_lon)])
    g.build()
    return g


def multi_dt_feeder(n_dts: int = 4, poles_per_dt: int = 5) -> NetworkGraph:
    """Several transformers on one feeder, for the feeder-escalation test."""
    poles, dts = [], []
    mlat, mlon = metres_per_degree(BASE_LAT)
    for d in range(n_dts):
        dt_id = f"D-{d + 1:04d}"
        lon_off = d * 400 / mlon
        for i in range(1, poles_per_dt + 1):
            lat, lon = _at(i)
            poles.append(Pole(
                pole_id=f"P-{d}{i:02d}", lat=lat, lon=lon + lon_off,
                feeder_id="F-01-01", dt_id=dt_id, seq_on_line=i,
                parent_pole_id=f"P-{d}{i - 1:02d}" if i > 1 else None,
                pole_type="LT-9m-PCC", ward="W-001", pincode="560078",
                device_id=f"KSPDB-TEST-P-{d}{i:02d}"))
        dt_lat, dt_lon = _at(0)
        dts.append(DT(dt_id=dt_id, feeder_id="F-01-01", substation_id="SS-01",
                      lat=dt_lat, lon=dt_lon + lon_off, capacity_kva=250,
                      households_served=200, ward="W-001", pincode="560078"))
    g = NetworkGraph()
    g.load(poles, dts, [Feeder(feeder_id="F-01-01", substation_id="SS-01",
                               substation_lat=BASE_LAT - 0.01,
                               substation_lon=BASE_LON)])
    g.build()
    return g


def fresh_state(graph: NetworkGraph, now: float | None = None) -> StateStore:
    now = now or time.time()
    state = StateStore()
    state.prime(graph.poles)
    state.assume_all_live(now)
    for st in state.states.values():
        st.fw = "1.4.2"
    return state


def _msg(state: StateStore, pole_id: str, event: str, energized: bool, at: float) -> None:
    st = state.states[pole_id]
    payload = {
        "device_id": st.device_id, "pole_id": pole_id, "event": event,
        "energized": energized,
        "ts": __import__("datetime").datetime.fromtimestamp(
            at, tz=__import__("datetime").timezone.utc).isoformat().replace("+00:00", "Z"),
        "seq": (st.last_seq or 0) + 1, "battery_mv": 3600, "rssi": -80, "fw": "1.4.2",
    }
    state.apply(normalize(payload, at), at)


def gasp(state: StateStore, pole_ids, at: float) -> None:
    """These poles sent a dying `power_lost` and then went quiet."""
    for pid in pole_ids:
        _msg(state, pid, "power_lost", False, at)


def heartbeat(state: StateStore, pole_ids, at: float) -> None:
    """These poles proved they are energized, after the outage started."""
    for pid in pole_ids:
        _msg(state, pid, "heartbeat", True, at)


def restore(state: StateStore, pole_ids, at: float) -> None:
    for pid in pole_ids:
        _msg(state, pid, "power_restored", True, at)


def go_silent(state: StateStore, pole_ids, before: float) -> None:
    """These devices died some time ago: online-looking, but they cannot report."""
    for pid in pole_ids:
        state.states[pid].last_msg_at = before - state.silence_threshold_s - 120
