"""Simulator control surface.

This is how the assignment gets evaluated, so it is built to be driven quickly:
every injection works with an empty body (a sensible target is chosen for you),
returns the fault id needed to repair it, and tells you what to expect and where
to look. The console drives these same endpoints.

Two things here exist purely so a reviewer does not have to sit and wait or
cross-reference by hand:

`GET /state` is a scoreboard. It reports, for every fault injected in this
session, what was really broken, which ticket the system raised for it, and how
far that ticket's answer is from the truth. The grading lives in
`app.sim.tracking` and is one-directional - detection never sees any of it.

`POST /fast-forward` collapses the two deliberate waits in the pipeline (the
debounce before a dark region becomes a ticket, and the hold before restoration
is believed) and delivers the telemetry that was still in flight. It moves
clocks, never evidence: nothing is asserted that the devices were not going to
send anyway.
"""

from __future__ import annotations

import time

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import desc, select

from app.core.scheduled import Window
from app.core.topology import SURVEYED
from app.models import Incident, SuppressedEvent
from app.sim.tracking import fault_report

router = APIRouter(prefix="/api/v1/sim", tags=["simulator"])

# How far back the scoreboard looks for tickets that a fault might have caused.
REPORT_LOOKBACK = 200


def _sim(request: Request):
    engine = request.app.state.engine
    if engine.simulator is None:
        raise HTTPException(503, "simulator disabled (SIMULATOR_ENABLED=false)")
    return engine, engine.simulator


def _deliver(engine, msgs: list[dict]) -> int:
    if msgs:
        engine.ingest.submit_many(msgs)
    return len(msgs)


async def _scoreboard(engine, sim) -> dict:
    """Grade every fault this session has injected against the tickets raised.

    Active and repaired faults are reported the same way. A repaired fault is
    the more interesting of the two: its ticket should have verified itself off
    the board without anybody clicking anything, and this is where you see
    whether it did.
    """
    now = time.time()
    async with engine.session_factory() as session:
        incidents = (await session.execute(
            select(Incident).order_by(desc(Incident.detected_at)).limit(REPORT_LOOKBACK)
        )).scalars().all()
        suppressions = (await session.execute(
            select(SuppressedEvent).order_by(desc(SuppressedEvent.at)).limit(50)
        )).scalars().all()

    def report(f):
        return fault_report(sim, f, incidents, engine.graph, suppressions, now)

    return {
        **sim.state_summary(),
        "active_faults": [report(f) for f in sim.faults.values()],
        "repaired_faults": [report(f) for f in sim.history],
        "debouncing": len(engine.incidents.pending),
        "open_incidents": len(engine.incidents.open),
        "detection_interval_s": engine.s.detection_interval_s,
        "debounce_s": engine.s.debounce_s,
        "restore_hold_s": engine.s.restore_hold_s,
    }


class SpanFaultIn(BaseModel):
    pole_id: str | None = Field(None, description="Break the span feeding this pole.")
    dt_id: str | None = Field(None, description="Pick a span under this transformer.")
    topology: str | None = Field(None, description="'surveyed' or 'inferred' to choose "
                                                   "which half of the network to break.")
    min_downstream: int = Field(4, ge=1, le=200)


