"""The planned-shutdown feed, and how far we are willing to trust it.

The department publishes load shedding and maintenance windows. Firing tickets
on planned work is one of the fastest ways to lose an operator, so we consume
the feed - but we do not treat it as gospel, because the brief is explicit that
about one shutdown in ten is cancelled without the feed being updated, and that
windows routinely overrun by 20-40 minutes.

The rule we settled on has three parts, and the middle one is the one that
matters:

  1. SCOPE MUST MATCH. A planned shutdown of transformer D-0112 darkens *all* of
     D-0112. If we see 14 of its 78 poles go dark during that window, that is
     not the planned work - that is a snapped wire that happens to have chosen a
     bad afternoon, and it gets a ticket. Suppressing by time window alone would
     blind the control room for two and a half hours at a stretch.

  2. THE FEED IS NOT EVIDENCE THAT ANYTHING HAPPENED. We only mark a window
     `confirmed_by_telemetry` once the target actually goes dark. A cancelled
     shutdown therefore suppresses nothing, because nothing matches it.

  3. OVERRUN IS BOUNDED. Real work runs late, so we keep suppressing for
     `overrun_grace_s` past the published end. Past that, the suppression is
     escalated into a real incident that says how long it has overrun by,
     because at some point "planned" becomes "nobody has come back".
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.models import ScheduledOutage

log = logging.getLogger(__name__)

# Work often starts a few minutes before the published time.
EARLY_START_GRACE_S = 300.0
# A planned shutdown must darken this much of its scope to explain what we see.
SCOPE_MATCH_FRACTION = 0.70
# How long after the scope was last seen properly dark we keep treating what is
# left of it as the same planned event. Supply does not come back to a whole
# transformer at once: devices boot and report over ~30 s, so for a while the
# shrinking remnant is below SCOPE_MATCH_FRACTION and would otherwise look like
# a fresh fault. Measured against a live instance, an 80-pole planned shutdown
# left an 8-pole remnant that was ticketed the moment restoration began.
SCOPE_TAIL_S = 180.0


@dataclass
class Window:
    id: str
    scope: str          # feeder | dt
    target_id: str
    start: float
    end: float
    reason: str
    cancelled: bool = False
    confirmed_by_telemetry: bool = False
    # Last moment we observed this window's scope actually dark. Used to ride
    # out the uneven tail as supply comes back; see `match`.
    last_scope_match_at: float = 0.0

    def covers(self, at: float, overrun_grace_s: float) -> bool:
        return (not self.cancelled
                and self.start - EARLY_START_GRACE_S <= at <= self.end + overrun_grace_s)

    def overran_by(self, at: float) -> float:
        return max(0.0, at - self.end)

    def as_api_dict(self) -> dict:
        """The shape the department's own API returns."""
        return {
            "id": self.id,
            "scope": self.scope,
            "target_id": self.target_id,
            "start": datetime.fromtimestamp(self.start, tz=UTC)
                     .isoformat().replace("+00:00", "Z"),
            "end": datetime.fromtimestamp(self.end, tz=UTC)
                   .isoformat().replace("+00:00", "Z"),
            "reason": self.reason,
        }


