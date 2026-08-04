"""The simulator and the scoreboard it drives.

Two separate claims are under test here.

The first is about *honesty*: the simulator must not tell a reviewer something
that did not happen. Its gasp counts are per injection, so a storm of three
breaks reports all three; a pole that is already dark cannot emit a second
dying gasp; and a repaired fault stays on the board so the verify-and-close
half of the lifecycle is still visible after the fault itself is gone.

The second is about *grading*. `app.sim.tracking` compares what was really
broken against the ticket the system raised, and a scoreboard that flatters the
system is worse than no scoreboard. So the tests pin both directions: a ticket
naming the wrong span must be graded `off_target`, not quietly rounded up to
"in the corridor".
"""

from __future__ import annotations

import time
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models import Base, Incident
from app.sim.simulator import Simulator
from app.sim.tracking import fault_report, grade, match_incident
from tests.conftest import straight_line


def ground_truth(n: int = 8) -> dict[str, dict]:
    """The real wiring for `straight_line`: P-001 -> P-002 -> ... -> P-00n."""
    return {
        f"P-{i:03d}": {"parent": f"P-{i - 1:03d}" if i > 1 else None, "fw": "1.4.2"}
        for i in range(1, n + 1)
    }


def make_sim(graph, **kw) -> Simulator:
    return Simulator(
        graph.poles, graph.dt_poles, graph.feeder_dts, ground_truth(len(graph.poles)),
        offline_fraction=0.0, duplicate_rate=0.0, reorder_rate=0.0, clock_skew_s=0.0,
        **kw)


def fake_incident(**kw) -> Incident:
    """An incident row with only the fields the scoreboard reads."""
    now = datetime.now(UTC)
    defaults = {
        "id": "INC-TEST-0001", "kind": "span", "status": "detected", "severity": "medium",
        "feeder_id": "F-01-01", "dt_id": "D-0001", "span_from": "P-003", "span_to": "P-004",
        "nav_lat": 0.0, "nav_lon": 0.0, "confidence": 0.9, "confidence_band": "high",
        "topology_source": "surveyed", "candidate_spans": [], "search_corridor": [],
        "corridor_length_m": 0.0, "affected_poles": [], "affected_pole_count": 0,
        "monitored_dark_count": 0, "households_affected": 0, "restored_fraction": 0.0,
        "restoration_disputed": False, "detect_latency_s": 1.0, "crew_id": None,
        "first_symptom_at": now, "detected_at": now,
    }
    return Incident(**{**defaults, **kw})


# --- the simulator itself -----------------------------------------------------

def test_each_fault_counts_its_own_gasps():
    """A storm must report every break's gasps, not just the last one's.

    The old accounting kept a single 'gasps from the most recent injection'
    pair, so a three-fault storm reported the third fault's numbers as if they
    were the storm's. A reviewer reading '0 gasps sent' after darkening 150
    poles has been told something false about the evidence base.
    """
    g = straight_line(8)
    sim = make_sim(g)
    a = sim.inject_span_fault("P-006")
    b = sim.inject_span_fault("P-003")

    assert a.gasps_sent + a.gasps_lost == len(a.dark_poles)
    combined = sim.gasps_for([a, b])
    assert combined["dying_gasps_sent"] == a.gasps_sent + b.gasps_sent
    assert combined["dying_gasps_lost"] == a.gasps_lost + b.gasps_lost


def test_a_pole_already_dark_does_not_gasp_twice():
    """Break P-006, then break P-003 above it. The poles from P-006 down were
    already dark, and a device with no supply cannot send a second `power_lost`."""
    g = straight_line(8)
    sim = make_sim(g)
    lower = sim.inject_span_fault("P-006")          # P-006..P-008 go dark
    upper = sim.inject_span_fault("P-003")          # P-003..P-008, three already dark

    assert upper.gasps_sent + upper.gasps_lost == len(upper.dark_poles - lower.dark_poles)


def test_repaired_faults_stay_on_the_board():
    g = straight_line(8)
    sim = make_sim(g)
    f = sim.inject_span_fault("P-004")
    assert sim.repair(f.fault_id) is f
    assert f.fault_id not in sim.faults
    assert [h.fault_id for h in sim.history] == [f.fault_id]
    assert f.repaired_at is not None


