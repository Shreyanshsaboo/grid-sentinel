"""Localization tests.

Each one states a physical situation, the telemetry it would produce, and the
answer the control room must get. If the assignment says "test one thing, test
that a known fault in a known topology produces the expected span" - that is
`test_exact_span_on_a_surveyed_line`, and everything else here defends it.
"""

from __future__ import annotations

import time

import pytest

from app.core.localize import KIND_DT, KIND_FEEDER, KIND_SPAN, Localizer
from tests.conftest import (
    branched_line,
    fresh_state,
    gasp,
    go_silent,
    heartbeat,
    multi_dt_feeder,
    straight_line,
)

# --- the core claim -----------------------------------------------------------

def test_exact_span_on_a_surveyed_line():
    """DT-P1-...-P8. The span above P-005 snaps, so P-005..P-008 go dark.

    Every dark pole gasps. The answer must be the span P-004 -> P-005 and
    nothing else.
    """
    g = straight_line(8)
    now = time.time()
    state = fresh_state(g, now)
    gasp(state, ["P-005", "P-006", "P-007", "P-008"], now)

    res = Localizer(g, state).run(["D-0001"], now=now + 1)

    assert len(res.hypotheses) == 1, "one snapped wire must produce one incident"
    h = res.hypotheses[0]
    assert h.kind == KIND_SPAN
    assert (h.span_from, h.span_to) == ("P-004", "P-005")
    assert sorted(h.affected_poles) == ["P-005", "P-006", "P-007", "P-008"]
    assert h.confidence >= 0.7 and h.band == "high"

    # The corridor is still three spans long, and that is correct: nothing above
    # P-005 has proved it is energized, and P-004's silence only makes a higher
    # cut 30% as likely, not impossible. The moment P-004 heartbeats, the
    # bracket collapses to the single true span.
    assert len(h.candidate_spans) == 3
    heartbeat(state, ["P-004"], now + 20)
    h2 = Localizer(g, state).run(["D-0001"], now=now + 25).hypotheses[0]
    assert (h2.span_from, h2.span_to) == ("P-004", "P-005")
    assert len(h2.candidate_spans) == 1
    assert h2.corridor_length_m == pytest.approx(35, abs=6)
    assert h2.confidence > h.confidence


def test_boundary_pole_never_gasped():
    """The pole at the boundary failed to send its dying gasp (a 30% event).

    Only P-006..P-008 report. The maximum-likelihood cut is above P-006, but
    P-005's silence keeps the higher cut plausible, so the corridor must extend
    up to include the true span rather than confidently pointing one pole low.
    """
    g = straight_line(8)
    now = time.time()
    state = fresh_state(g, now)
    gasp(state, ["P-006", "P-007", "P-008"], now)

    h = Localizer(g, state).run(["D-0001"], now=now + 1).hypotheses[0]

    spans = {(s.from_pole, s.to_pole) for s in h.candidate_spans}
    assert ("P-004", "P-005") in spans, "the true span must survive in the corridor"
    assert ("P-005", "P-006") in spans, "the ML cut must be offered first"
    assert h.candidate_spans[0].to_pole == "P-006"
    assert h.candidate_spans[0].posterior > h.candidate_spans[1].posterior


def test_a_live_report_hard_stops_the_corridor():
    """P-004 heartbeats after the outage began: it is provably energized.

    That is proof, not evidence, so the corridor must not extend past it no
    matter how much silence sits above.
    """
    g = straight_line(8)
    now = time.time()
    state = fresh_state(g, now)
    gasp(state, ["P-006", "P-007", "P-008"], now)
    heartbeat(state, ["P-004"], now + 20)

    h = Localizer(g, state).run(["D-0001"], now=now + 25).hypotheses[0]

    spans = {(s.from_pole, s.to_pole) for s in h.candidate_spans}
    assert ("P-003", "P-004") not in spans
    assert ("P-004", "P-005") in spans


def test_unmonitored_boundary_reports_a_corridor_not_a_point():
    """P-004 and P-005 have no device fitted at all.

    The fault is bracketed between the last pole that can talk and the first
    one that did. The honest answer is a corridor of three spans with its
    length in metres, not a false-precision point.
    """
    g = straight_line(8, no_device={4, 5})
    now = time.time()
    state = fresh_state(g, now)
    gasp(state, ["P-006", "P-007", "P-008"], now)

    h = Localizer(g, state).run(["D-0001"], now=now + 1).hypotheses[0]

    assert len(h.candidate_spans) >= 3
    assert h.corridor_length_m > 70
    spans = {(s.from_pole, s.to_pole) for s in h.candidate_spans}
    assert ("P-003", "P-004") in spans and ("P-005", "P-006") in spans
    # A wide bracket must cost confidence.
    assert h.confidence < 0.85


