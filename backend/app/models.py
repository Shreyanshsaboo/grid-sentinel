"""Persistence schema.

Design note (expanded in ARCHITECTURE.md): the hot path does not touch this.
Pole liveness lives in a plain dict in `app.core.state`, because detection has
to run every few seconds over 5,600 poles and a round trip to Postgres per pole
would dominate the latency budget. The database is the durable record: the
telemetry archive, incidents, tickets, audit trail and learned topology
evidence, and it is what the in-memory state is rebuilt from on restart.

All column types are deliberately portable (JSON, not JSONB; no ARRAY, no
server-side functions) so the same schema runs on Postgres in `docker compose`
and on SQLite in a single-container free-tier deploy.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import TypeDecorator


def utcnow() -> datetime:
    return datetime.now(UTC)


class UtcDateTime(TypeDecorator):
    """A timestamp that is still UTC-aware after a round trip through SQLite.

    Postgres hands back an aware datetime for `TIMESTAMP WITH TIME ZONE`.
    SQLite has no such type: it stores the string and returns a *naive*
    datetime, and `naive.timestamp()` then silently interprets it in the host's
    local zone. Every elapsed-time number in the product is computed that way -
    ticket age, detection latency, and the `last_msg_at >= detected_at` test
    that decides whether a pole's restoration message counts.

    Left alone, the same code is correct on Postgres and wrong by the host's
    UTC offset on SQLite. In Bengaluru (UTC+5:30) a ticket reloaded after a
    restart would carry a `detected_at` five and a half hours in the future, no
    restoration message would ever be newer than it, and the ticket could never
    verify itself. Coercing on load costs nothing and removes the whole class.
    """

    impl = DateTime
    cache_ok = True

    def __init__(self):
        super().__init__(timezone=True)

    def process_bind_param(self, value: datetime | None, dialect) -> datetime | None:
        if value is None:
            return None
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)

    def process_result_value(self, value: datetime | None, dialect) -> datetime | None:
        if value is None or value.tzinfo is not None:
            return value
        return value.replace(tzinfo=UTC)


class Base(DeclarativeBase):
    pass


class Telemetry(Base):
    """Append-only archive of every message we accepted or rejected.

    Kept so that an operator can answer 'why did you think that pole was dark?'
    and so the ingest filters are auditable. In production this is the table that
    becomes a TimescaleDB hypertable or moves to object storage after 7 days.
    """

    __tablename__ = "telemetry"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    device_id: Mapped[str] = mapped_column(String(64), index=True)
    pole_id: Mapped[str] = mapped_column(String(32), index=True)
    event: Mapped[str] = mapped_column(String(24))
    energized: Mapped[bool] = mapped_column(Boolean)
    device_ts: Mapped[datetime] = mapped_column(UtcDateTime())
    received_at: Mapped[datetime] = mapped_column(UtcDateTime(), default=utcnow, index=True)
    seq: Mapped[int] = mapped_column(Integer)
    battery_mv: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rssi: Mapped[int | None] = mapped_column(Integer, nullable=True)
    fw: Mapped[str | None] = mapped_column(String(16), nullable=True)
    accepted: Mapped[bool] = mapped_column(Boolean, default=True)
    reject_reason: Mapped[str | None] = mapped_column(String(48), nullable=True)
    clock_skew_s: Mapped[float | None] = mapped_column(Float, nullable=True)


Index("ix_telemetry_pole_received", Telemetry.pole_id, Telemetry.received_at)


class Incident(Base):
    """One physical fault. Not one dark pole."""

    __tablename__ = "incidents"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))            # span | dt | feeder
    status: Mapped[str] = mapped_column(String(24), index=True)
    severity: Mapped[str] = mapped_column(String(12), default="medium")

    feeder_id: Mapped[str] = mapped_column(String(24), index=True)
    dt_id: Mapped[str | None] = mapped_column(String(24), nullable=True, index=True)

    # Where we are sending the crew.
    span_from: Mapped[str | None] = mapped_column(String(32), nullable=True)
    span_to: Mapped[str | None] = mapped_column(String(32), nullable=True)
    nav_lat: Mapped[float] = mapped_column(Float)
    nav_lon: Mapped[float] = mapped_column(Float)
    pincode: Mapped[str | None] = mapped_column(String(12), nullable=True)
    ward: Mapped[str | None] = mapped_column(String(16), nullable=True)
    pincode_inferred: Mapped[bool] = mapped_column(Boolean, default=False)

    # How sure we are, and the uncertainty we are handing the crew.
    confidence: Mapped[float] = mapped_column(Float)
    confidence_band: Mapped[str] = mapped_column(String(12))   # high | medium | low
    confidence_factors: Mapped[list] = mapped_column(JSON, default=list)
    topology_source: Mapped[str] = mapped_column(String(12))   # surveyed | inferred | learned
    candidate_spans: Mapped[list] = mapped_column(JSON, default=list)
    search_corridor: Mapped[list] = mapped_column(JSON, default=list)  # [[lat,lon],...]
    corridor_length_m: Mapped[float] = mapped_column(Float, default=0.0)

    # Impact.
    affected_pole_count: Mapped[int] = mapped_column(Integer, default=0)
    affected_poles: Mapped[list] = mapped_column(JSON, default=list)
    monitored_dark_count: Mapped[int] = mapped_column(Integer, default=0)
    households_affected: Mapped[int] = mapped_column(Integer, default=0)

    # Lifecycle timestamps.
    first_symptom_at: Mapped[datetime] = mapped_column(UtcDateTime())
    detected_at: Mapped[datetime] = mapped_column(UtcDateTime(), index=True)
    acknowledged_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    acknowledged_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    crew_assigned_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    crew_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    resolved_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    verified_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)

    # Restoration, measured rather than claimed.
    restored_fraction: Mapped[float] = mapped_column(Float, default=0.0)
    restoration_disputed: Mapped[bool] = mapped_column(Boolean, default=False)
    detect_latency_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    verify_latency_s: Mapped[float | None] = mapped_column(Float, nullable=True)

    # Suppression / planned work.
    scheduled_outage_id: Mapped[str | None] = mapped_column(String(48), nullable=True)

    ai_brief: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)


class IncidentEvent(Base):
    """Audit trail. Every status change and every piece of evidence that moved it."""

    __tablename__ = "incident_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    incident_id: Mapped[str] = mapped_column(String(32), index=True)
    at: Mapped[datetime] = mapped_column(UtcDateTime(), default=utcnow)
    kind: Mapped[str] = mapped_column(String(32))
    message: Mapped[str] = mapped_column(Text)
    actor: Mapped[str] = mapped_column(String(64), default="system")
    payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class SuppressedEvent(Base):
    """A dark region we deliberately did not ticket, and why.

    This table is the false-positive story made auditable: if an operator ever
    asks 'why did nobody tell me about this outage', the answer is a row here.
    """

    __tablename__ = "suppressed_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(UtcDateTime(), default=utcnow, index=True)
    reason: Mapped[str] = mapped_column(String(48), index=True)
    scope: Mapped[str] = mapped_column(String(16))
    target_id: Mapped[str] = mapped_column(String(32))
    pole_count: Mapped[int] = mapped_column(Integer, default=0)
    detail: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    escalated_incident_id: Mapped[str | None] = mapped_column(String(32), nullable=True)


class DeviceAlert(Base):
    """A device we believe is broken while the line is fine. Never an outage."""

    __tablename__ = "device_alerts"

    pole_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    device_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    kind: Mapped[str] = mapped_column(String(32))     # impossible_dark | silent | weak_signal
    first_seen: Mapped[datetime] = mapped_column(UtcDateTime(), default=utcnow)
    last_seen: Mapped[datetime] = mapped_column(UtcDateTime(), default=utcnow)
    detail: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    resolved: Mapped[bool] = mapped_column(Boolean, default=False)


class ScheduledOutage(Base):
    """Mirror of the department's planned-shutdown feed."""

    __tablename__ = "scheduled_outages"

    id: Mapped[str] = mapped_column(String(48), primary_key=True)
    scope: Mapped[str] = mapped_column(String(12))    # feeder | dt
    target_id: Mapped[str] = mapped_column(String(24), index=True)
    start: Mapped[datetime] = mapped_column(UtcDateTime())
    end: Mapped[datetime] = mapped_column(UtcDateTime())
    reason: Mapped[str] = mapped_column(Text)
    cancelled: Mapped[bool] = mapped_column(Boolean, default=False)
    # True once we have seen the target actually go dark inside the window. The
    # feed alone is not evidence: roughly one in ten of these is cancelled
    # without the feed being updated.
    confirmed_by_telemetry: Mapped[bool] = mapped_column(Boolean, default=False)


class TopologyObservation(Base):
    """Evidence harvested from a real outage, used to correct inferred topology."""

    __tablename__ = "topology_observations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    dt_id: Mapped[str] = mapped_column(String(24), index=True)
    at: Mapped[datetime] = mapped_column(UtcDateTime(), default=utcnow)
    incident_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    dark_poles: Mapped[list] = mapped_column(JSON, default=list)
    live_poles: Mapped[list] = mapped_column(JSON, default=list)


class PoleStateSnapshot(Base):
    """Periodic snapshot of in-memory pole state so a restart is not blind."""

    __tablename__ = "pole_state"

    pole_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    status: Mapped[str] = mapped_column(String(16))
    energized: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    last_seq: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_msg_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    dark_since: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    battery_mv: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rssi: Mapped[int | None] = mapped_column(Integer, nullable=True)
    fw: Mapped[str | None] = mapped_column(String(16), nullable=True)


class Meta(Base):
    """Small key/value store: seed guard, counters, engine metrics."""

    __tablename__ = "meta"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), default=utcnow)
