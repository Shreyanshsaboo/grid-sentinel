"""Ticket lifecycle, restoration verification, and suppression.

The claim under test is the one the department cares about most: "fixed" means
the poles are lit again, as measured, not as claimed.
"""

from __future__ import annotations

import time

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import Settings
from app.core.incidents import (
    STATUS_ACKNOWLEDGED,
    STATUS_CANCELLED,
    STATUS_CLOSED,
    STATUS_DETECTED,
    STATUS_RESOLVED,
    STATUS_VERIFIED,
    IncidentManager,
)
from app.core.localize import Localizer
from app.core.scheduled import ScheduledOutageService, Window
from app.models import Base, Incident, SuppressedEvent
from tests.conftest import fresh_state, gasp, heartbeat, restore, straight_line


@pytest_asyncio.fixture
async def session_factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/t.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def settings_for_tests() -> Settings:
    s = Settings()
    s.debounce_s = 0.0
    s.debounce_large_s = 0.0
    s.debounce_large_poles = 2
    s.restore_hold_s = 0.0
    return s


async def raise_one(session_factory, g, state, now, sched=None):
    mgr = IncidentManager(g, state, session_factory,
                          sched or ScheduledOutageService(), settings_for_tests())
    res = Localizer(g, state).run(["D-0001"], now=now)
    await mgr.apply(res, now=now)            # first sighting starts the debounce
    await mgr.apply(Localizer(g, state).run(["D-0001"], now=now + 1), now=now + 1)
    return mgr


@pytest.mark.asyncio
async def test_a_fault_becomes_exactly_one_ticket(session_factory):
    g = straight_line(8)
    now = time.time()
    state = fresh_state(g, now)
    gasp(state, ["P-005", "P-006", "P-007", "P-008"], now)

    mgr = await raise_one(session_factory, g, state, now)

    assert len(mgr.open) == 1
    inc = next(iter(mgr.open.values()))
    async with session_factory() as s:
        row = await s.get(Incident, inc.id)
    assert row.status == STATUS_DETECTED
    assert (row.span_from, row.span_to) == ("P-004", "P-005")
    assert row.detect_latency_s is not None and row.detect_latency_s < 5


@pytest.mark.asyncio
async def test_restoration_is_verified_from_telemetry_without_anyone_clicking(
    session_factory,
):
    """Nobody acknowledges, nobody marks it resolved. The poles come back and
    the ticket closes itself - which is what happens when a fault self-clears
    or a crew fixes it without touching the console."""
    g = straight_line(8)
    now = time.time()
    state = fresh_state(g, now)
    gasp(state, ["P-005", "P-006", "P-007", "P-008"], now)
    mgr = await raise_one(session_factory, g, state, now)
    inc_id = next(iter(mgr.open))

    restore(state, ["P-005", "P-006", "P-007", "P-008"], now + 100)
    await mgr.apply(Localizer(g, state).run(["D-0001"], now=now + 101), now=now + 101)
    await mgr.apply(Localizer(g, state).run(["D-0001"], now=now + 102), now=now + 102)

    async with session_factory() as s:
        row = await s.get(Incident, inc_id)
    assert row.status == STATUS_CLOSED
    assert row.verified_at is not None
    assert row.restored_fraction >= 0.85
    assert mgr.metrics["auto_verified"] == 1


@pytest.mark.asyncio
async def test_a_crew_marking_it_fixed_while_the_poles_are_dark_is_disputed(
    session_factory,
):
    """The system does not believe him. The ticket stays open and says so."""
    g = straight_line(8)
    now = time.time()
    state = fresh_state(g, now)
    gasp(state, ["P-005", "P-006", "P-007", "P-008"], now)
    mgr = await raise_one(session_factory, g, state, now)
    inc_id = next(iter(mgr.open))

    await mgr.transition(inc_id, STATUS_ACKNOWLEDGED, "operator")
    result = await mgr.transition(inc_id, STATUS_RESOLVED, "lineman-07")

    async with session_factory() as s:
        row = await s.get(Incident, inc_id)
    assert row.status == STATUS_RESOLVED
    assert row.restoration_disputed is True
    assert "still dark" in result["message"] or "0%" in result["message"]
    assert mgr.metrics["disputed_resolutions"] == 1

    # And it cannot be forced closed.
    with pytest.raises(ValueError):
        await mgr.close(inc_id, actor="lineman-07")