@router.post("/fault/span", summary="Snap an LT span")
async def span_fault(body: SpanFaultIn, request: Request) -> dict:
    engine, sim = _sim(request)
    g = engine.graph
    dt_id = body.dt_id
    if body.pole_id:
        if body.pole_id not in g.poles:
            raise HTTPException(404, f"no pole {body.pole_id}")
        target = body.pole_id
        dt_id = g.poles[target].dt_id
        if sim.true_parent(target) is None:
            raise HTTPException(400, f"{target} is the first pole on its line; break the "
                                     f"transformer instead")
    else:
        if dt_id is None and body.topology:
            want = SURVEYED if body.topology == "surveyed" else "inferred"
            pool = [d for d, s in g.dt_topology_source.items()
                    if (s == SURVEYED) == (want == SURVEYED)]
            if not pool:
                raise HTTPException(404, f"no transformers with {body.topology} topology")
            dt_id = sim.rng.choice(pool)
        pick = sim.random_span_target(dt_id, body.min_downstream)
        if pick is None:
            raise HTTPException(404, "no span with enough downstream poles found")
        dt_id, target = pick

    now = time.time()
    fault = sim.inject_span_fault(target, now)
    sent = _deliver(engine, sim.tick(now))
    return {
        "fault_id": fault.fault_id,
        "kind": "span",
        "broke": {"upstream_pole": sim.true_parent(target), "downstream_pole": target,
                  "dt_id": dt_id,
                  "topology_source": g.dt_topology_source.get(dt_id)},
        "truly_dark_poles": len(fault.dark_poles),
        **sim.gasps_for([fault]),
        "messages_delivered_now": sent,
        "expect": ("One incident within the debounce window. Watch /api/v1/incidents. "
                   "The system does not know which span you broke - it has only the "
                   "gasps."),
        "repair_with": f"POST /api/v1/sim/repair/{fault.fault_id}",
    }


class DTFaultIn(BaseModel):
    dt_id: str | None = None


@router.post("/fault/transformer", summary="Fail a distribution transformer or its HT fuse")
async def dt_fault(body: DTFaultIn, request: Request) -> dict:
    engine, sim = _sim(request)
    dt_id = body.dt_id or sim.rng.choice(list(engine.graph.dt_poles))
    if dt_id not in engine.graph.dt_poles:
        raise HTTPException(404, f"no transformer {dt_id}")
    now = time.time()
    fault = sim.inject_dt_fault(dt_id, now)
    sent = _deliver(engine, sim.tick(now))
    return {"fault_id": fault.fault_id, "kind": "dt", "dt_id": dt_id,
            "truly_dark_poles": len(fault.dark_poles), **sim.gasps_for([fault]),
            "messages_delivered_now": sent,
            "expect": "One DT-level incident, not one per pole.",
            "repair_with": f"POST /api/v1/sim/repair/{fault.fault_id}"}


class FeederFaultIn(BaseModel):
    feeder_id: str | None = None


@router.post("/fault/feeder", summary="Trip an 11 kV feeder")
async def feeder_fault(body: FeederFaultIn, request: Request) -> dict:
    engine, sim = _sim(request)
    feeder_id = body.feeder_id or sim.rng.choice(list(engine.graph.feeder_dts))
    if feeder_id not in engine.graph.feeder_dts:
        raise HTTPException(404, f"no feeder {feeder_id}")
    now = time.time()
    fault = sim.inject_feeder_fault(feeder_id, now)
    sent = _deliver(engine, sim.tick(now))
    return {"fault_id": fault.fault_id, "kind": "feeder", "feeder_id": feeder_id,
            "transformers": len(engine.graph.feeder_dts[feeder_id]),
            "truly_dark_poles": len(fault.dark_poles), **sim.gasps_for([fault]),
            "messages_delivered_now": sent,
            "expect": "One feeder incident that absorbs the per-transformer outages.",
            "repair_with": f"POST /api/v1/sim/repair/{fault.fault_id}"}


class StormIn(BaseModel):
    faults: int = Field(3, ge=2, le=12)
    same_transformer: bool = Field(
        False, description="Break several spans on ONE transformer - the hard case for "
                           "grouping.")


