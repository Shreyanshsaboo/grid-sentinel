"""Grading a simulated fault against what the system concluded.

The simulator is the only component that knows the real wiring. The detection
side never reads `ground_truth_topology.csv` - it works from pole liveness and
the registry's (60% missing) pole ordering, exactly as it would in Bengaluru.
That separation is what makes the evaluation meaningful, and it is also why a
reviewer otherwise has to sit with two browser tabs and a text editor to answer
the only question that matters: *did it find the right wire?*

This module answers it. For every fault the simulator has injected it finds the
ticket the system raised for it, compares the located span against the span that
was actually broken, and returns a verdict in the vocabulary a reviewer thinks
in - `exact`, `in_corridor`, `off_target` - together with the distance a crew
would actually walk.

Nothing here feeds back into detection. It is a scoreboard, and it is only
reachable through `/api/v1/sim/*`.
"""

from __future__ import annotations

from app.core.geo import distance_m
from app.core.incidents import OPEN_STATUSES
from app.sim.simulator import ActiveFault

# Below this overlap between "poles the fault really darkened" and "poles the
# ticket claims are affected", the ticket is about some other fault.
MATCH_MIN_OVERLAP = 0.15

# What each kind of injection is supposed to produce. Shown next to the outcome
# so a reviewer never has to remember which buttons are meant to stay quiet.
EXPECTED: dict[str, str] = {
    "span": "one ticket, located on the broken span",
    "dt": "one transformer-level ticket, not one per pole",
    "feeder": "one feeder-level ticket that absorbs the transformer outages",
    "lamp": "no ticket - a device alert, unless nothing is downstream to prove it",
    "scheduled": "no ticket if the shutdown was published; a ticket if it was not",
}


def _overlap(a: set[str], b: set[str]) -> float:
    """Jaccard. Used only to decide which ticket belongs to which injection."""
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def match_incident(fault: ActiveFault, incidents: list) -> tuple[object | None, float]:
    """The incident row this fault produced, by overlap of affected poles.

    Ties are broken by detection time: a fault cannot be responsible for a
    ticket that was raised before it was injected.
    """
    best, best_overlap = None, 0.0
    for row in incidents:
        if row.detected_at.timestamp() < fault.started_at - 5:
            continue
        ov = _overlap(fault.dark_poles, set(row.affected_poles or []))
        if ov > best_overlap:
            best, best_overlap = row, ov
    if best_overlap < MATCH_MIN_OVERLAP:
        return None, best_overlap
    return best, best_overlap


def grade(fault: ActiveFault, row, graph) -> dict:
    """How close is the ticket's answer to the span that was actually broken?

    `error_m` is the honest number: how far a crew sent to the ticket's
    coordinates would be from the real break. `walk_m` adds the search corridor,
    because a corridor the crew has to walk is real work even when the corridor
    contains the answer.
    """
    truth_pole = fault.downstream_pole or fault.target
    truth = graph.poles.get(truth_pole)

    if fault.kind == "dt":
        exact = row.kind == "dt" and row.dt_id == fault.target
        return _verdict("exact" if exact else "off_target", 0.0, row,
                        "located the transformer" if exact else
                        f"reported as a {row.kind} outage on {row.dt_id or row.feeder_id}")
    if fault.kind == "feeder":
        exact = row.kind == "feeder" and row.feeder_id == fault.target
        return _verdict("exact" if exact else "off_target", 0.0, row,
                        "located the feeder" if exact else
                        f"reported as a {row.kind} outage, not a feeder trip")

    # Span (and lamp, which is a span fault that should not have been ticketed).
    error_m = (distance_m(row.nav_lat, row.nav_lon, truth.lat, truth.lon)
               if truth else 0.0)
    if row.span_to == truth_pole:
        return _verdict("exact", error_m, row,
                        f"named the broken span exactly ({fault.upstream_pole or 'DT'} "
                        f"-> {truth_pole})")
    corridor_poles = {s.get("to_pole") for s in (row.candidate_spans or [])}
    if truth_pole in corridor_poles:
        return _verdict("in_corridor", error_m, row,
                        f"the real span is one of the {len(corridor_poles)} still "
                        f"consistent with the telemetry; the crew walks "
                        f"{row.corridor_length_m:.0f} m to find it")
    return _verdict("off_target", error_m, row,
                    f"pointed at {row.span_from or 'the transformer'} -> {row.span_to}, "
                    f"{error_m:.0f} m from the real break")