@pytest.mark.asyncio
async def test_the_dispute_clears_once_the_telemetry_agrees(session_factory):
    g = straight_line(8)
    now = time.time()
    state = fresh_state(g, now)
    gasp(state, ["P-005", "P-006", "P-007", "P-008"], now)
    mgr = await raise_one(session_factory, g, state, now)
    inc_id = next(iter(mgr.open))
    await mgr.transition(inc_id, STATUS_ACKNOWLEDGED, "operator")
    await mgr.transition(inc_id, STATUS_RESOLVED, "lineman-07")

    restore(state, ["P-005", "P-006", "P-007", "P-008"], now + 200)
    await mgr.apply(Localizer(g, state).run(["D-0001"], now=now + 201), now=now + 201)
    await mgr.apply(Localizer(g, state).run(["D-0001"], now=now + 202), now=now + 202)

    async with session_factory() as s:
        row = await s.get(Incident, inc_id)
    assert row.status in (STATUS_VERIFIED, STATUS_CLOSED)
    assert row.restoration_disputed is False


@pytest.mark.asyncio
async def test_partial_restoration_does_not_close_the_ticket(session_factory):
    """Two of four poles come back. That is not a restoration."""
    g = straight_line(8)
    now = time.time()
    state = fresh_state(g, now)
    gasp(state, ["P-005", "P-006", "P-007", "P-008"], now)
    mgr = await raise_one(session_factory, g, state, now)
    inc_id = next(iter(mgr.open))

    restore(state, ["P-007", "P-008"], now + 100)
    await mgr.apply(Localizer(g, state).run(["D-0001"], now=now + 101), now=now + 101)
    await mgr.apply(Localizer(g, state).run(["D-0001"], now=now + 102), now=now + 102)

    async with session_factory() as s:
        row = await s.get(Incident, inc_id)
    assert row.status == STATUS_DETECTED
    assert inc_id in mgr.open


@pytest.mark.asyncio
async def test_a_published_load_shedding_window_raises_no_ticket(session_factory):
    """The whole transformer goes dark inside a published window, and the dark
    region matches the scope of the planned work."""
    g = straight_line(8)
    now = time.time()
    state = fresh_state(g, now)
    sched = ScheduledOutageService()
    sched.windows["SO-1"] = Window(id="SO-1", scope="dt", target_id="D-0001",
                                   start=now - 300, end=now + 3600,
                                   reason="Load shedding - scheduled rotation")
    gasp(state, [f"P-{i:03d}" for i in range(1, 9)], now)

    mgr = await raise_one(session_factory, g, state, now, sched)

    assert mgr.open == {}
    assert mgr.metrics["suppressed"] == 1
    assert sched.windows["SO-1"].confirmed_by_telemetry is True


@pytest.mark.asyncio
async def test_a_real_fault_during_a_planned_window_is_still_ticketed(session_factory):
    """Right time, wrong shape. A published shutdown of the whole transformer
    does not explain four poles going dark half way down the line, and treating
    the feed as gospel would blind the control room for the whole window."""
    g = straight_line(8)
    now = time.time()
    state = fresh_state(g, now)
    sched = ScheduledOutageService()
    sched.windows["SO-1"] = Window(id="SO-1", scope="dt", target_id="D-0001",
                                   start=now - 300, end=now + 3600,
                                   reason="Load shedding - scheduled rotation")
    gasp(state, ["P-005", "P-006", "P-007", "P-008"], now)

    mgr = await raise_one(session_factory, g, state, now, sched)

    assert len(mgr.open) == 1
    assert mgr.metrics["suppressed"] == 0


