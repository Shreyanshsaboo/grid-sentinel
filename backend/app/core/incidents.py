"""Incidents and the ticket lifecycle.

One physical fault produces one ticket, and the ticket only closes when the
telemetry says the poles are lit again.

    detected -> acknowledged -> crew_assigned -> resolved -> verified -> closed

`verified` is not a button. It is the system observing that the poles which went
dark are reporting energized again. A lineman who marks a ticket resolved while
the poles are still dark gets the ticket back with `restoration_disputed` set,
and it does not close.

DEBOUNCE, AND WHY IT IS NOT ONE NUMBER
--------------------------------------
How long we wait before believing a dark region depends on how much evidence
came with it:

    >= 25 poles        12 s   nothing benign darkens 25 poles at once
    2..24 poles        40 s   long enough to ride out a recloser operation
    1 pole, leaf       40 s   nothing more will ever arrive to help
    1 pole, poles below 15 min the discriminating evidence - a heartbeat from a
                              pole downstream proving the line is fine - only
                              arrives on the heartbeat interval, so we wait for it

That last row is the difference between "the pole's own lamp circuit failed"
and "the span above it snapped", and waiting is what makes it decidable.

MATCHING
--------
Evidence keeps arriving after a ticket is raised: more gasps, then heartbeats
from poles that turned out to be fine. Each detection pass re-localizes and
matches its hypotheses against open tickets by signature first, then by overlap
of the affected pole set. A matched ticket is *updated* - its span, corridor,
confidence and impact all improve as the picture fills in - rather than a second
ticket being raised for the same wire.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import select

from app.core.localize import (
    KIND_DT,
    KIND_FEEDER,
    CandidateSpan,
    Factor,
    FaultHypothesis,
    LocalizationResult,
)
from app.core.scheduled import ScheduledOutageService
from app.core.state import DARK, LIVE, StateStore
from app.core.topology import NetworkGraph
from app.models import DeviceAlert, Incident, IncidentEvent, SuppressedEvent, TopologyObservation

log = logging.getLogger(__name__)

STATUS_DETECTED = "detected"
STATUS_ACKNOWLEDGED = "acknowledged"
STATUS_CREW_ASSIGNED = "crew_assigned"
STATUS_RESOLVED = "resolved"
STATUS_VERIFIED = "verified"
STATUS_CLOSED = "closed"
STATUS_CANCELLED = "cancelled"

OPEN_STATUSES = (STATUS_DETECTED, STATUS_ACKNOWLEDGED, STATUS_CREW_ASSIGNED, STATUS_RESOLVED)

ALLOWED_TRANSITIONS = {
    STATUS_DETECTED: {STATUS_ACKNOWLEDGED, STATUS_CANCELLED},
    STATUS_ACKNOWLEDGED: {STATUS_CREW_ASSIGNED, STATUS_RESOLVED, STATUS_CANCELLED},
    STATUS_CREW_ASSIGNED: {STATUS_RESOLVED, STATUS_CANCELLED},
    STATUS_RESOLVED: {STATUS_VERIFIED, STATUS_CREW_ASSIGNED, STATUS_CANCELLED},
    STATUS_VERIFIED: {STATUS_CLOSED},
    STATUS_CLOSED: set(),
    STATUS_CANCELLED: set(),
}

MATCH_JACCARD = 0.30


def _dt(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, tz=UTC)


def _ts(dt: datetime | None) -> float | None:
    return dt.timestamp() if dt else None


def _span_from_dict(d: dict) -> CandidateSpan:
    """Inverse of `CandidateSpan.as_dict`, used when reloading tickets."""
    frm, to = d.get("from") or [0.0, 0.0], d.get("to") or [0.0, 0.0]
    return CandidateSpan(
        from_pole=d.get("from_pole"), to_pole=d.get("to_pole", ""),
        from_lat=frm[0], from_lon=frm[1], to_lat=to[0], to_lon=to[1],
        length_m=d.get("length_m", 0.0),
        edge_confidence=d.get("edge_confidence", 0.0),
        source=d.get("source", "inferred"),
        posterior=d.get("posterior", 0.0),
    )


@dataclass
class Pending:
    """A hypothesis that has been seen but is still inside its debounce window."""

    hypothesis: FaultHypothesis
    first_seen: float
    seen_count: int = 1


@dataclass
class Cancelled:
    """A dark region an operator has ruled is not a dispatch.

    Cancelling has to outlive the ticket. The poles are still dark after the
    operator cancels - that is the normal case, since the usual reason to cancel
    is that the darkness is explained by something the system cannot see - so the
    very next detection pass re-localizes the same region, `_find_match` looks
    only at open tickets, finds nothing, and raises the same fault again under a
    new id. The operator cancels, the ticket comes back, and the console teaches
    them that their judgement does not stick.

    So the region is remembered instead, and a hypothesis matching it is filtered
    rather than ticketed. The record is dropped as soon as the region reports
    supply back: the operator's judgement was about *this* darkness, and a fresh
    outage on the same wire tomorrow deserves a fresh ticket.
    """

    incident_id: str
    signature: str
    dt_id: str | None
    feeder_id: str | None
    affected: set[str]
    at: float
    logged: bool = False
    suppressed_count: int = 0


@dataclass
class LiveIncident:
    """Working copy of an open ticket. Mirrored to the database on change."""

    id: str
    hypothesis: FaultHypothesis
    status: str
    detected_at: float
    affected: set[str]
    monitored: set[str]
    # The monitored poles that actually reported darkness. These are the poles
    # that owe us a restoration message; see `_restored_fraction`.
    gasped: set[str] = field(default_factory=set)
    restored_since: float | None = None
    restoration_first_seen: float | None = None
    restored_fraction: float = 0.0
    restoration_disputed: bool = False
    scheduled_outage_id: str | None = None
    acknowledged_at: float | None = None
    crew_assigned_at: float | None = None
    crew_id: str | None = None
    resolved_at: float | None = None
    resolved_by: str | None = None
    verified_at: float | None = None
    closed_at: float | None = None
    ai_brief: dict | None = None
    events: list[dict] = field(default_factory=list)


class IncidentManager:
    def __init__(self, graph: NetworkGraph, state: StateStore, session_factory,
                 scheduled: ScheduledOutageService, settings, broadcast=None):
        self.g = graph
        self.state = state
        self.session_factory = session_factory
        self.scheduled = scheduled
        self.s = settings
        self.broadcast = broadcast          # async callable(event: dict)
        self.open: dict[str, LiveIncident] = {}
        self.pending: dict[str, Pending] = {}
        self.cancelled: dict[str, Cancelled] = {}
        self.recent_closed: list[str] = []
        self._seq = 0
        self.metrics = {
            "raised": 0, "suppressed": 0, "auto_verified": 0,
            "disputed_resolutions": 0, "device_alerts": 0,
            "cancelled_regions": 0, "suppressed_after_cancel": 0,
            "detect_latency_s": [], "verify_latency_s": [],
        }

    # -- identity ------------------------------------------------------------

    def _new_id(self, now: float) -> str:
        self._seq += 1
        return f"INC-{datetime.fromtimestamp(now, tz=UTC):%Y%m%d}-{self._seq:04d}"

    async def load_open(self) -> None:
        """Rebuild the working set of open tickets after a restart.

        This has to reconstitute the `LiveIncident` objects, not just advance the
        id counter. An open ticket that exists only as a database row is a
        zombie: `_check_restoration` never sees it, so it can never verify or
        close, and `_find_match` cannot match new evidence to it, so the same
        snapped wire raises a second ticket. Restart the container mid-outage and
        the console fills with tickets nothing can ever clear.
        """
        async with self.session_factory() as session:
            rows = (await session.execute(
                select(Incident).where(Incident.status.in_(OPEN_STATUSES)))).scalars().all()
            # Cancellations are carried over too, for the same reason: a region
            # an operator ruled on before the restart is still dark after it, and
            # forgetting the ruling would raise the ticket they just dismissed.
            # `_expire_cancelled` drops the stale ones on the first pass.
            cancelled = (await session.execute(
                select(Incident).where(Incident.status == STATUS_CANCELLED)
                .order_by(Incident.closed_at.desc()).limit(50))).scalars().all()
        for r in rows:
            self._seq = max(self._seq, int(r.id.split("-")[-1]))
            self.open[r.id] = self._from_row(r)
        for r in cancelled:
            self._seq = max(self._seq, int(r.id.split("-")[-1]))
            self._remember_cancelled(r, None, _ts(r.closed_at) or time.time())
        if rows:
            log.info("%d open incidents carried over from the previous run: %s",
                     len(rows), ", ".join(r.id for r in rows))

    def _from_row(self, row: Incident) -> LiveIncident:
        """A database row back into the object the detection loop works with.

        `confirmed_dark` is not persisted - it is the list of poles that actually
        gasped, which only matters while a hypothesis is inside its debounce
        window, and a ticket that exists is past that. Everything the loop needs
        after the ticket exists (identity for matching, the affected set for
        restoration) is on the row.
        """
        affected = list(row.affected_poles or [])
        hyp = FaultHypothesis(
            kind=row.kind, dt_id=row.dt_id, feeder_id=row.feeder_id,
            span_from=row.span_from, span_to=row.span_to,
            nav_lat=row.nav_lat, nav_lon=row.nav_lon,
            pincode=row.pincode or "", ward=row.ward or "",
            pincode_inferred=bool(row.pincode_inferred),
            candidate_spans=[_span_from_dict(s) for s in (row.candidate_spans or [])],
            corridor=list(row.search_corridor or []),
            corridor_length_m=row.corridor_length_m or 0.0,
            affected_poles=affected,
            confirmed_dark=[],
            monitored_dark=row.monitored_dark_count or 0,
            households=row.households_affected or 0,
            confidence=row.confidence, band=row.confidence_band,
            factors=[Factor(name=f.get("name", ""), weight=f.get("weight", 0.0),
                            detail=f.get("detail", ""))
                     for f in (row.confidence_factors or [])],
            topology_source=row.topology_source,
            first_symptom_at=row.first_symptom_at.timestamp(),
        )
        # `affected_poles` is capped at 3,000 on write, so on a feeder outage
        # larger than that the restored fraction is computed over the sample we
        # kept. It is a fraction either way, and the cap exists to keep one row
        # from being a megabyte.
        monitored = {p for p in affected
                     if self.state.states.get(p) and self.state.states[p].has_device}
        return LiveIncident(
            id=row.id, hypothesis=hyp, status=row.status,
            detected_at=row.detected_at.timestamp(),
            affected=set(affected), monitored=monitored,
            restored_fraction=row.restored_fraction or 0.0,
            restoration_disputed=bool(row.restoration_disputed),
            scheduled_outage_id=row.scheduled_outage_id,
            acknowledged_at=_ts(row.acknowledged_at),
            crew_assigned_at=_ts(row.crew_assigned_at),
            crew_id=row.crew_id,
            resolved_at=_ts(row.resolved_at),
            resolved_by=row.resolved_by,
            verified_at=_ts(row.verified_at),
            ai_brief=row.ai_brief,
        )

    # -- the detection pass --------------------------------------------------

    async def apply(self, result: LocalizationResult, now: float | None = None,
                    full_sweep: bool = False) -> list[dict]:
        """Fold one localization pass into the ticket set. Returns UI events.

        `full_sweep` says the localizer looked at every transformer, which makes
        `result.sensor_alerts` an authoritative list rather than a partial one -
        the only condition under which an alert that has stopped being reported
        can safely be cleared.
        """
        now = now or time.time()
        events: list[dict] = []

        self._expire_cancelled(now)

        matched_ids: set[str] = set()
        for hyp in result.hypotheses:
            inc = self._find_match(hyp)
            if inc is not None:
                matched_ids.add(inc.id)
                if await self._update(inc, hyp, now):
                    events.append({"type": "incident_updated", "incident_id": inc.id})
                continue
            cancelled = self._find_cancelled(hyp)
            if cancelled is not None:
                ev = await self._note_cancelled(cancelled, hyp, now)
                if ev:
                    events.append(ev)
                continue
            ev = await self._consider(hyp, now)
            if ev:
                events.append(ev)

        # Anything with an open ticket that no longer looks dark is a candidate
        # for restoration.
        for inc in list(self.open.values()):
            if inc.id not in matched_ids:
                ev = await self._check_restoration(inc, now)
                if ev:
                    events.append(ev)

        await self._record_device_alerts(result.sensor_alerts, now, full_sweep)

        self._expire_pending(now)
        return events

    def _find_match(self, hyp: FaultHypothesis) -> LiveIncident | None:
        for inc in self.open.values():
            if inc.hypothesis.signature == hyp.signature:
                return inc
        # The signature moves when the boundary sharpens (a pole one span up
        # finally reports). Fall back to overlap of the affected pole sets.
        cand = set(hyp.affected_poles)
        best, best_j = None, 0.0
        for inc in self.open.values():
            if inc.hypothesis.feeder_id != hyp.feeder_id:
                continue
            if hyp.kind != KIND_FEEDER and inc.hypothesis.dt_id != hyp.dt_id:
                continue
            inter = len(inc.affected & cand)
            if not inter:
                continue
            j = inter / len(inc.affected | cand)
            if j > best_j:
                best, best_j = inc, j
        return best if best_j >= MATCH_JACCARD else None

    def _find_cancelled(self, hyp: FaultHypothesis) -> Cancelled | None:
        """Has an operator already ruled on this darkness?

        Same test as `_find_match` - signature, then overlap of the pole sets -
        so a region whose boundary sharpens after the cancellation is still
        recognised as the region that was cancelled.
        """
        cand = set(hyp.affected_poles)
        best, best_j = None, 0.0
        for c in self.cancelled.values():
            if c.signature == hyp.signature:
                return c
            if c.feeder_id != hyp.feeder_id:
                continue
            if hyp.kind != KIND_FEEDER and c.dt_id != hyp.dt_id:
                continue
            inter = len(c.affected & cand)
            if not inter:
                continue
            j = inter / len(c.affected | cand)
            if j > best_j:
                best, best_j = c, j
        return best if best_j >= MATCH_JACCARD else None

    async def _note_cancelled(self, c: Cancelled, hyp: FaultHypothesis,
                              now: float) -> dict | None:
        """Filter a hypothesis the operator has already cancelled.

        Written to the suppression log once, not once per pass: the operator
        should be able to see in the Filtered tab *why* a dark region is not
        raising a ticket, without the log turning into a heartbeat.
        """
        self.pending.pop(hyp.signature, None)
        c.suppressed_count += 1
        c.affected |= set(hyp.affected_poles)
        self.metrics["suppressed_after_cancel"] += 1
        if c.logged:
            return None
        c.logged = True
        self.metrics["suppressed"] += 1
        await self._record_suppression(hyp, None, "cancelled_by_operator", now, detail={
            "explanation": (
                f"An operator cancelled {c.incident_id} for this same dark region. "
                f"No new ticket will be raised for it until the poles report supply back."),
            "cancelled_incident_id": c.incident_id,
        })
        return {"type": "suppressed", "reason": "cancelled_by_operator",
                "target": hyp.dt_id or hyp.feeder_id, "incident_id": c.incident_id}

    def _expire_cancelled(self, now: float) -> None:
        """Forget a cancellation once its region is lit again.

        The judgement was about one stretch of darkness. When the poles report
        supply back the darkness is over, and the next fault there - which may be
        a real one - has to be free to raise a ticket.
        """
        for cid, c in list(self.cancelled.items()):
            still_dark = any(self.state.effective_status(p, now) == DARK for p in c.affected)
            if not still_dark:
                del self.cancelled[cid]
                log.info("cancellation of %s expired: its poles are reporting supply again", cid)

    def _debounce_for(self, hyp: FaultHypothesis) -> float:
        n = len(hyp.affected_poles)
        if n >= self.s.debounce_large_poles:
            return self.s.debounce_large_s
        if len(hyp.confirmed_dark) == 1 and n == 1:
            pole = hyp.confirmed_dark[0]
            has_monitored_below = any(
                self.g.poles[c].device_id
                for c in self.g.descendants(pole, include_self=False))
            if has_monitored_below:
                # Wait a full heartbeat interval: if the line below this pole is
                # healthy, one of those poles will say so, and this becomes a
                # device alert instead of a crew dispatch.
                return 900.0
        return self.s.debounce_s

    async def _consider(self, hyp: FaultHypothesis, now: float) -> dict | None:
        sig = hyp.signature
        p = self.pending.get(sig)
        if p is None:
            self.pending[sig] = Pending(hyp, now)
            return None
        p.hypothesis = hyp
        p.seen_count += 1
        if now - p.first_seen < self._debounce_for(hyp):
            return None

        window, verdict = self._suppression_check(hyp, now)
        if verdict == "matched":
            await self.scheduled.confirm(self.session_factory, window.id)
            await self._record_suppression(hyp, window, "scheduled_outage", now)
            self.pending.pop(sig, None)
            self.metrics["suppressed"] += 1
            return {"type": "suppressed", "reason": "scheduled_outage",
                    "target": window.target_id, "outage_id": window.id}

        self.pending.pop(sig, None)
        inc = await self._raise(hyp, now, window if verdict == "overran" else None, verdict)
        return {"type": "incident_raised", "incident_id": inc.id}

    def _suppression_check(self, hyp: FaultHypothesis, now: float):
        """Does a published shutdown explain this dark region?

        The size we compare against the scope is how much of the **whole scope**
        is dark right now, not how big this one hypothesis is. That distinction
        is the difference between working and not: a transformer-wide shutdown
        does not always produce one clean dark subtree. Poles gasp at slightly
        different moments and a few sit behind a mis-inferred parent, so the
        localizer legitimately reports the outage as one large cluster plus a
        couple of small fragments. Scored per hypothesis, the large cluster
        matches the scope and is suppressed while a 5-pole fragment of the same
        planned shutdown looks like "the wrong shape" and gets ticketed - which
        is exactly the cry-wolf failure the whole mechanism exists to prevent.
        Measured: a published 52-pole DT shutdown produced one suppression and
        one 5-pole false ticket.

        Counting the scope keeps the property that matters. A genuine fault
        during a window still darkens only its own stretch of line, so the scope
        stays mostly lit and the verdict is still `partial`.
        """
        dt_pole_count = len(self.g.dt_poles.get(hyp.dt_id, [])) if hyp.dt_id else 0
        scope_pole_count = sum(len(self.g.dt_poles.get(d, []))
                               for d in self.g.feeder_dts.get(hyp.feeder_id, []))
        return self.scheduled.match(
            feeder_id=hyp.feeder_id, dt_id=hyp.dt_id,
            dark_poles=len(hyp.affected_poles),
            dark_in_dt=self._dark_under_dt(hyp.dt_id, now),
            dark_in_feeder=sum(self._dark_under_dt(d, now)
                               for d in self.g.feeder_dts.get(hyp.feeder_id, [])),
            scope_pole_count=scope_pole_count, dt_pole_count=dt_pole_count, at=now)

    def _dark_under_dt(self, dt_id: str | None, now: float) -> int:
        if not dt_id:
            return 0
        return sum(1 for p in self.g.dt_poles.get(dt_id, [])
                   if self.state.effective_status(p, now) == DARK)

    # -- raising and updating ------------------------------------------------

    def _severity(self, hyp: FaultHypothesis) -> str:
        if hyp.kind == KIND_FEEDER or hyp.households >= 400:
            return "critical"
        if hyp.kind == KIND_DT or hyp.households >= 100:
            return "high"
        if hyp.households >= 20:
            return "medium"
        return "low"

    async def _raise(self, hyp: FaultHypothesis, now: float, overran, verdict: str) -> LiveIncident:
        inc_id = self._new_id(now)
        monitored = {p for p in hyp.affected_poles
                     if self.state.states.get(p) and self.state.states[p].has_device}
        inc = LiveIncident(
            id=inc_id, hypothesis=hyp, status=STATUS_DETECTED, detected_at=now,
            affected=set(hyp.affected_poles), monitored=monitored,
            gasped={p for p in hyp.confirmed_dark if p in monitored},
            scheduled_outage_id=overran.id if overran else None,
        )
        self.open[inc_id] = inc
        self.metrics["raised"] += 1
        latency = now - hyp.first_symptom_at
        self.metrics["detect_latency_s"].append(latency)

        async with self.session_factory() as session:
            session.add(self._to_row(inc, latency))
            session.add(IncidentEvent(
                incident_id=inc_id, at=_dt(now), kind="detected", actor="system",
                message=self._detection_sentence(hyp, overran, verdict),
                payload={"factors": [f.as_dict() for f in hyp.factors],
                         "candidate_spans": [s.as_dict() for s in hyp.candidate_spans],
                         "detect_latency_s": round(latency, 1)}))
            await session.commit()
        log.info("raised %s: %s %s (%d poles, conf %.2f, %.1fs after first symptom)",
                 inc_id, hyp.kind, hyp.span_to or hyp.dt_id or hyp.feeder_id,
                 len(hyp.affected_poles), hyp.confidence, latency)
        return inc

    def _detection_sentence(self, hyp: FaultHypothesis, overran, verdict: str) -> str:
        if overran:
            mins = overran.overran_by(time.time()) / 60
            return (f"Planned shutdown {overran.id} has overrun its published end by "
                    f"{mins:.0f} minutes and the supply has not returned. Escalated to an incident.")
        if verdict == "partial":
            return ("Detected during a planned shutdown window, but the dark region does not "
                    "match the scope of the planned work. Treated as a real fault.")
        if hyp.kind == KIND_FEEDER:
            return f"Feeder-level outage on {hyp.feeder_id}."
        if hyp.kind == KIND_DT:
            return f"Transformer {hyp.dt_id} lost supply with no pole live below it."
        return (f"Supply lost downstream of {hyp.span_from or 'the transformer'}; "
                f"{len(hyp.confirmed_dark)} poles reported loss of supply.")

    async def _update(self, inc: LiveIncident, hyp: FaultHypothesis, now: float) -> bool:
        """Evidence improved. Rewrite the location and impact, keep the ticket."""
        old = (inc.hypothesis.span_to, round(inc.hypothesis.confidence, 2),
               len(inc.affected))
        new = (hyp.span_to, round(hyp.confidence, 2), len(hyp.affected_poles))
        inc.hypothesis = hyp
        inc.affected = set(hyp.affected_poles)
        inc.monitored = {p for p in inc.affected
                         if self.state.states.get(p) and self.state.states[p].has_device}
        # Gasps accumulate: a pole that reported darkness once still owes us a
        # restoration message even if a later pass no longer lists it.
        inc.gasped |= {p for p in hyp.confirmed_dark if p in inc.monitored}
        if old == new:
            return False
        async with self.session_factory() as session:
            row = await session.get(Incident, inc.id)
            if row is None:
                return False
            self._write_hypothesis(row, hyp)
            row.severity = self._severity(hyp)
            session.add(IncidentEvent(
                incident_id=inc.id, at=_dt(now), kind="evidence", actor="system",
                message=(f"More telemetry arrived. Location refined to "
                         f"{hyp.span_from or 'transformer'} -> {hyp.span_to}; "
                         f"confidence {hyp.confidence:.0%}; "
                         f"{len(hyp.affected_poles)} poles affected."),
                payload={"factors": [f.as_dict() for f in hyp.factors]}))
            await session.commit()
        return True

    # -- restoration ---------------------------------------------------------

    def _restored_fraction(self, inc: LiveIncident) -> float:
        """Share of the poles that reported darkness which have since reported
        supply back - on their own radio, after the incident was detected.

        Note *which* poles are in the denominator, because the obvious choice is
        wrong. The affected set contains two kinds of pole: the ones that sent a
        dying gasp, and the ones we inferred were dark because they hang below a
        pole that gasped. Only the first kind owes us a restoration message. A
        pole that never gasped has nothing to send when supply returns - its
        device was already quiet, so the next thing we hear from it is its
        ordinary heartbeat, up to 15 minutes later.

        Judging restoration over the whole affected set therefore lets poles that
        never produced any evidence of darkness veto the restoration of poles
        that did, and holds tickets open for a full heartbeat interval after the
        wire is fixed. This is the same asymmetry the localizer is built on:
        a gasp is proof of dark, a heartbeat is proof of light, and silence is
        not evidence of anything.

        Poles outside that set that *do* report in are counted as well - they are
        positive evidence, and adding them to both sides of the ratio means they
        can only help, never block.
        """
        if not inc.monitored:
            return 0.0
        # Watch the union, not just the current affected set. As evidence
        # arrives the hypothesis is refined and the affected set moves, so a pole
        # that gasped at 02:14 may no longer be listed under the ticket at 02:16.
        # It still owes us a restoration message, and if it sends one that must
        # count - otherwise it sits in the denominator with no way of ever
        # reaching the numerator, and the ticket can never verify.
        watched = inc.monitored | inc.gasped
        reporters = {
            p for p in watched
            if (st := self.state.states.get(p))
            and st.status == LIVE and st.last_msg_at >= inc.detected_at
        }
        # `gasped` is empty for a ticket carried across a restart (the gasp list
        # is not persisted), in which case we fall back to the whole monitored
        # set and verification waits for heartbeats, as it used to.
        owed = inc.gasped or inc.monitored
        denominator = owed | reporters
        if not denominator:
            return 0.0
        return len(reporters) / len(denominator)

    async def _check_restoration(self, inc: LiveIncident, now: float) -> dict | None:
        frac = self._restored_fraction(inc)
        inc.restored_fraction = frac
        if frac < self.s.restore_fraction:
            if inc.restoration_first_seen and frac < 0.2:
                inc.restoration_first_seen = None
            return None
        if inc.restoration_first_seen is None:
            inc.restoration_first_seen = now
            return None
        # Hold before declaring it: a flapping recloser can put poles back for a
        # few seconds and take them away again.
        if now - inc.restoration_first_seen < self.s.restore_hold_s:
            return None
        if inc.status in (STATUS_VERIFIED, STATUS_CLOSED):
            return None
        return await self._verify(inc, now, frac)

    async def _verify(self, inc: LiveIncident, now: float, frac: float) -> dict:
        inc.status = STATUS_VERIFIED
        inc.verified_at = now
        inc.restoration_disputed = False
        latency = now - (inc.restoration_first_seen or now)
        self.metrics["auto_verified"] += 1
        self.metrics["verify_latency_s"].append(now - (inc.restoration_first_seen or now))

        was_claimed = inc.resolved_at is not None
        async with self.session_factory() as session:
            row = await session.get(Incident, inc.id)
            if row is not None:
                row.status = STATUS_VERIFIED
                row.verified_at = _dt(now)
                row.restored_fraction = round(frac, 3)
                row.restoration_disputed = False
                row.verify_latency_s = round(latency, 1)
                session.add(IncidentEvent(
                    incident_id=inc.id, at=_dt(now), kind="verified", actor="system",
                    message=(f"{frac:.0%} of the monitored poles in the affected area have "
                             f"reported supply restored on their own radios. Restoration "
                             f"confirmed from telemetry"
                             + (", matching the crew's report." if was_claimed
                                else " - no crew had marked this resolved.")),
                    payload={"restored_fraction": round(frac, 3)}))
            await session.commit()

        await self._record_topology_observation(inc, now)
        await self.close(inc.id, actor="system", auto=True, now=now)
        return {"type": "incident_verified", "incident_id": inc.id}

    async def _record_topology_observation(self, inc: LiveIncident, now: float) -> None:
        """Bank what this outage taught us about the wiring.

        The dark set and the live set under one transformer are a hard
        constraint: nothing that stayed lit can be downstream of anything that
        went dark. `NetworkGraph.observations` turns that into forbidden edges
        for the next inference run.
        """
        dt_id = inc.hypothesis.dt_id
        if not dt_id or self.g.dt_topology_source.get(dt_id) == "surveyed":
            return
        dark = sorted(inc.affected)
        live = sorted(p for p in self.g.dt_poles.get(dt_id, []) if p not in inc.affected)
        if not dark or not live:
            return
        self.g.observations.record(set(dark), set(live))
        async with self.session_factory() as session:
            session.add(TopologyObservation(
                dt_id=dt_id, at=_dt(now), incident_id=inc.id,
                dark_poles=dark[:2000], live_poles=live[:2000]))
            await session.commit()

    # -- operator actions ----------------------------------------------------

    def _remember_cancelled(self, row: Incident, inc: LiveIncident | None, now: float) -> None:
        """Record the cancelled region so the next pass does not re-raise it.

        Works from the row as well as the live object, so a ticket cancelled
        after a restart - when it exists in the database but not in `self.open` -
        still sticks.
        """
        affected = set(inc.affected) if inc else set(row.affected_poles or [])
        if not affected:
            return
        if inc is not None:
            signature = inc.hypothesis.signature
        elif row.kind == KIND_FEEDER:
            signature = f"feeder:{row.feeder_id}"
        elif row.kind == KIND_DT:
            signature = f"dt:{row.dt_id}"
        else:
            signature = f"span:{row.dt_id}:{row.span_to}"
        self.cancelled[row.id] = Cancelled(
            incident_id=row.id, signature=signature,
            dt_id=row.dt_id, feeder_id=row.feeder_id,
            affected=affected, at=now)
        self.metrics["cancelled_regions"] += 1

    async def transition(self, incident_id: str, to_status: str, actor: str,
                         crew_id: str | None = None, note: str | None = None,
                         now: float | None = None) -> dict:
        now = now or time.time()
        inc = self.open.get(incident_id)
        async with self.session_factory() as session:
            row = await session.get(Incident, incident_id)
            if row is None:
                raise KeyError(incident_id)
            if to_status not in ALLOWED_TRANSITIONS.get(row.status, set()):
                raise ValueError(f"cannot go from {row.status} to {to_status}")

            message = ""
            if to_status == STATUS_ACKNOWLEDGED:
                row.acknowledged_at, row.acknowledged_by = _dt(now), actor
                message = f"Acknowledged by {actor}."
            elif to_status == STATUS_CREW_ASSIGNED:
                row.crew_assigned_at, row.crew_id = _dt(now), crew_id or "unassigned"
                message = f"Crew {crew_id or 'unassigned'} assigned by {actor}."
            elif to_status == STATUS_RESOLVED:
                row.resolved_at, row.resolved_by = _dt(now), actor
                frac = self._restored_fraction(inc) if inc else 0.0
                row.restored_fraction = round(frac, 3)
                if frac < self.s.restore_fraction:
                    # This is the whole point of the exercise: do not take the
                    # crew's word for it when the poles are still dark.
                    row.restoration_disputed = True
                    self.metrics["disputed_resolutions"] += 1
                    dark_left = len(inc.monitored) - int(round(frac * len(inc.monitored))) if inc else 0
                    message = (f"{actor} marked this resolved, but only {frac:.0%} of the "
                               f"monitored poles have reported supply back "
                               f"({dark_left} still dark). The ticket stays open until the "
                               f"telemetry agrees.")
                else:
                    message = f"{actor} marked this resolved; telemetry already agrees."
                if inc:
                    inc.resolved_at, inc.resolved_by = now, actor
                    inc.restoration_disputed = row.restoration_disputed
            elif to_status == STATUS_CANCELLED:
                row.closed_at = _dt(now)
                message = (f"Cancelled by {actor}" + (f": {note}" if note else ".")
                           + " No new ticket will be raised for this dark region until"
                             " its poles report supply back.")
                self._remember_cancelled(row, inc, now)

            row.status = to_status
            if note and to_status != STATUS_CANCELLED:
                row.notes = ((row.notes or "") + f"\n[{actor}] {note}").strip()
            session.add(IncidentEvent(incident_id=incident_id, at=_dt(now),
                                      kind=to_status, actor=actor, message=message))
            await session.commit()

        if inc:
            inc.status = to_status
            if to_status == STATUS_ACKNOWLEDGED:
                inc.acknowledged_at = now
            elif to_status == STATUS_CREW_ASSIGNED:
                inc.crew_assigned_at, inc.crew_id = now, crew_id
            elif to_status == STATUS_CANCELLED:
                self.open.pop(incident_id, None)
        if self.broadcast:
            await self.broadcast({"type": "incident_updated", "incident_id": incident_id})
        return {"incident_id": incident_id, "status": to_status, "message": message}

    async def close(self, incident_id: str, actor: str = "system", auto: bool = False,
                    now: float | None = None) -> dict:
        now = now or time.time()
        inc = self.open.get(incident_id)
        async with self.session_factory() as session:
            row = await session.get(Incident, incident_id)
            if row is None:
                raise KeyError(incident_id)
            if row.status != STATUS_VERIFIED:
                raise ValueError("a ticket can only be closed after telemetry has verified "
                                 "that supply is back")
            row.status = STATUS_CLOSED
            row.closed_at = _dt(now)
            session.add(IncidentEvent(
                incident_id=incident_id, at=_dt(now), kind="closed",
                actor=actor,
                message=("Closed automatically: supply verified from telemetry."
                         if auto else f"Closed by {actor}.")))
            await session.commit()
        if inc:
            inc.status = STATUS_CLOSED
            inc.closed_at = now
            self.open.pop(incident_id, None)
            self.recent_closed = [incident_id, *self.recent_closed][:50]
        return {"incident_id": incident_id, "status": STATUS_CLOSED}

    # -- side records --------------------------------------------------------

    async def _record_suppression(self, hyp: FaultHypothesis, window, reason: str,
                                  now: float, detail: dict | None = None) -> None:
        async with self.session_factory() as session:
            session.add(SuppressedEvent(
                at=_dt(now), reason=reason,
                scope=hyp.kind, target_id=hyp.dt_id or hyp.feeder_id,
                pole_count=len(hyp.affected_poles),
                detail=detail or {
                    "scheduled_outage_id": getattr(window, "id", None),
                    "reason_text": getattr(window, "reason", ""),
                    "explanation": (
                        f"{len(hyp.affected_poles)} poles under "
                        f"{hyp.dt_id or hyp.feeder_id} went dark inside the published window "
                        f"for {getattr(window, 'id', 'a planned shutdown')}, and the dark "
                        f"region covers the scope of the planned work. No ticket raised."),
                }))
            await session.commit()

    async def _record_device_alerts(self, alerts: list, now: float,
                                    full_sweep: bool) -> None:
        """Upsert this pass's device alerts in one transaction.

        A full sweep also *clears* alerts that are no longer being reported: a
        revived modem that has started heartbeating again, or a lamp circuit
        that was repaired. Without that, the operator's maintenance list only
        ever grows, which is the same as not having one.
        """
        seen = {a.pole_id for a in alerts}
        if not alerts and not full_sweep:
            return
        async with self.session_factory() as session:
            # One query, not one per alert: a full sweep of a subdivision with a
            # normal number of dead modems carries a few hundred of these, and
            # it runs every fifth detection pass.
            existing = {
                r.pole_id: r for r in (await session.execute(
                    select(DeviceAlert).where(
                        DeviceAlert.pole_id.in_(seen) | DeviceAlert.resolved.is_(False))
                )).scalars().all()
            }
            for alert in alerts:
                row = existing.get(alert.pole_id)
                if row is None:
                    session.add(DeviceAlert(
                        pole_id=alert.pole_id, device_id=alert.device_id, kind=alert.kind,
                        first_seen=_dt(now), last_seen=_dt(now), detail=alert.detail))
                    self.metrics["device_alerts"] += 1
                    continue
                row.kind = alert.kind
                row.last_seen = _dt(now)
                row.detail = alert.detail
                row.resolved = False
            if full_sweep:
                for pole_id, row in existing.items():
                    if pole_id not in seen and not row.resolved:
                        row.resolved = True
            await session.commit()

    def _expire_pending(self, now: float) -> None:
        """Drop candidates that stopped being reported: momentary dips, and the
        recloser operations we are debouncing for in the first place."""
        for sig, p in list(self.pending.items()):
            if now - p.first_seen > max(900.0, self.s.debounce_s * 6):
                self.pending.pop(sig, None)

    # -- persistence helpers -------------------------------------------------

    def _write_hypothesis(self, row: Incident, hyp: FaultHypothesis) -> None:
        row.kind = hyp.kind
        row.feeder_id = hyp.feeder_id
        row.dt_id = hyp.dt_id
        row.span_from = hyp.span_from
        row.span_to = hyp.span_to
        row.nav_lat = hyp.nav_lat
        row.nav_lon = hyp.nav_lon
        row.pincode = hyp.pincode
        row.ward = hyp.ward
        row.pincode_inferred = hyp.pincode_inferred
        row.confidence = hyp.confidence
        row.confidence_band = hyp.band
        row.confidence_factors = [f.as_dict() for f in hyp.factors]
        row.topology_source = hyp.topology_source
        row.candidate_spans = [s.as_dict() for s in hyp.candidate_spans]
        row.search_corridor = hyp.corridor
        row.corridor_length_m = hyp.corridor_length_m
        row.affected_pole_count = len(hyp.affected_poles)
        row.affected_poles = hyp.affected_poles[:3000]
        row.monitored_dark_count = hyp.monitored_dark
        row.households_affected = hyp.households

    def _to_row(self, inc: LiveIncident, latency: float) -> Incident:
        hyp = inc.hypothesis
        row = Incident(
            id=inc.id, status=inc.status, severity=self._severity(hyp),
            first_symptom_at=_dt(hyp.first_symptom_at), detected_at=_dt(inc.detected_at),
            detect_latency_s=round(latency, 1),
            scheduled_outage_id=inc.scheduled_outage_id,
            nav_lat=hyp.nav_lat, nav_lon=hyp.nav_lon, confidence=hyp.confidence,
            confidence_band=hyp.band, topology_source=hyp.topology_source,
            kind=hyp.kind, feeder_id=hyp.feeder_id,
        )
        self._write_hypothesis(row, hyp)
        return row