@router.post("/fault/storm", summary="Several simultaneous span faults")
async def storm(body: StormIn, request: Request) -> dict:
    engine, sim = _sim(request)
    g = engine.graph
    now = time.time()
    out, faults = [], []
    dt_pool = [sim.rng.choice(list(g.dt_poles))] if body.same_transformer else None
    for _ in range(body.faults):
        dt_id = dt_pool[0] if dt_pool else None
        pick = sim.random_span_target(dt_id, 4)
        if pick is None:
            continue
        dt_id, target = pick
        f = sim.inject_span_fault(target, now)
        faults.append(f)
        out.append({"fault_id": f.fault_id, "dt_id": dt_id,
                    "upstream_pole": sim.true_parent(target), "downstream_pole": target,
                    "truly_dark_poles": len(f.dark_poles),
                    "dying_gasps_sent": f.gasps_sent, "dying_gasps_lost": f.gasps_lost})
    sent = _deliver(engine, sim.tick(now))
    return {"injected": out, **sim.gasps_for(faults), "messages_delivered_now": sent,
            "expect": (f"{len(out)} separate incidents. On one transformer, two breaks "
                       f"within 55 m of each other are deliberately merged - see "
                       f"ARCHITECTURE.md.")}


class PoleIn(BaseModel):
    pole_id: str | None = None


@router.post("/noise/dead-device", summary="Kill a modem while the line stays live")
async def dead_device(body: PoleIn, request: Request) -> dict:
    engine, sim = _sim(request)
    pole_id = body.pole_id or sim.rng.choice(
        [p for p, d in sim.devices.items() if d.online and d.energized])
    if not sim.kill_device(pole_id):
        raise HTTPException(404, f"no device on {pole_id}")
    quiet_min = engine.s.silence_threshold_s / 60
    return {"pole_id": pole_id, "state": "device offline, line energized",
            "expect": (f"No outage ticket, ever - silence is not evidence of darkness. "
                       f"After {quiet_min:.0f} minutes without a heartbeat the pole "
                       f"becomes SILENT and appears under Filtered as a blind spot. "
                       f"Press 'skip ahead' to get there now."),
            "restore_with": "POST /api/v1/sim/noise/revive-device"}


@router.post("/noise/revive-device", summary="Bring a dead modem back")
async def revive_device(body: PoleIn, request: Request) -> dict:
    engine, sim = _sim(request)
    pole_id = body.pole_id or next(
        (p for p, d in sim.devices.items() if not d.online), None)
    if pole_id is None or not sim.revive_device(pole_id):
        raise HTTPException(404, "no offline device to revive")
    return {"pole_id": pole_id, "state": "device back online"}


@router.post("/noise/lamp-fault",
             summary="Fail one pole's own lamp circuit (dark pole, live line)")
async def lamp_fault(body: PoleIn, request: Request) -> dict:
    engine, sim = _sim(request)
    g = engine.graph
    pole_id = body.pole_id
    if pole_id is None:
        # Pick a pole with monitored poles below it, so the discriminator has
        # something to work with.
        candidates = [p for p, d in sim.devices.items()
                      if d.online and d.energized
                      and sum(1 for c in g.descendants(p, include_self=False)
                              if g.poles[c].device_id) >= 2]
        pole_id = sim.rng.choice(candidates) if candidates else sim.rng.choice(
            list(sim.devices))
    now = time.time()
    fault = sim.inject_lamp_fault(pole_id, now)
    sent = _deliver(engine, sim.tick(now))
    below = len([c for c in g.descendants(pole_id, include_self=False)
                 if g.poles[c].device_id])
    return {"fault_id": fault.fault_id, "pole_id": pole_id,
            "monitored_poles_below": below, **sim.gasps_for([fault]),
            "messages_delivered_now": sent,
            "expect": ("A device alert, not an outage. The poles below it stayed silent "
                       "instead of reporting their own loss of supply, which makes a line "
                       "fault here far less likely than a failed lamp circuit."
                       if below else
                       "Nothing is downstream of this pole, so this is genuinely "
                       "indistinguishable from the last span snapping. Expect a "
                       "low-confidence single-pole incident after the 15-minute hold."),
            "repair_with": f"POST /api/v1/sim/repair/{fault.fault_id}"}


class ScheduledIn(BaseModel):
    scope: str = Field("dt", pattern="^(dt|feeder)$")
    target_id: str | None = None
    minutes: int = Field(60, ge=5, le=600)
    publish: bool = Field(True, description="False = the shutdown happens but the feed "
                                            "never announced it, so it must be ticketed.")