@pytest.mark.asyncio
async def test_the_ticket_carries_an_audit_trail(session_factory):
    g = straight_line(8)
    now = time.time()
    state = fresh_state(g, now)
    gasp(state, ["P-005", "P-006", "P-007", "P-008"], now)
    mgr = await raise_one(session_factory, g, state, now)
    inc_id = next(iter(mgr.open))
    await mgr.transition(inc_id, STATUS_ACKNOWLEDGED, "operator")
    restore(state, ["P-005", "P-006", "P-007", "P-008"], now + 100)
    await mgr.apply(Localizer(g, state).run(["D-0001"], now=now + 101), now=now + 101)
    await mgr.apply(Localizer(g, state).run(["D-0001"], now=now + 102), now=now + 102)

    from sqlalchemy import select

    from app.models import IncidentEvent
    async with session_factory() as s:
        events = (await s.execute(
            select(IncidentEvent).where(IncidentEvent.incident_id == inc_id)
            .order_by(IncidentEvent.id))).scalars().all()

    kinds = [e.kind for e in events]
    assert kinds[0] == "detected"
    assert "acknowledged" in kinds
    assert "verified" in kinds and "closed" in kinds
    assert all(e.message for e in events), "every audit entry must be readable"


@pytest.mark.asyncio
async def test_an_outage_teaches_the_system_about_the_wiring(session_factory):
    """A resolved outage on an un-surveyed transformer is free survey data: the
    poles that stayed lit cannot be downstream of the poles that went dark."""
    g = straight_line(8, surveyed=False)
    now = time.time()
    state = fresh_state(g, now)
    gasp(state, ["P-005", "P-006", "P-007", "P-008"], now)
    heartbeat(state, ["P-001", "P-002"], now + 20)
    mgr = await raise_one(session_factory, g, state, now + 25)
    inc_id = next(iter(mgr.open))

    restore(state, ["P-005", "P-006", "P-007", "P-008"], now + 100)
    await mgr.apply(Localizer(g, state).run(["D-0001"], now=now + 101), now=now + 101)
    await mgr.apply(Localizer(g, state).run(["D-0001"], now=now + 102), now=now + 102)

    async with session_factory() as s:
        row = await s.get(Incident, inc_id)
    assert row.status == STATUS_CLOSED
    assert g.observations.incidents_seen == 1
    # "P-005 is not upstream of P-001" is now a hard constraint on re-inference.
    assert "P-001" in g.observations.forbidden.get("P-005", set())


@pytest.mark.asyncio
async def test_an_open_ticket_survives_a_restart_and_can_still_verify(session_factory):
    """Restarting the process must not orphan the tickets it was holding.

    Open tickets live in memory during a run and are mirrored to the database.
    If a restart reloads only the rows, the ticket becomes a zombie: nothing
    checks it for restoration, so it can never close, and new evidence for the
    same wire raises a *second* ticket beside it. This is the regression test for
    that - the second manager is a cold process reading the same database.
    """
    g = straight_line(8)
    now = time.time()
    state = fresh_state(g, now)
    gasp(state, ["P-005", "P-006", "P-007", "P-008"], now)
    mgr = await raise_one(session_factory, g, state, now)
    inc_id = next(iter(mgr.open))

    # --- the process dies here and a new one comes up ---
    revived = IncidentManager(g, state, session_factory,
                              ScheduledOutageService(), settings_for_tests())
    await revived.load_open()

    assert inc_id in revived.open, "the open ticket was not carried into memory"
    carried = revived.open[inc_id]
    assert carried.affected == {"P-005", "P-006", "P-007", "P-008"}
    assert carried.monitored == carried.affected
    assert carried.hypothesis.signature == mgr.open[inc_id].hypothesis.signature

    # Evidence for the same fault must update the carried ticket, not add one.
    await revived.apply(Localizer(g, state).run(["D-0001"], now=now + 5), now=now + 5)
    assert list(revived.open) == [inc_id]

    # And the poles coming back must still close it.
    restore(state, ["P-005", "P-006", "P-007", "P-008"], now + 100)
    await revived.apply(Localizer(g, state).run(["D-0001"], now=now + 101), now=now + 101)
    await revived.apply(Localizer(g, state).run(["D-0001"], now=now + 102), now=now + 102)

    async with session_factory() as s:
        row = await s.get(Incident, inc_id)
    assert row.status == STATUS_CLOSED
    assert row.restored_fraction >= 0.85