def test_ground_truth_travels_with_the_fault():
    g = straight_line(8)
    sim = make_sim(g)
    f = sim.inject_span_fault("P-004")
    assert (f.upstream_pole, f.downstream_pole) == ("P-003", "P-004")
    assert f.dt_id == "D-0001"
    assert f.dark_poles == {"P-004", "P-005", "P-006", "P-007", "P-008"}


# --- grading ------------------------------------------------------------------

def test_grade_calls_the_exact_span_exact():
    g = straight_line(8)
    sim = make_sim(g)
    f = sim.inject_span_fault("P-004")
    row = fake_incident(span_from="P-003", span_to="P-004")
    assert grade(f, row, g)["verdict"] == "exact"


def test_grade_calls_a_wrong_span_off_target():
    """The scoreboard has to be willing to fail the system it is scoring."""
    g = straight_line(8)
    sim = make_sim(g)
    f = sim.inject_span_fault("P-004")
    row = fake_incident(span_from="P-007", span_to="P-008")
    out = grade(f, row, g)
    assert out["verdict"] == "off_target"
    assert out["error_m"] > 0


def test_grade_recognises_the_search_corridor():
    """Naming the wrong span is not a miss if the real one is inside the
    corridor the crew was told to walk - that is the promised behaviour where
    the pole ordering was never surveyed."""
    g = straight_line(8)
    sim = make_sim(g)
    f = sim.inject_span_fault("P-004")
    row = fake_incident(
        span_from="P-002", span_to="P-003", corridor_length_m=70.0,
        candidate_spans=[{"to_pole": "P-003"}, {"to_pole": "P-004"}])
    assert grade(f, row, g)["verdict"] == "in_corridor"


def test_match_ignores_tickets_raised_before_the_fault():
    g = straight_line(8)
    sim = make_sim(g)
    f = sim.inject_span_fault("P-004", now=time.time())
    older = fake_incident(
        affected_poles=sorted(f.dark_poles),
        detected_at=datetime.fromtimestamp(f.started_at - 600, tz=UTC))
    assert match_incident(f, [older]) == (None, 0.0)


# --- the report the console renders -------------------------------------------

@pytest_asyncio.fixture
async def session_factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/t.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def test_report_pairs_a_fault_with_its_ticket():
    g = straight_line(8)
    sim = make_sim(g)
    f = sim.inject_span_fault("P-004")
    row = fake_incident(span_from="P-003", span_to="P-004",
                        affected_poles=sorted(f.dark_poles))
    out = fault_report(sim, f, [row], g, [], time.time())

    assert out["incident"]["id"] == row.id
    assert out["outcome"]["verdict"] == "exact"
    assert out["stage"] == "detected"
    assert out["repair_with"].endswith(f.fault_id)


def test_a_lamp_fault_that_stayed_quiet_is_graded_correct():
    """Not raising a ticket is the *right* answer for a failed lamp circuit, and
    the board has to say so rather than leaving it looking undetected."""
    g = straight_line(8)
    sim = make_sim(g)
    f = sim.inject_lamp_fault("P-004")
    out = fault_report(sim, f, [], g, [], time.time())
    assert out["outcome"]["verdict"] == "correctly_quiet"
    assert out["incident"] is None


def test_a_lamp_fault_that_got_ticketed_is_graded_a_false_positive():
    g = straight_line(8)
    sim = make_sim(g)
    f = sim.inject_lamp_fault("P-004")
    row = fake_incident(span_from="P-003", span_to="P-004", affected_poles=["P-004"])
    out = fault_report(sim, f, [row], g, [], time.time())
    assert out["outcome"]["verdict"] == "false_positive"


@pytest.mark.asyncio
async def test_timestamps_survive_the_database_round_trip(session_factory):
    """`detected_at` must come back UTC-aware.

    On SQLite it used to come back naive, and `naive.timestamp()` reads it in
    the host's local zone - so ticket age was wrong by the UTC offset, and east
    of Greenwich `detected_at` landed in the future, where no restoration
    message could ever be newer than it and the ticket could never verify.
    """
    written = datetime.now(UTC)
    async with session_factory() as session:
        session.add(fake_incident(detected_at=written, first_symptom_at=written))
        await session.commit()
    async with session_factory() as session:
        row = await session.get(Incident, "INC-TEST-0001")

    assert row.detected_at.tzinfo is not None
    assert abs(row.detected_at.timestamp() - written.timestamp()) < 1.0