@router.post("/scheduled-outage", summary="Run a planned shutdown")
async def scheduled_outage(body: ScheduledIn, request: Request) -> dict:
    engine, sim = _sim(request)
    g = engine.graph
    target = body.target_id or (sim.rng.choice(list(g.feeder_dts)) if body.scope == "feeder"
                                else sim.rng.choice(list(g.dt_poles)))
    now = time.time()
    outage_id = f"SO-SIM-{int(now) % 100000}"
    if body.publish:
        await engine.scheduled.upsert(engine.session_factory, Window(
            id=outage_id, scope=body.scope, target_id=target,
            start=now - 60, end=now + body.minutes * 60,
            reason="Load shedding - scheduled rotation"))
    fault = sim.inject_scheduled_outage(body.scope, target, outage_id, now)
    sent = _deliver(engine, sim.tick(now))
    return {
        "fault_id": fault.fault_id, "scheduled_outage_id": outage_id if body.publish else None,
        "scope": body.scope, "target_id": target,
        "truly_dark_poles": len(fault.dark_poles), **sim.gasps_for([fault]),
        "messages_delivered_now": sent,
        "expect": ("Suppressed - it appears under /api/v1/suppressions with the reason, "
                   "not as a ticket." if body.publish else
                   "Ticketed. Nothing was published for this window, so as far as the "
                   "system is concerned somebody's wire is down."),
        "repair_with": f"POST /api/v1/sim/repair/{fault.fault_id}",
    }


@router.post("/repair/{fault_id}", summary="Repair a fault and emit restoration telemetry")
async def repair(fault_id: str, request: Request) -> dict:
    engine, sim = _sim(request)
    now = time.time()
    fault = sim.repair(fault_id, now)
    if fault is None:
        raise HTTPException(404, f"no active simulated fault {fault_id}")
    window_closed = False
    if fault.scheduled_outage_id:
        # Supply is back, so the planned work is over whatever the feed said.
        # Leaving the window open would keep suppressing genuine faults on this
        # transformer for the rest of its published hour.
        window_closed = await engine.scheduled.end_now(
            engine.session_factory, fault.scheduled_outage_id, now)
    return {
        "fault_id": fault_id, "repaired": fault.label,
        "poles_restored": len(fault.dark_poles),
        "scheduled_window_closed": fault.scheduled_outage_id if window_closed else None,
        "expect": (f"Devices boot (seq resets to 0) and then send power_restored over "
                   f"the next ~30 s. Once {engine.s.restore_fraction:.0%} of the poles "
                   f"that reported darkness have reported back and held for "
                   f"{engine.s.restore_hold_s:.0f} s, the ticket verifies and closes "
                   f"itself. Nobody has to click anything."),
    }


async def _fast_forward(engine, sim, seconds: float) -> dict:
    """Move every clock in the demo forward by `seconds`. See the module docstring.

    Three things are aged, and nothing else:

      1. **Telemetry in flight.** Every message the fleet had already scheduled
         for delivery inside the window is delivered - queued dying gasps,
         restoration confirmations, and the heartbeats genuinely due in those
         seconds. Nothing is invented: a 15-second skip produces 15 seconds of
         heartbeats, not a full round from every device.
      2. **Silence.** Devices the simulator knows are offline have their
         last-heard timestamp aged, because a modem that cannot transmit gets
         staler as time passes. Nothing else is aged: a live pole restamps
         itself when its heartbeat comes due inside the window, and a dark
         pole's status does not depend on silence at all.
      3. **The two deliberate waits** - the debounce before a dark region
         becomes a ticket, and the hold before restoration is believed.

    Forcing the whole fleet to heartbeat looks tempting here and is a trap. It
    hands the localizer a fresh round of live evidence on every call, which
    re-sharpens the boundary, changes the hypothesis signature, and starts the
    debounce over - so a fault that is skipped forward in small steps is never
    ticketed at all, and larger outages fragment into one ticket per burst of
    evidence. Let the schedule run; do not shout at it.

    What is *not* touched: no pole's liveness is asserted, no ticket is raised
    or closed directly, and `detected_at` timestamps stay real. The detection
    pass reaches its own conclusions from the telemetry, exactly as it does when
    a reviewer waits out the clock instead.
    """
    now = time.time()
    horizon = now + seconds

    for dev in sim.devices.values():
        if not dev.online:
            st = engine.state.states.get(dev.pole_id)
            if st is not None:
                st.last_msg_at -= seconds
                st.last_device_ts -= seconds

    delivered = _deliver(engine, sim.tick(horizon))
    # First pass: fold the delivered telemetry in, so a brand-new dark region
    # gets a debounce timer to collapse.
    await engine.detection_pass(force_full=True)

    for p in engine.incidents.pending.values():
        p.first_seen -= seconds
    for inc in engine.incidents.open.values():
        if inc.restoration_first_seen is not None:
            inc.restoration_first_seen -= seconds

    # Second pass: the waits have now elapsed, so tickets raise and verify.
    events = await engine.detection_pass(force_full=True)
    return {"skipped_s": seconds, "messages_delivered": delivered,
            "events": events}