@pytest.mark.asyncio
async def test_poles_that_never_gasped_cannot_block_restoration(session_factory):
    """Restoration is judged on the poles that reported darkness.

    Only ~70% of poles manage a dying gasp; the rest are inferred dark because
    they hang below one that did. Those inferred poles have nothing to send when
    supply returns - their device was already quiet, so the next thing we hear is
    an ordinary heartbeat up to 15 minutes later. If they counted in the
    denominator they would veto the restoration of the poles that *did* report,
    and every ticket would stay open for a heartbeat interval after the wire was
    fixed. Measured against a live instance, this was holding tickets open at a
    restored fraction of 0.72.
    """
    g = straight_line(8)
    now = time.time()
    state = fresh_state(g, now)
    # P-005 and P-006 gasp. P-007 and P-008 are below them: dark, but silent.
    gasp(state, ["P-005", "P-006"], now)
    mgr = await raise_one(session_factory, g, state, now)
    inc_id = next(iter(mgr.open))
    inc = mgr.open[inc_id]
    assert inc.affected >= {"P-005", "P-006", "P-007", "P-008"}
    assert inc.gasped == {"P-005", "P-006"}

    # The crew fixes it. The two poles that reported darkness report supply
    # back; the two that never spoke still say nothing.
    restore(state, ["P-005", "P-006"], now + 100)
    assert mgr._restored_fraction(inc) == 1.0

    await mgr.apply(Localizer(g, state).run(["D-0001"], now=now + 101), now=now + 101)
    await mgr.apply(Localizer(g, state).run(["D-0001"], now=now + 102), now=now + 102)
    async with session_factory() as s:
        row = await s.get(Incident, inc_id)
    assert row.status == STATUS_CLOSED


@pytest.mark.asyncio
async def test_a_pole_that_reported_darkness_still_blocks_restoration(session_factory):
    """The other half of the rule: loosening the denominator must not make
    verification easy. A pole that gasped owes us a message, and until it sends
    one the ticket does not verify."""
    g = straight_line(8)
    now = time.time()
    state = fresh_state(g, now)
    gasp(state, ["P-005", "P-006"], now)
    mgr = await raise_one(session_factory, g, state, now)
    inc = next(iter(mgr.open.values()))

    restore(state, ["P-005"], now + 100)          # P-006 is still dark
    assert mgr._restored_fraction(inc) == 0.5

    await mgr.apply(Localizer(g, state).run(["D-0001"], now=now + 101), now=now + 101)
    async with session_factory() as s:
        row = await s.get(Incident, inc.id)
    assert row.status == STATUS_DETECTED, "half a restoration is not a restoration"


@pytest.mark.asyncio
async def test_restoration_counts_gasped_poles_the_hypothesis_later_dropped(session_factory):
    """A pole that gasped still counts when it reports back, even if the refined
    hypothesis no longer lists it.

    Evidence keeps arriving after a ticket is raised, and the affected set moves
    with it. A pole that reported darkness at detection can fall out of the
    affected set two passes later. It still owes us a restoration message - and
    when it sends one that has to count, or it sits in the denominator with no
    route to the numerator and the ticket can never verify. This was a live
    failure: 56 of 57 poles reporting supply back, and the ticket stuck at
    `detected` indefinitely.
    """
    g = straight_line(8)
    now = time.time()
    state = fresh_state(g, now)
    gasp(state, ["P-004", "P-005", "P-006", "P-007", "P-008"], now)
    mgr = await raise_one(session_factory, g, state, now)
    inc = next(iter(mgr.open.values()))
    assert "P-004" in inc.gasped

    # Simulate the affected set being refined away from P-004 (the boundary
    # sharpened one span down) while P-004 keeps its gasp on the record.
    inc.affected = {"P-005", "P-006", "P-007", "P-008"}
    inc.monitored = set(inc.affected)
    assert "P-004" not in inc.monitored and "P-004" in inc.gasped

    restore(state, ["P-004", "P-005", "P-006", "P-007", "P-008"], now + 100)
    assert mgr._restored_fraction(inc) == 1.0, (
        "a gasped pole that reported supply back must count even after the "
        "hypothesis moved on"
    )