def test_silence_alone_is_never_an_outage():
    """Four modems die while the line stays energized. No gasps, no ticket.

    This is the 4%-of-the-fleet-is-offline case, and it is the difference
    between a system an operator trusts and one they mute in week two.
    """
    g = straight_line(8)
    now = time.time()
    state = fresh_state(g, now)
    go_silent(state, ["P-005", "P-006", "P-007", "P-008"], now)

    res = Localizer(g, state).run(["D-0001"], now=now + 1)
    assert res.hypotheses == []


def test_dead_modem_silence_does_not_move_the_boundary():
    """P-005's modem died an hour ago; then the span above P-006 snaps.

    P-005 cannot gasp, so its silence carries no information and must not be
    used as evidence that the cut is higher. The corridor should stop at it
    rather than being pulled up by a device that was never going to report.
    """
    g = straight_line(8)
    now = time.time()
    state = fresh_state(g, now)
    go_silent(state, ["P-005"], now)
    gasp(state, ["P-006", "P-007", "P-008"], now)

    h = Localizer(g, state).run(["D-0001"], now=now + 1).hypotheses[0]

    # P-005 contributes no likelihood either way, so the walk continues past it
    # on geometry alone - but it must not be treated as a *reporting* pole that
    # stayed quiet.
    assert h.candidate_spans[0].to_pole == "P-006"
    assert any(s.to_pole == "P-005" for s in h.candidate_spans)


# --- grouping -----------------------------------------------------------------

def test_forty_dark_poles_make_one_ticket():
    """The span below the first pole snaps: 40 of 41 poles go dark.

    Forty separate alerts is the failure the brief calls out by name. P-001
    heartbeats afterwards, which proves the transformer is still energized and
    keeps this a span fault rather than a transformer fault.
    """
    g = straight_line(41)
    now = time.time()
    state = fresh_state(g, now)
    gasp(state, [f"P-{i:03d}" for i in range(2, 42)], now)
    heartbeat(state, ["P-001"], now + 20)

    res = Localizer(g, state).run(["D-0001"], now=now + 25)

    assert len(res.hypotheses) == 1
    h = res.hypotheses[0]
    assert h.kind == KIND_SPAN
    assert (h.span_from, h.span_to) == ("P-001", "P-002")
    assert len(h.affected_poles) == 40


def test_two_faults_on_two_branches_make_two_tickets():
    """One break on the main run below the spur, one break on the spur."""
    g = branched_line()
    now = time.time()
    state = fresh_state(g, now)
    gasp(state, ["P-004", "P-005"], now)          # main run, below P-003
    gasp(state, ["P-102", "P-103"], now)          # spur, below P-101

    res = Localizer(g, state).run(["D-0001"], now=now + 1)

    assert len(res.hypotheses) == 2
    cuts = {(h.span_from, h.span_to) for h in res.hypotheses}
    assert ("P-003", "P-004") in cuts
    assert ("P-101", "P-102") in cuts


def test_faults_hours_apart_are_separate_incidents():
    """A break on the spur two hours after a break on the main run.

    Same transformer, but nothing links them - and a crew already dispatched to
    the first one is not going to stumble over the second.
    """
    now = time.time()
    g = branched_line()
    state = fresh_state(g, now - 7200)
    gasp(state, ["P-004", "P-005"], now - 7200)
    heartbeat(state, ["P-001", "P-002", "P-003", "P-101"], now - 60)
    gasp(state, ["P-102", "P-103"], now)

    res = Localizer(g, state).run(["D-0001"], now=now + 1)

    assert len(res.hypotheses) == 2
    cuts = {(h.span_from, h.span_to) for h in res.hypotheses}
    assert ("P-003", "P-004") in cuts and ("P-101", "P-102") in cuts


# --- escalation ---------------------------------------------------------------

def test_whole_transformer_dark_is_a_dt_fault_not_a_span_fault():
    g = straight_line(12)
    now = time.time()
    state = fresh_state(g, now)
    gasp(state, [f"P-{i:03d}" for i in range(1, 13)], now)

    res = Localizer(g, state).run(["D-0001"], now=now + 1)

    assert len(res.hypotheses) == 1
    h = res.hypotheses[0]
    assert h.kind == KIND_DT and h.dt_id == "D-0001"
    assert h.span_from is None and h.span_to is None
    assert h.households == 200, "a DT fault takes out every household on it"


def test_several_transformers_together_is_one_feeder_fault():
    g = multi_dt_feeder(4, 5)
    now = time.time()
    state = fresh_state(g, now)
    for d in range(4):
        gasp(state, [f"P-{d}{i:02d}" for i in range(1, 6)], now)

    res = Localizer(g, state).run(list(g.dt_poles), now=now + 1)

    assert len(res.hypotheses) == 1, "one HT fault, one ticket - not four"
    h = res.hypotheses[0]
    assert h.kind == KIND_FEEDER and h.feeder_id == "F-01-01"
    assert len(h.child_dt_ids) == 4