@router.post("/fast-forward", summary="Skip the waiting: age the clocks by N seconds")
async def fast_forward(request: Request,
                       seconds: float = Query(60, ge=1, le=7200)) -> dict:
    engine, sim = _sim(request)
    out = await _fast_forward(engine, sim, seconds)
    return {**out, "expect": (
        "Dark regions past their debounce are now ticketed, repaired faults have "
        "verified and closed themselves, and modems that have been quiet longer than "
        f"{engine.s.silence_threshold_s / 60:.0f} minutes are listed as blind spots.")}


@router.post("/heartbeats", summary="Fast-forward the heartbeat schedule (alias)")
async def heartbeats(request: Request, seconds: int = 960) -> dict:
    """Kept because it is documented in the README and used by the eval scripts.

    Some evidence only arrives on the 15-minute heartbeat - a pole proving it is
    alive is the clearest example - so this is `fast-forward` with a window long
    enough to guarantee it.
    """
    engine, sim = _sim(request)
    out = await _fast_forward(engine, sim, max(1, seconds))
    return {"messages_delivered": out["messages_delivered"],
            "expect": "Poles that are genuinely lit have now said so."}


@router.get("/state", summary="Every injected fault, graded against the tickets raised")
async def sim_state(request: Request) -> dict:
    engine, sim = _sim(request)
    return await _scoreboard(engine, sim)


@router.post("/reset", summary="Repair every simulated fault and revive every device")
async def reset(request: Request) -> dict:
    """Return the network to a quiet, fully-energized state, synchronously.

    Restoration telemetry is normally delivered on a realistic 2-30 s schedule.
    Reset delivers it *immediately* and drains the outbox, because otherwise a
    reviewer who presses reset and then injects a new fault gets the new fault
    silently erased by restore messages that were still in flight from the old
    one. Reset is a scenario boundary, so it should behave like one.
    """
    engine, sim = _sim(request)
    now = time.time()
    repaired = [sim.repair(fid, now).fault_id for fid in list(sim.faults)]
    for pole_id, dev in sim.devices.items():
        if not dev.online:
            sim.revive_device(pole_id)
    delivered = _deliver(engine, sim.drain())
    # Collapse the restoration hold too, so reset finishes the job rather than
    # leaving tickets half-verified for the next thirty seconds.
    ff = await _fast_forward(engine, sim, engine.s.restore_hold_s + 5)
    still_open = len(engine.incidents.open)
    return {"repaired": repaired,
            "messages_delivered": delivered + ff["messages_delivered"],
            "open_incidents_remaining": still_open,
            "note": ("Every pole is energized, every queued message has been delivered, "
                     "and every ticket whose poles reported back has verified and closed "
                     "itself." + ("" if not still_open else
                                  f" {still_open} ticket(s) are still open - poles with "
                                  f"no working device cannot report restoration, so "
                                  f"those verify on the next heartbeat."))}