class ScheduledOutageService:
    """In-memory mirror of the feed, backed by the database."""

    def __init__(self, overrun_grace_s: float = 2400.0):
        self.overrun_grace_s = overrun_grace_s
        self.windows: dict[str, Window] = {}

    async def load(self, session_factory) -> None:
        async with session_factory() as session:
            rows = (await session.execute(select(ScheduledOutage))).scalars().all()
        self.windows = {
            r.id: Window(
                id=r.id, scope=r.scope, target_id=r.target_id,
                start=r.start.timestamp(), end=r.end.timestamp(), reason=r.reason,
                cancelled=r.cancelled, confirmed_by_telemetry=r.confirmed_by_telemetry,
            ) for r in rows
        }
        log.info("loaded %d scheduled outage windows", len(self.windows))

    async def upsert(self, session_factory, w: Window) -> None:
        self.windows[w.id] = w
        async with session_factory() as session:
            existing = await session.get(ScheduledOutage, w.id)
            if existing is None:
                session.add(ScheduledOutage(
                    id=w.id, scope=w.scope, target_id=w.target_id,
                    start=datetime.fromtimestamp(w.start, tz=UTC),
                    end=datetime.fromtimestamp(w.end, tz=UTC),
                    reason=w.reason, cancelled=w.cancelled,
                    confirmed_by_telemetry=w.confirmed_by_telemetry))
            else:
                existing.cancelled = w.cancelled
                existing.confirmed_by_telemetry = w.confirmed_by_telemetry
                existing.start = datetime.fromtimestamp(w.start, tz=UTC)
                existing.end = datetime.fromtimestamp(w.end, tz=UTC)
            await session.commit()

    def between(self, frm: float, to: float) -> list[Window]:
        return sorted((w for w in self.windows.values() if w.end >= frm and w.start <= to),
                      key=lambda w: w.start)

    def match(self, *, feeder_id: str, dt_id: str | None, dark_poles: int,
              scope_pole_count: int, dt_pole_count: int, at: float,
              dark_in_dt: int | None = None,
              dark_in_feeder: int | None = None) -> tuple[Window | None, str]:
        """Find a planned window that actually explains this dark region.

        Returns (window, verdict) where verdict is one of:
            `matched`   - suppress, this is the planned work
            `overran`   - was planned, has run past the grace period, escalate
            `partial`   - a window is open but the outage is the wrong shape;
                          this is a real fault during planned work
            `none`      - no window at all
        """
        best: Window | None = None
        for w in self.windows.values():
            if w.cancelled:
                continue
            if w.scope == "feeder" and w.target_id != feeder_id:
                continue
            if w.scope == "dt" and w.target_id != dt_id:
                continue
            if not (w.start - EARLY_START_GRACE_S <= at):
                continue
            best = w if best is None or w.start > best.start else best

        if best is None:
            return (None, "none")

        # Score how much of the SCOPE is dark, not how big this one hypothesis
        # is. One planned shutdown can surface as several clusters; judging each
        # separately would suppress the big one and ticket the fragments. The
        # caller passes the scope-wide dark counts; the hypothesis size is the
        # fallback for callers that cannot compute them (the tests do this).
        if best.scope == "feeder":
            expected = scope_pole_count
            observed = dark_in_feeder if dark_in_feeder is not None else dark_poles
        else:
            expected = dt_pole_count
            observed = dark_in_dt if dark_in_dt is not None else dark_poles
        observed = max(observed, dark_poles)
        matches_scope = expected > 0 and observed >= SCOPE_MATCH_FRACTION * expected
        if matches_scope:
            best.last_scope_match_at = at
        elif (best.confirmed_by_telemetry
              and at - best.last_scope_match_at <= SCOPE_TAIL_S):
            # The scope was properly dark moments ago and is coming back
            # unevenly. What is left is the tail of the planned work, not a new
            # fault - and this only applies to a window telemetry has actually
            # confirmed, so a shutdown that was cancelled and never happened
            # still suppresses nothing.
            matches_scope = True
        if not matches_scope:
            # Right time, wrong shape. Somebody's wire is down.
            return (best, "partial")
        if at <= best.end + self.overrun_grace_s:
            return (best, "matched")
        return (best, "overran")

    async def confirm(self, session_factory, window_id: str) -> None:
        w = self.windows.get(window_id)
        if w and not w.confirmed_by_telemetry:
            w.confirmed_by_telemetry = True
            await self.upsert(session_factory, w)

    async def end_now(self, session_factory, window_id: str, at: float | None = None) -> bool:
        """The planned work finished early: close the window at `at`.

        The feed publishes an intended end time, and real shutdowns do not
        respect it in either direction - they overrun (which is why there is a
        grace period) and they finish early. A window left open after supply is
        back keeps suppressing real faults on that transformer for the rest of
        its published duration, so a genuine snapped wire an hour later is
        silently swallowed.
        """
        w = self.windows.get(window_id)
        if w is None:
            return False
        at = at or time.time()
        if w.end <= at:
            return False
        w.end = at
        await self.upsert(session_factory, w)
        return True


def default_windows(now: float, feeder_id: str, dt_id: str) -> list[Window]:
    """Seed data so a reviewer can see the suppression logic without waiting.

    One window is open right now on a transformer, which the simulator's
    "scheduled outage" button uses; one is in the past; one is tomorrow.
    """
    return [
        Window(id="SO-SEED-001", scope="dt", target_id=dt_id,
               start=now - 600, end=now + 3600,
               reason="Load shedding - scheduled rotation"),
        Window(id="SO-SEED-002", scope="feeder", target_id=feeder_id,
               start=now - 86400, end=now - 82800,
               reason="Planned maintenance - jumper replacement"),
        Window(id="SO-SEED-003", scope="feeder", target_id=feeder_id,
               start=now + 86400, end=now + 93600,
               reason="Planned maintenance - conductor replacement"),
    ]


def parse_iso(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def day_bounds(now: float) -> tuple[float, float]:
    d = datetime.fromtimestamp(now, tz=UTC)
    start = d.replace(hour=0, minute=0, second=0, microsecond=0)
    return (start.timestamp(), (start + timedelta(days=1)).timestamp())
