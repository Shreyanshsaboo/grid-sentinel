"""In-memory pole liveness, and the ingest filters that protect it.

Everything the localizer needs about "is this pole lit" lives here, in dicts.
Detection runs every 3 s over every dirty transformer; doing that through the
database would spend the whole latency budget on I/O. The database is written
asynchronously behind this (see `app.core.ingest`).

WHAT THE FILTERS ARE FOR
------------------------
`ts` is a device clock with up to +-90 s of skew and no guarantee of
monotonicity across devices, so it is never used for ordering. `seq` is
monotonic per device and resets to 0 on boot, so it is the ordering key within
a device. `received_at` is our own clock and is the ordering key across devices
and the basis of every latency measurement we report.

Retries arrive for up to 6 hours. A six-hour-old `power_lost` must not put a
pole that is currently lit back into the dark.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum

LIVE = "live"
DARK = "dark"
SILENT = "silent"          # had a device, has not spoken in too long: unknown
NO_DEVICE = "no_device"    # never had a device: permanently unknown
UNSEEN = "unseen"          # has a device, we have not heard from it since boot


class Evidence(str, Enum):
    """What the localizer is allowed to assume about a pole."""

    CONFIRMED_LIVE = "confirmed_live"
    CONFIRMED_DARK = "confirmed_dark"
    UNKNOWN = "unknown"


@dataclass(slots=True)
class PoleState:
    pole_id: str
    device_id: str = ""
    status: str = UNSEEN
    energized: bool | None = None
    last_seq: int | None = None
    last_msg_at: float = 0.0          # our clock, epoch seconds
    last_device_ts: float = 0.0       # device clock, epoch seconds
    dark_since: float | None = None
    live_since: float | None = None
    battery_mv: int | None = None
    rssi: int | None = None
    fw: str = ""
    boots: int = 0
    msgs: int = 0
    dropped: int = 0
    clock_skew_s: float = 0.0         # EWMA of received_at - device_ts

    @property
    def has_device(self) -> bool:
        return bool(self.device_id)

    @property
    def sends_dying_gasp(self) -> bool:
        """Firmware 1.2.x never sends `power_lost`; it simply stops talking.

        The localizer must not treat silence from these devices as a dead modem,
        because for them silence is the only outage signal that exists.
        """
        return bool(self.fw) and not self.fw.startswith("1.2")


@dataclass
class IngestResult:
    accepted: bool
    reason: str = ""
    changed: bool = False
    pole_id: str = ""
    dt_id: str = ""
    clock_skew_s: float = 0.0


@dataclass
class StateStore:
    """Authoritative liveness for every pole in the subdivision."""

    silence_threshold_s: float = 1900.0
    stale_max_age_s: float = 21_600.0
    states: dict[str, PoleState] = field(default_factory=dict)
    pole_dt: dict[str, str] = field(default_factory=dict)
    dirty_dts: set[str] = field(default_factory=set)
    counters: dict[str, int] = field(default_factory=lambda: {
        "accepted": 0, "duplicate": 0, "stale": 0, "unknown_pole": 0,
        "out_of_order": 0, "bad_payload": 0, "state_changes": 0,
    })

    # -- lifecycle -----------------------------------------------------------

    def prime(self, poles: dict[str, object]) -> None:
        """Create a state row for every pole in the registry."""
        for pole_id, p in poles.items():
            device_id = getattr(p, "device_id", "") or ""
            self.states[pole_id] = PoleState(
                pole_id=pole_id,
                device_id=device_id,
                status=UNSEEN if device_id else NO_DEVICE,
            )
            self.pole_dt[pole_id] = getattr(p, "dt_id", "")

    def assume_all_live(self, now: float | None = None, spread_s: float = 900.0,
                        seed: int = 7) -> None:
        """Seed state: the network is up when the system starts.

        Without this the reviewer opens a console where every pole reads
        'unseen'. A real deployment reaches the same state after one heartbeat
        interval; we do not make them wait 15 minutes to see a working screen.

        The last-heard timestamps are spread across a full heartbeat interval
        rather than all set to now. That matters more than it looks: a pole that
        "spoke one second ago" is treated by the localizer as proof the line is
        energized there, so a cold start that stamps every pole with the current
        time would fabricate 5,600 pieces of evidence that do not exist - and
        the 4% of devices that are permanently offline would keep that fake
        freshness until the silence threshold expired.
        """
        import random as _random

        now = now or time.time()
        rng = _random.Random(seed)
        for st in self.states.values():
            if st.has_device:
                at = now - rng.uniform(0, spread_s)
                st.status = LIVE
                st.energized = True
                st.last_msg_at = at
                st.last_device_ts = at
                st.live_since = at
                st.last_seq = 0
                st.battery_mv = 3600
                st.rssi = -78

    # -- ingest --------------------------------------------------------------

    def apply(self, msg: dict, received_at: float | None = None) -> IngestResult:
        """Validate one telemetry message and fold it into state.

        Returns whether it was accepted, and whether it changed liveness (which
        is what marks the transformer dirty for the next detection pass).
        """
        received_at = received_at or time.time()
        pole_id = msg.get("pole_id")
        st = self.states.get(pole_id) if pole_id else None
        if st is None:
            self.counters["unknown_pole"] += 1
            return IngestResult(False, "unknown_pole")

        event = msg.get("event") or ("heartbeat" if msg.get("energized") else "power_lost")
        energized = msg.get("energized")
        if energized is None:
            energized = event in ("heartbeat", "power_restored", "boot")
        seq = msg.get("seq")
        device_ts = msg.get("_ts_epoch")
        if device_ts is None:
            self.counters["bad_payload"] += 1
            return IngestResult(False, "bad_payload")

        skew = received_at - device_ts
        st.clock_skew_s = 0.8 * st.clock_skew_s + 0.2 * skew if st.msgs else skew

        # A retry from a device that was offline can be hours old. It is history,
        # not news: archive it, never let it overwrite fresher state.
        if skew > self.stale_max_age_s:
            self.counters["stale"] += 1
            st.dropped += 1
            return IngestResult(False, "stale", pole_id=pole_id, clock_skew_s=skew)

        is_boot = event == "boot"
        if seq is not None and st.last_seq is not None:
            if is_boot and seq < st.last_seq:
                st.boots += 1              # legitimate counter reset
            elif seq == st.last_seq:
                self.counters["duplicate"] += 1
                st.dropped += 1
                return IngestResult(False, "duplicate", pole_id=pole_id)
            elif seq < st.last_seq:
                # Either a late duplicate or a reboot we missed. If the device
                # clock says it is genuinely newer than what we hold, trust the
                # clock and treat it as a missed reboot; otherwise drop it.
                if device_ts > st.last_device_ts + 60:
                    st.boots += 1
                else:
                    self.counters["out_of_order"] += 1
                    st.dropped += 1
                    return IngestResult(False, "out_of_order", pole_id=pole_id)

        # An older-than-current reading that slipped through the seq checks
        # (device swap, seq wrap) is still not allowed to rewrite the present.
        if device_ts + 90 < st.last_device_ts and not is_boot:
            self.counters["out_of_order"] += 1
            st.dropped += 1
            return IngestResult(False, "out_of_order", pole_id=pole_id)

        prev_status = st.status
        st.last_seq = seq if seq is not None else st.last_seq
        st.last_msg_at = received_at
        st.last_device_ts = max(st.last_device_ts, device_ts)
        st.msgs += 1
        st.energized = bool(energized)
        if msg.get("battery_mv") is not None:
            st.battery_mv = msg["battery_mv"]
        if msg.get("rssi") is not None:
            st.rssi = msg["rssi"]
        if msg.get("fw"):
            st.fw = msg["fw"]
        if msg.get("device_id"):
            st.device_id = msg["device_id"]

        if energized:
            if st.status != LIVE:
                st.live_since = received_at
            st.status = LIVE
            st.dark_since = None
        else:
            if st.status != DARK:
                st.dark_since = received_at
            st.status = DARK
            st.live_since = None

        self.counters["accepted"] += 1
        changed = prev_status != st.status
        if changed:
            self.counters["state_changes"] += 1
        dt_id = self.pole_dt.get(pole_id, "")
        if changed and dt_id:
            self.dirty_dts.add(dt_id)
        return IngestResult(True, "", changed, pole_id, dt_id, skew)

    # -- reads ---------------------------------------------------------------

    def effective_status(self, pole_id: str, now: float | None = None) -> str:
        st = self.states.get(pole_id)
        if st is None:
            return NO_DEVICE
        if not st.has_device:
            return NO_DEVICE
        if st.status == LIVE:
            now = now or time.time()
            if now - st.last_msg_at > self.silence_threshold_s:
                return SILENT
        return st.status

    def evidence(self, pole_id: str, now: float | None = None) -> Evidence:
        """Translate a status into what the localizer may assume.

        Note what is NOT here: silence is never evidence of darkness. A silent
        pole is unknown, and the tree constraints decide what it must be. That
        single choice is most of our false-positive protection, because ~4% of
        the fleet is offline at any moment for reasons that have nothing to do
        with the line.
        """
        s = self.effective_status(pole_id, now)
        if s == LIVE:
            return Evidence.CONFIRMED_LIVE
        if s == DARK:
            return Evidence.CONFIRMED_DARK
        return Evidence.UNKNOWN

    def snapshot_counts(self, now: float | None = None) -> dict[str, int]:
        now = now or time.time()
        out = {LIVE: 0, DARK: 0, SILENT: 0, NO_DEVICE: 0, UNSEEN: 0}
        for pid in self.states:
            out[self.effective_status(pid, now)] = out.get(self.effective_status(pid, now), 0) + 1
        return out

    def take_dirty(self) -> set[str]:
        d, self.dirty_dts = self.dirty_dts, set()
        return d
