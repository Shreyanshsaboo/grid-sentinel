"""The engine: everything that runs on a timer.

Three loops:

  telemetry writer   batches accepted messages into the archive          (ingest.py)
  detection          re-localizes the transformers whose poles changed   (here)
  simulator          produces the heartbeat baseline and fault telemetry (here)

The detection loop is deliberately dirty-driven. `StateStore.apply` marks a
transformer dirty when one of its poles actually changes liveness, so a quiet
subdivision costs one set lookup every three seconds, and an outage costs a
linear pass over the one transformer involved. Every fifth pass is a full sweep
so that slow evidence - a pole that has now been silent long enough to stop
counting as live - is not missed.
"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

from app.core.hub import Hub
from app.core.incidents import IncidentManager
from app.core.ingest import IngestPipeline
from app.core.localize import Localizer
from app.core.registry import build_graph, load_ground_truth
from app.core.scheduled import ScheduledOutageService, default_windows
from app.core.state import StateStore
from app.sim.simulator import Simulator

log = logging.getLogger(__name__)

FULL_SWEEP_EVERY = 5


class Engine:
    def __init__(self, settings, session_factory):
        self.s = settings
        self.session_factory = session_factory
        self.hub = Hub()
        self.graph = None
        self.state = StateStore(silence_threshold_s=settings.silence_threshold_s,
                                stale_max_age_s=settings.stale_message_max_age_s)
        self.ingest: IngestPipeline | None = None
        self.localizer: Localizer | None = None
        self.incidents: IncidentManager | None = None
        self.scheduled = ScheduledOutageService(settings.scheduled_overrun_grace_s)
        self.simulator: Simulator | None = None
        self._tasks: list[asyncio.Task] = []
        self._stop = asyncio.Event()
        self._pass = 0
        self.metrics = {"passes": 0, "last_pass_ms": 0.0, "max_pass_ms": 0.0,
                        "started_at": time.time()}

    # -- lifecycle -----------------------------------------------------------

    async def start(self, data_dir: Path) -> None:
        t0 = time.perf_counter()
        self.graph = build_graph(data_dir)
        self.state.prime(self.graph.poles)
        self.state.assume_all_live()
        self.localizer = Localizer(self.graph, self.state, self.s.cluster_radius_m)
        self.ingest = IngestPipeline(
            self.state, self.session_factory,
            queue_max=self.s.ingest_queue_max, flush_ms=self.s.ingest_flush_ms,
            flush_rows=self.s.ingest_flush_rows,
            retention_rows=self.s.telemetry_retention_rows)

        await self.scheduled.load(self.session_factory)
        if not self.scheduled.windows:
            any_feeder = next(iter(self.graph.feeder_dts))
            any_dt = self.graph.feeder_dts[any_feeder][0]
            for w in default_windows(time.time(), any_feeder, any_dt):
                await self.scheduled.upsert(self.session_factory, w)

        self.incidents = IncidentManager(
            self.graph, self.state, self.session_factory, self.scheduled, self.s,
            broadcast=self.hub.broadcast)
        await self.incidents.load_open()

        if self.s.simulator_enabled:
            truth = load_ground_truth(data_dir / "ground_truth_topology.csv")
            self.simulator = Simulator(
                self.graph.poles, self.graph.dt_poles, self.graph.feeder_dts, truth,
                offline_fraction=self.s.sim_offline_fleet_fraction,
                duplicate_rate=self.s.sim_duplicate_rate,
                reorder_rate=self.s.sim_reorder_rate,
                clock_skew_s=self.s.sim_clock_skew_s)
            # Align the simulator's device fleet with the state we just seeded so
            # the two do not disagree about who is online.
            for pole_id, dev in self.simulator.devices.items():
                st = self.state.states.get(pole_id)
                if st:
                    st.fw = dev.fw
                    if not dev.online:
                        # A device that is offline right now has not spoken for a
                        # long time, and the localizer must know that so it does
                        # not read its silence as an outage signal.
                        st.last_msg_at = time.time() - self.s.silence_threshold_s - 60

        await self.ingest.start()
        self._stop.clear()
        self._tasks = [
            asyncio.create_task(self._detection_loop(), name="detection"),
        ]
        if self.simulator is not None:
            self._tasks.append(asyncio.create_task(self._simulator_loop(), name="simulator"))
        log.info("engine ready in %.2fs", time.perf_counter() - t0)

    async def stop(self) -> None:
        self._stop.set()
        for t in self._tasks:
            t.cancel()
        if self.ingest:
            await self.ingest.stop()
            await self.ingest.flush_once()

    # -- loops ---------------------------------------------------------------

    async def _detection_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.s.detection_interval_s)
            except TimeoutError:
                pass
            if self._stop.is_set():
                return
            try:
                await self.detection_pass()
            except Exception:
                log.exception("detection pass failed")

    async def detection_pass(self, now: float | None = None,
                             force_full: bool = False) -> list[dict]:
        now = now or time.time()
        t0 = time.perf_counter()
        self._pass += 1
        if force_full:
            self._pass = FULL_SWEEP_EVERY * ((self._pass // FULL_SWEEP_EVERY) + 1)
        dirty = self.state.take_dirty()
        # Open tickets and debouncing candidates must be re-evaluated even if no
        # pole under them moved, because restoration and debounce are both about
        # the passage of time, not about new messages.
        for inc in self.incidents.open.values():
            if inc.hypothesis.dt_id:
                dirty.add(inc.hypothesis.dt_id)
            else:
                dirty.update(self.graph.feeder_dts.get(inc.hypothesis.feeder_id, []))
        for p in self.incidents.pending.values():
            if p.hypothesis.dt_id:
                dirty.add(p.hypothesis.dt_id)

        targets = None if self._pass % FULL_SWEEP_EVERY == 0 else sorted(dirty)
        if targets is not None and not targets:
            return []

        result = self.localizer.run(targets, now=now)
        events = await self.incidents.apply(result, now=now, full_sweep=targets is None)

        elapsed = (time.perf_counter() - t0) * 1000
        self.metrics["passes"] += 1
        self.metrics["last_pass_ms"] = round(elapsed, 2)
        self.metrics["max_pass_ms"] = round(max(self.metrics["max_pass_ms"], elapsed), 2)
        if events:
            for ev in events:
                await self.hub.broadcast(ev)
        return events

    async def _simulator_loop(self) -> None:
        """Steady-state telemetry. Without this the console is a still photo."""
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=1.0)
            except TimeoutError:
                pass
            if self._stop.is_set():
                return
            try:
                msgs = self.simulator.tick()
                if msgs:
                    self.ingest.submit_many(msgs)
            except Exception:
                log.exception("simulator tick failed")

    # -- introspection -------------------------------------------------------

    def health(self) -> dict:
        counts = self.state.snapshot_counts()
        det = self.incidents.metrics["detect_latency_s"] if self.incidents else []
        ver = self.incidents.metrics["verify_latency_s"] if self.incidents else []
        return {
            "uptime_s": round(time.time() - self.metrics["started_at"], 1),
            "network": self.graph.stats() if self.graph else {},
            "pole_states": counts,
            "detection": {**self.metrics,
                          "interval_s": self.s.detection_interval_s},
            "ingest": self.ingest.snapshot() if self.ingest else {},
            "incidents": {
                "open": len(self.incidents.open) if self.incidents else 0,
                "debouncing": len(self.incidents.pending) if self.incidents else 0,
                **{k: v for k, v in (self.incidents.metrics if self.incidents else {}).items()
                   if not isinstance(v, list)},
                "detect_latency_p95_s": _p95(det),
                "verify_latency_p95_s": _p95(ver),
            },
            "websocket_clients": self.hub.client_count,
            "simulator": self.simulator.state_summary() if self.simulator else None,
        }


def _p95(values: list[float]) -> float | None:
    if not values:
        return None
    s = sorted(values)
    return round(s[min(len(s) - 1, int(0.95 * len(s)))], 2)