@pytest.mark.asyncio
async def test_a_fragment_of_a_planned_shutdown_is_not_ticketed(session_factory):
    """A planned shutdown that surfaces as several clusters is still planned.

    A transformer-wide shutdown does not always produce one clean dark subtree:
    poles gasp at slightly different moments and a few sit behind a mis-inferred
    parent, so the localizer legitimately reports one large cluster plus small
    fragments. Scored per hypothesis, the large cluster matches the scope and is
    suppressed while a 5-pole fragment looks like "the wrong shape" and gets a
    ticket - the cry-wolf failure the mechanism exists to prevent. Measured
    against a live instance: a published 52-pole shutdown produced one
    suppression and one 5-pole false ticket.
    """
    g = straight_line(8)
    now = time.time()
    state = fresh_state(g, now)
    sched = ScheduledOutageService()
    sched.windows["SO-1"] = Window(id="SO-1", scope="dt", target_id="D-0001",
                                   start=now - 300, end=now + 3600,
                                   reason="Load shedding - scheduled rotation")
    # The whole transformer is dark, but only these poles have reported it, and
    # the tail of the line is what the localizer will cluster separately.
    gasp(state, [f"P-{i:03d}" for i in range(1, 9)], now)
    mgr = IncidentManager(g, state, session_factory, sched, settings_for_tests())

    # Hand the manager a hypothesis covering only a fragment of the dark region.
    res = Localizer(g, state).run(["D-0001"], now=now)
    assert res.hypotheses
    hyp = res.hypotheses[0]
    hyp.affected_poles = ["P-006", "P-007", "P-008"]      # 3 of the 8 dark poles
    hyp.confirmed_dark = list(hyp.affected_poles)

    window, verdict = mgr._suppression_check(hyp, now)
    assert window is not None and window.id == "SO-1"
    assert verdict == "matched", (
        "a fragment of a transformer-wide planned shutdown must be suppressed, "
        f"not ticketed as a real fault (got {verdict!r})"
    )


@pytest.mark.asyncio
async def test_a_real_fault_is_still_ticketed_when_the_scope_stays_lit(session_factory):
    """The other half: counting scope-wide darkness must not swallow real faults.

    Only the faulted stretch is dark, so the transformer is mostly lit and the
    verdict has to stay `partial`.
    """
    g = straight_line(8)
    now = time.time()
    state = fresh_state(g, now)
    sched = ScheduledOutageService()
    sched.windows["SO-1"] = Window(id="SO-1", scope="dt", target_id="D-0001",
                                   start=now - 300, end=now + 3600,
                                   reason="Load shedding - scheduled rotation")
    gasp(state, ["P-007", "P-008"], now)          # 2 of 8 poles: a snapped span
    mgr = IncidentManager(g, state, session_factory, sched, settings_for_tests())
    res = Localizer(g, state).run(["D-0001"], now=now)
    assert res.hypotheses

    _, verdict = mgr._suppression_check(res.hypotheses[0], now)
    assert verdict == "partial", "a real fault during a window must still be ticketed"