def _verdict(verdict: str, error_m: float, row, explanation: str) -> dict:
    return {
        "verdict": verdict,
        "error_m": round(error_m, 1),
        "walk_m": round(error_m + (row.corridor_length_m or 0.0), 1),
        "explanation": explanation,
    }


def stage_of(row, fault: ActiveFault) -> tuple[str, str]:
    """(stage, one-line description) for the lifecycle strip in the console."""
    if row is None:
        if fault.repaired_at:
            return "no_ticket", "repaired without ever being ticketed"
        return "watching", "no ticket yet - inside the debounce window"
    status = row.status
    if status in OPEN_STATUSES:
        return status, {
            "detected": "ticket raised, waiting for an operator",
            "acknowledged": "acknowledged in the control room",
            "crew_assigned": f"crew {row.crew_id or ''} on the way".strip(),
            "resolved": ("crew says fixed, telemetry disagrees"
                         if row.restoration_disputed else
                         "crew says fixed, waiting on telemetry"),
        }[status]
    if status == "verified":
        return "verified", "restoration confirmed from telemetry"
    if status == "closed":
        return "closed", (f"closed automatically - {row.restored_fraction:.0%} of the "
                          f"monitored poles reported supply back")
    return status, status


def fault_report(sim, fault: ActiveFault, incidents: list, graph,
                 suppressions: list, now: float) -> dict:
    """Everything the console shows for one injected fault."""
    out = sim.fault_basics(fault, now)
    out["expected"] = EXPECTED.get(fault.kind, "")

    row, overlap = match_incident(fault, incidents)
    stage, stage_detail = stage_of(row, fault)

    suppressed = next(
        (s for s in suppressions
         if s.at.timestamp() >= fault.started_at - 5
         and s.target_id in (fault.target, fault.dt_id)),
        None,
    )

    if row is None:
        quiet_is_correct = fault.kind in ("lamp",) or (
            fault.kind == "scheduled" and fault.scheduled_outage_id is not None)
        out["incident"] = None
        out["suppressed"] = None if suppressed is None else {
            "reason": suppressed.reason,
            "explanation": (suppressed.detail or {}).get("explanation", ""),
        }
        out["outcome"] = {
            "verdict": "correctly_quiet" if (quiet_is_correct or suppressed) else "pending",
            "explanation": (
                (suppressed.detail or {}).get("explanation", "suppressed") if suppressed
                else "no ticket raised - which is the correct outcome here"
                if quiet_is_correct else stage_detail),
        }
    else:
        out["incident"] = {
            "id": row.id,
            "status": row.status,
            "kind": row.kind,
            "span_from": row.span_from,
            "span_to": row.span_to,
            "dt_id": row.dt_id,
            "confidence": round(row.confidence, 3),
            "confidence_band": row.confidence_band,
            "topology_source": row.topology_source,
            "corridor_length_m": round(row.corridor_length_m or 0.0),
            "affected_pole_count": row.affected_pole_count,
            "monitored_dark_count": row.monitored_dark_count,
            "households_affected": row.households_affected,
            "detect_latency_s": row.detect_latency_s,
            "restored_fraction": round(row.restored_fraction or 0.0, 3),
            "restoration_disputed": bool(row.restoration_disputed),
            "pole_overlap": round(overlap, 3),
        }
        out["suppressed"] = None
        out["outcome"] = grade(fault, row, graph)
        if fault.kind == "lamp":
            # A lamp fault that got ticketed is a false positive however well it
            # was localized, unless nothing downstream could ever have proved it.
            out["outcome"] = {
                **out["outcome"],
                "verdict": "false_positive",
                "explanation": ("ticketed as an outage - correct only if this pole "
                                "has no monitored poles below it"),
            }

    out["stage"] = stage
    out["stage_detail"] = stage_detail
    out["repair_with"] = (f"POST /api/v1/sim/repair/{fault.fault_id}"
                          if fault.repaired_at is None else None)
    return out
