"""The fault simulator.

This is the only component that knows the real wiring. It reads
`ground_truth_topology.csv`, which the detection system never touches, so that
when it darkens "everything downstream of P-024431" it darkens the poles that
would actually go dark - not the poles our inference *thinks* are downstream.
Without that separation the whole evaluation would be circular.

It models the device fleet honestly, because the awkward parts of the fleet are
where the assignment lives:

  * ~4% of devices are offline at any moment and never report anything.
  * Firmware 1.2.x (~8%) never sends `power_lost`; it just stops heartbeating.
  * A dying gasp succeeds ~70% of the time, and not at all below 3200 mV.
  * Heartbeats are every 15 min with +-45 s of jitter.
  * Device clocks are off by up to +-90 s, in both directions.
  * Delivery is at-least-once: duplicates and out-of-order arrivals happen, and
    a device that was offline retries hours later.

Messages are not delivered instantly. They go into an outbox with a delivery
time, which is what produces realistic reordering rather than a shuffled list.
"""

from __future__ import annotations

import heapq
import itertools
import random
import time
from dataclasses import dataclass
from datetime import UTC, datetime

HEARTBEAT_S = 900.0
HEARTBEAT_JITTER_S = 45.0
GASP_SUCCESS = 0.70
GASP_MIN_MV = 3200
RESTORE_BOOT_DELAY = (2.0, 12.0)
RESTORE_CONFIRM_DELAY = (3.0, 20.0)


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).isoformat().replace("+00:00", "Z")


@dataclass
class Device:
    pole_id: str
    device_id: str
    fw: str
    online: bool = True
    battery_mv: int = 3600
    rssi: int = -80
    clock_offset_s: float = 0.0
    seq: int = 0
    next_heartbeat: float = 0.0
    energized: bool = True
    lamp_fault: bool = False          # pole reports dark although the line is live

    def bump(self) -> int:
        self.seq += 1
        return self.seq


@dataclass
class ActiveFault:
    fault_id: str
    kind: str                          # span | dt | feeder | lamp | scheduled
    target: str                        # pole_id / dt_id / feeder_id
    started_at: float
    dark_poles: set[str]
    label: str = ""
    scheduled_outage_id: str | None = None
    # Ground truth, kept on the fault so the console can grade the system's
    # answer against what was actually broken without re-deriving it.
    dt_id: str | None = None
    upstream_pole: str | None = None
    downstream_pole: str | None = None
    # Gasps this fault produced, counted per fault rather than globally. The
    # global counters cannot answer "how much evidence did *this* break emit",
    # which is the number that explains a low-confidence localization.
    gasps_sent: int = 0
    gasps_lost: int = 0
    repaired_at: float | None = None

    @property
    def gasp_summary(self) -> dict:
        return {"sent": self.gasps_sent, "lost": self.gasps_lost}