@pytest.mark.asyncio
async def test_the_tail_of_a_planned_shutdown_is_not_a_new_fault(session_factory):
    """Supply does not come back to a whole transformer at once.

    Devices boot and report over ~30 s, so for a while the remnant of a planned
    shutdown is a small dark region inside a window - below the scope fraction,
    and indistinguishable in shape from a snapped span. Measured against a live
    instance, an 80-pole planned shutdown left an 8-pole remnant that was
    ticketed the moment restoration began, which is the same cry-wolf failure as
    the fragment case arriving from the other end of the event.
    """
    g = straight_line(8)
    now = time.time()
    state = fresh_state(g, now)
    sched = ScheduledOutageService()
    sched.windows["SO-1"] = Window(id="SO-1", scope="dt", target_id="D-0001",
                                   start=now - 300, end=now + 3600,
                                   reason="Load shedding - scheduled rotation")
    gasp(state, [f"P-{i:03d}" for i in range(1, 9)], now)
    mgr = IncidentManager(g, state, session_factory, sched, settings_for_tests())

    # The whole transformer is dark: this is the planned work, and observing it
    # is what confirms the window.
    res = Localizer(g, state).run(["D-0001"], now=now)
    _, verdict = mgr._suppression_check(res.hypotheses[0], now)
    assert verdict == "matched"
    sched.windows["SO-1"].confirmed_by_telemetry = True

    # Now supply returns to most of the line, leaving a remnant still dark.
    restore(state, ["P-001", "P-002", "P-003", "P-004", "P-005", "P-006"], now + 60)
    res = Localizer(g, state).run(["D-0001"], now=now + 61)
    if res.hypotheses:
        _, verdict = mgr._suppression_check(res.hypotheses[0], now + 61)
        assert verdict == "matched", (
            "the shrinking remnant of a planned shutdown must not become a ticket "
            f"(got {verdict!r})"
        )

    # But once the tail window has passed, a dark region there is a real fault
    # again - the planned work is over and nobody has come back.
    res = Localizer(g, state).run(["D-0001"], now=now + 61)
    if res.hypotheses:
        _, verdict = mgr._suppression_check(res.hypotheses[0], now + 1200)
        assert verdict == "partial", "after the tail, an unexplained dark region is a fault"


@pytest.mark.asyncio
async def test_cancelling_a_ticket_does_not_hand_it_straight_back(session_factory):
    """The poles stay dark after a cancellation - that is the normal case, since
    the usual reason to cancel is darkness the system cannot explain. Without a
    memory of the ruling the next detection pass re-raises the identical fault
    under a new id, and the operator's judgement means nothing.
    """
    g = straight_line(8)
    now = time.time()
    state = fresh_state(g, now)
    gasp(state, ["P-005", "P-006", "P-007", "P-008"], now)

    mgr = await raise_one(session_factory, g, state, now)
    inc_id = next(iter(mgr.open))
    await mgr.transition(inc_id, STATUS_CANCELLED, actor="Control Room", now=now + 2)
    assert mgr.open == {}

    # The line is still dark, and the localizer still reports it. Several passes.
    for t in (5, 45, 120):
        res = Localizer(g, state).run(["D-0001"], now=now + t)
        await mgr.apply(res, now=now + t)

    async with session_factory() as s:
        rows = (await s.execute(select(Incident))).scalars().all()
    assert [r.id for r in rows] == [inc_id], "cancelling must not re-raise the same fault"
    assert [r.status for r in rows] == [STATUS_CANCELLED]

    # The reason is visible rather than silent, and logged once, not per pass.
    async with session_factory() as s:
        supp = (await s.execute(select(SuppressedEvent))).scalars().all()
    assert [e.reason for e in supp] == ["cancelled_by_operator"]


@pytest.mark.asyncio
async def test_a_cancellation_expires_when_the_line_comes_back(session_factory):
    """The ruling was about one stretch of darkness. Once the poles report supply
    back, a later fault on the same span has to be free to raise a ticket."""
    g = straight_line(8)
    now = time.time()
    state = fresh_state(g, now)
    gasp(state, ["P-005", "P-006", "P-007", "P-008"], now)

    mgr = await raise_one(session_factory, g, state, now)
    first = next(iter(mgr.open))
    await mgr.transition(first, STATUS_CANCELLED, actor="Control Room", now=now + 2)

    restore(state, ["P-005", "P-006", "P-007", "P-008"], now + 60)
    await mgr.apply(Localizer(g, state).run(["D-0001"], now=now + 61), now=now + 61)
    assert mgr.cancelled == {}, "a lit region is no longer under an operator's ruling"

    # The wire goes down again an hour later: a new fault, and a new ticket.
    later = now + 3600
    gasp(state, ["P-005", "P-006", "P-007", "P-008"], later)
    await mgr.apply(Localizer(g, state).run(["D-0001"], now=later), now=later)
    await mgr.apply(Localizer(g, state).run(["D-0001"], now=later + 1), now=later + 1)
    assert len(mgr.open) == 1
    assert next(iter(mgr.open)) != first