# --- the impossible cases -----------------------------------------------------

def test_dark_pole_with_a_live_pole_below_it_is_a_broken_sensor():
    """Physically impossible as a line fault: if P-004 were dark, P-005 would be.

    This is the network telling us the sensor is lying, and it must produce a
    device alert rather than a crew dispatch.
    """
    g = straight_line(8)
    now = time.time()
    state = fresh_state(g, now)
    gasp(state, ["P-004"], now)
    heartbeat(state, ["P-005", "P-006"], now + 20)

    res = Localizer(g, state).run(["D-0001"], now=now + 25)

    assert res.hypotheses == []
    assert len(res.sensor_alerts) == 1
    alert = res.sensor_alerts[0]
    assert alert.pole_id == "P-004" and alert.kind == "impossible_dark"


def test_lone_dark_pole_with_silent_poles_below_is_a_lamp_fault():
    """P-004 reports dark; the four monitored poles below it stay silent.

    If the span above P-004 had really failed, each of those four had its own
    ~70% chance to gasp. All four staying quiet is 0.8% likely, which makes a
    failed lamp circuit at P-004 the overwhelmingly better explanation.
    """
    g = straight_line(8)
    now = time.time()
    state = fresh_state(g, now)
    gasp(state, ["P-004"], now)

    res = Localizer(g, state).run(["D-0001"], now=now + 1)

    assert res.hypotheses == []
    assert res.sensor_alerts[0].pole_id == "P-004"
    assert res.sensor_alerts[0].detail["monitored_below"] == 4


def test_lone_dark_leaf_pole_is_reported_but_with_low_confidence():
    """Nothing is downstream of the last pole, so the two explanations - the
    final span snapped, or its lamp circuit failed - are indistinguishable.
    We report it rather than swallowing it, and we say we are unsure."""
    g = straight_line(8)
    now = time.time()
    state = fresh_state(g, now)
    gasp(state, ["P-008"], now)

    res = Localizer(g, state).run(["D-0001"], now=now + 1)

    assert len(res.hypotheses) == 1
    h = res.hypotheses[0]
    assert (h.span_from, h.span_to) == ("P-007", "P-008")
    assert h.confidence < 0.75
    assert any("corroborat" in f.name for f in h.factors)


# --- confidence ---------------------------------------------------------------

def test_inferred_topology_scores_lower_than_surveyed():
    """The same fault, the same telemetry, on a transformer whose pole ordering
    was never digitised. The location may be right, but we are less sure of the
    pole IDs and the score has to say so."""
    now = time.time()
    surveyed = straight_line(8)
    inferred = straight_line(8, surveyed=False)
    assert inferred.dt_topology_source["D-0001"] != "surveyed"

    confidences = []
    for g in (surveyed, inferred):
        state = fresh_state(g, now)
        gasp(state, ["P-005", "P-006", "P-007", "P-008"], now)
        confidences.append(Localizer(g, state).run(["D-0001"], now=now + 1)
                           .hypotheses[0].confidence)

    assert confidences[0] > confidences[1]

    # ...and the operator must be told why, not just handed a smaller number.
    state = fresh_state(inferred, now)
    gasp(state, ["P-005", "P-006", "P-007", "P-008"], now)
    h = Localizer(inferred, state).run(["D-0001"], now=now + 1).hypotheses[0]
    assert any("inferred" in f.detail for f in h.factors)


def test_every_confidence_factor_has_an_operator_readable_reason():
    """A score nobody can interrogate gets ignored. Each factor must carry a
    sentence, not just a weight."""
    g = straight_line(8, no_device={4, 5})
    now = time.time()
    state = fresh_state(g, now)
    gasp(state, ["P-006", "P-007", "P-008"], now)

    h = Localizer(g, state).run(["D-0001"], now=now + 1).hypotheses[0]

    assert h.factors
    for f in h.factors:
        assert len(f.detail) > 25, f"factor {f.name} has no explanation"
        assert f.detail.endswith("."), f"factor {f.name} is not a sentence"
        assert 0 < f.weight <= 1.0
    # The corridor length has to be in the text, not just in a field the UI may
    # or may not render.
    assert any(" m corridor" in f.detail for f in h.factors)


def test_pincode_and_navigation_point_are_always_present():
    g = straight_line(8)
    now = time.time()
    state = fresh_state(g, now)
    gasp(state, ["P-005", "P-006"], now)

    h = Localizer(g, state).run(["D-0001"], now=now + 1).hypotheses[0]

    assert h.pincode == "560078"
    assert 12.9 < h.nav_lat < 13.0 and 77.5 < h.nav_lon < 77.7