class Simulator:
    """Drives synthetic telemetry for the whole subdivision."""

    def __init__(self, poles: dict, dt_poles: dict[str, list[str]],
                 feeder_dts: dict[str, list[str]], ground_truth: dict[str, dict],
                 seed: int = 4242, offline_fraction: float = 0.04,
                 duplicate_rate: float = 0.04, reorder_rate: float = 0.15,
                 clock_skew_s: float = 90.0):
        self.rng = random.Random(seed)
        self.poles = poles
        self.dt_poles = dt_poles
        self.feeder_dts = feeder_dts
        self.truth = ground_truth
        self.duplicate_rate = duplicate_rate
        self.reorder_rate = reorder_rate
        self.clock_skew_s = clock_skew_s

        # True children, from the ground truth file only.
        self.true_children: dict[str | None, list[str]] = {}
        for pid, row in ground_truth.items():
            self.true_children.setdefault(row["parent"], []).append(pid)

        self.devices: dict[str, Device] = {}
        now = time.time()
        for pid, p in poles.items():
            device_id = getattr(p, "device_id", "") or ""
            if not device_id:
                continue
            fw = ground_truth.get(pid, {}).get("fw") or "1.4.2"
            self.devices[pid] = Device(
                pole_id=pid,
                device_id=device_id,
                fw=fw,
                online=self.rng.random() > offline_fraction,
                battery_mv=self.rng.randint(3250, 3700),
                rssi=self.rng.randint(-110, -60),
                clock_offset_s=self.rng.uniform(-clock_skew_s, clock_skew_s),
                next_heartbeat=now + self.rng.uniform(0, HEARTBEAT_S),
            )

        self._outbox: list[tuple[float, int, dict]] = []
        self._counter = itertools.count()
        self.faults: dict[str, ActiveFault] = {}
        # Repaired faults, newest first. Kept so the console can still show how
        # the ticket for a fault ended after the fault itself is gone - the
        # verify-and-close half of the lifecycle is the half worth watching.
        self.history: list[ActiveFault] = []
        self._fault_seq = itertools.count(1)
        self.stats = {"emitted": 0, "gasps_sent": 0, "gasps_lost": 0, "duplicates": 0}

    # -- ground-truth queries ------------------------------------------------

    def true_downstream(self, pole_id: str) -> set[str]:
        """Poles that really go dark when the span above `pole_id` fails."""
        out: set[str] = set()
        stack = [pole_id]
        while stack:
            cur = stack.pop()
            if cur in out:
                continue
            out.add(cur)
            stack.extend(self.true_children.get(cur, ()))
        return out

    def true_parent(self, pole_id: str) -> str | None:
        return self.truth.get(pole_id, {}).get("parent")

    def random_span_target(self, dt_id: str | None = None,
                           min_downstream: int = 3) -> tuple[str, str] | None:
        """Pick a real span to break: returns (dt_id, downstream_pole)."""
        candidates = list(self.dt_poles.get(dt_id, [])) if dt_id else list(self.poles)
        self.rng.shuffle(candidates)
        for pid in candidates[:4000]:
            if self.true_parent(pid) is None:
                continue
            if len(self.true_downstream(pid)) >= min_downstream:
                return (self.poles[pid].dt_id, pid)
        return None

    # -- injecting -----------------------------------------------------------

    def inject_span_fault(self, pole_id: str, now: float | None = None) -> ActiveFault:
        now = now or time.time()
        dark = self.true_downstream(pole_id)
        parent = self.true_parent(pole_id)
        f = ActiveFault(
            fault_id=f"SIM-{next(self._fault_seq):04d}",
            kind="span",
            target=pole_id,
            started_at=now,
            dark_poles=dark,
            label=f"span {parent} -> {pole_id}",
            dt_id=getattr(self.poles.get(pole_id), "dt_id", None),
            upstream_pole=parent,
            downstream_pole=pole_id,
        )
        self._apply_darkness(f, now)
        return f

    def inject_dt_fault(self, dt_id: str, now: float | None = None) -> ActiveFault:
        now = now or time.time()
        dark = set(self.dt_poles.get(dt_id, []))
        f = ActiveFault(
            fault_id=f"SIM-{next(self._fault_seq):04d}",
            kind="dt", target=dt_id, started_at=now, dark_poles=dark,
            label=f"transformer {dt_id} / its HT fuse", dt_id=dt_id,
        )
        self._apply_darkness(f, now)
        return f

    def inject_feeder_fault(self, feeder_id: str, now: float | None = None) -> ActiveFault:
        now = now or time.time()
        dark: set[str] = set()
        for dt_id in self.feeder_dts.get(feeder_id, []):
            dark |= set(self.dt_poles.get(dt_id, []))
        f = ActiveFault(
            fault_id=f"SIM-{next(self._fault_seq):04d}",
            kind="feeder", target=feeder_id, started_at=now, dark_poles=dark,
            label=f"11 kV feeder {feeder_id}",
        )
        self._apply_darkness(f, now)
        return f

    def inject_scheduled_outage(self, scope: str, target_id: str, outage_id: str,
                                now: float | None = None) -> ActiveFault:
        """A planned shutdown looks exactly like a fault on the wire. That is the
        point: the only thing that makes it different is the published feed."""
        now = now or time.time()
        if scope == "feeder":
            dark: set[str] = set()
            for dt_id in self.feeder_dts.get(target_id, []):
                dark |= set(self.dt_poles.get(dt_id, []))
        else:
            dark = set(self.dt_poles.get(target_id, []))
        f = ActiveFault(
            fault_id=f"SIM-{next(self._fault_seq):04d}",
            kind="scheduled", target=target_id, started_at=now, dark_poles=dark,
            label=f"planned shutdown of {target_id}", scheduled_outage_id=outage_id,
            dt_id=target_id if scope == "dt" else None,
        )
        self._apply_darkness(f, now)
        return f

    def inject_lamp_fault(self, pole_id: str, now: float | None = None) -> ActiveFault:
        """One pole's own lamp circuit fails. It reports dark; nothing downstream
        of it is affected. Physically impossible as a line fault, and the system
        must recognise that and not raise an outage."""
        now = now or time.time()
        f = ActiveFault(
            fault_id=f"SIM-{next(self._fault_seq):04d}",
            kind="lamp", target=pole_id, started_at=now, dark_poles={pole_id},
            label=f"lamp circuit at {pole_id}",
            dt_id=getattr(self.poles.get(pole_id), "dt_id", None),
            downstream_pole=pole_id,
        )
        dev = self.devices.get(pole_id)
        if dev:
            dev.lamp_fault = True
            dev.energized = False
            self._emit(self._msg(dev, "power_lost", False, now), now + self.rng.uniform(0.2, 2.0))
            f.gasps_sent = 1
            self.stats["gasps_sent"] += 1
        self.faults[f.fault_id] = f
        return f

    def kill_device(self, pole_id: str, now: float | None = None) -> bool:
        """A modem dies while the line is perfectly healthy. The pole simply goes
        quiet. This must never become an outage ticket."""
        dev = self.devices.get(pole_id)
        if not dev:
            return False
        dev.online = False
        return True

    def revive_device(self, pole_id: str) -> bool:
        dev = self.devices.get(pole_id)
        if not dev:
            return False
        dev.online = True
        dev.next_heartbeat = time.time() + self.rng.uniform(0, 20)
        return True

    def _apply_darkness(self, f: ActiveFault, now: float) -> None:
        self.faults[f.fault_id] = f
        for pid in f.dark_poles:
            dev = self.devices.get(pid)
            if dev is None:
                continue                      # no device fitted: silent by nature
            was_dark = not dev.energized
            dev.energized = False
            if was_dark:
                continue                      # already dark from another fault
            if not dev.online:
                continue                      # already dead: cannot report
            if dev.fw.startswith("1.2"):
                f.gasps_lost += 1              # firmware never sends power_lost
                continue
            if dev.battery_mv < GASP_MIN_MV or self.rng.random() > GASP_SUCCESS:
                f.gasps_lost += 1
                continue
            f.gasps_sent += 1
            # The gasp leaves within a second or two of the supply dropping.
            self._emit(self._msg(dev, "power_lost", False, now),
                       now + self.rng.uniform(0.2, 2.5))
        self.stats["gasps_sent"] += f.gasps_sent
        self.stats["gasps_lost"] += f.gasps_lost

    # -- repairing -----------------------------------------------------------

    def repair(self, fault_id: str, now: float | None = None) -> ActiveFault | None:
        now = now or time.time()
        f = self.faults.pop(fault_id, None)
        if f is None:
            return None
        f.repaired_at = now
        self.history = [f, *self.history][:20]
        if f.kind == "lamp":
            dev = self.devices.get(f.target)
            if dev:
                dev.lamp_fault = False
                dev.energized = True
                self._emit(self._msg(dev, "boot", True, now), now + self.rng.uniform(*RESTORE_BOOT_DELAY))
            return f

        still_dark: set[str] = set()
        for other in self.faults.values():
            still_dark |= other.dark_poles

        for pid in f.dark_poles:
            if pid in still_dark:
                continue                       # another fault keeps this pole dark
            dev = self.devices.get(pid)
            if dev is None:
                continue
            dev.energized = True
            if not dev.online:
                continue
            # On power return the device boots (seq resets) and then confirms.
            boot_at = now + self.rng.uniform(*RESTORE_BOOT_DELAY)
            dev.seq = 0
            self._emit(self._msg(dev, "boot", True, now, seq_override=0), boot_at)
            self._emit(self._msg(dev, "power_restored", True, now),
                       boot_at + self.rng.uniform(*RESTORE_CONFIRM_DELAY))
            dev.next_heartbeat = boot_at + HEARTBEAT_S + self.rng.uniform(-HEARTBEAT_JITTER_S,
                                                                         HEARTBEAT_JITTER_S)
        return f

    # -- message plumbing ----------------------------------------------------

    def _msg(self, dev: Device, event: str, energized: bool, event_time: float,
             seq_override: int | None = None) -> dict:
        seq = seq_override if seq_override is not None else dev.bump()
        if seq_override is not None:
            dev.seq = seq_override
        return {
            "device_id": dev.device_id,
            "pole_id": dev.pole_id,
            "event": event,
            "energized": energized,
            # The device stamps its own clock, which is wrong by up to +-90 s.
            "ts": iso(event_time + dev.clock_offset_s),
            "seq": seq,
            "battery_mv": dev.battery_mv,
            "rssi": dev.rssi,
            "fw": dev.fw,
        }

    def _emit(self, msg: dict, deliver_at: float) -> None:
        heapq.heappush(self._outbox, (deliver_at, next(self._counter), msg))
        self.stats["emitted"] += 1
        if self.rng.random() < self.duplicate_rate:
            # At-least-once delivery: the same message arrives twice.
            heapq.heappush(self._outbox,
                           (deliver_at + self.rng.uniform(0.5, 6.0), next(self._counter), dict(msg)))
            self.stats["duplicates"] += 1
        if self.rng.random() < self.reorder_rate:
            # Network jitter: hold this one back so a later message overtakes it.
            item = heapq.heappop(self._outbox)
            heapq.heappush(self._outbox,
                           (item[0] + self.rng.uniform(1.0, 8.0), item[1], item[2]))

    def tick(self, now: float | None = None) -> list[dict]:
        """Return every message that has become due since the last call."""
        now = now or time.time()
        out: list[dict] = []
        for dev in self.devices.values():
            if not dev.online or not dev.energized:
                continue
            while dev.next_heartbeat <= now:
                self._emit(self._msg(dev, "heartbeat", True, dev.next_heartbeat),
                           dev.next_heartbeat)
                dev.next_heartbeat += HEARTBEAT_S + self.rng.uniform(-HEARTBEAT_JITTER_S,
                                                                    HEARTBEAT_JITTER_S)
        while self._outbox and self._outbox[0][0] <= now:
            out.append(heapq.heappop(self._outbox)[2])
        return out

    def drain(self) -> list[dict]:
        """Deliver everything pending regardless of schedule. Used by tests and
        by the eval harness, which have no wall clock to wait on."""
        out = [item[2] for item in sorted(self._outbox)]
        self._outbox.clear()
        return out

    @staticmethod
    def gasps_for(faults: list[ActiveFault]) -> dict:
        """Gasps one injection produced, versus how many were lost.

        Reported over the whole injection, so a storm of three breaks reports
        all three. `tick()` only returns messages that are already due and a
        gasp is scheduled 0.2-2.5 s out, so counting what `tick()` returned at
        injection time under-reports this badly. These are the real numbers.
        """
        return {
            "dying_gasps_sent": sum(f.gasps_sent for f in faults),
            "dying_gasps_lost": sum(f.gasps_lost for f in faults),
            "note": "lost = firmware 1.2.x, dead modem, low capacitor, or the 30% "
                    "of transmissions that simply fail",
        }

    def fault_basics(self, f: ActiveFault, now: float | None = None) -> dict:
        """Ground truth for one fault, in the shape the console renders."""
        now = now or time.time()
        return {
            "fault_id": f.fault_id,
            "kind": f.kind,
            "target": f.target,
            "label": f.label,
            "dt_id": f.dt_id,
            "upstream_pole": f.upstream_pole,
            "downstream_pole": f.downstream_pole,
            "scheduled_outage_id": f.scheduled_outage_id,
            "started_at": f.started_at,
            "age_s": round(now - f.started_at, 1),
            "repaired_at": f.repaired_at,
            "repaired_s_ago": round(now - f.repaired_at, 1) if f.repaired_at else None,
            "dark_poles": len(f.dark_poles),
            "gasps": f.gasp_summary,
        }

    def state_summary(self) -> dict:
        now = time.time()
        return {
            "devices": len(self.devices),
            "devices_online": sum(1 for d in self.devices.values() if d.online),
            "devices_offline": sum(1 for d in self.devices.values() if not d.online),
            "poles_dark": sum(1 for d in self.devices.values() if not d.energized),
            "queued_messages": len(self._outbox),
            "active_faults": [self.fault_basics(f, now) for f in self.faults.values()],
            **self.stats,
        }
