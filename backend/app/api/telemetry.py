"""Ingest endpoints.

The device payload in the brief is accepted verbatim. Validation is deliberately
permissive on the optional fields and strict on the three that matter, and the
handler never rejects a whole batch because one message in it was malformed -
during a feeder trip the batch is the outage evidence.
"""

from __future__ import annotations

import time

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/v1", tags=["telemetry"])


class TelemetryIn(BaseModel):
    """One device message. Matches the payload in `02-data-and-systems.md`."""

    device_id: str = Field("", max_length=64)
    pole_id: str = Field(..., max_length=32)
    event: str | None = Field(None, description="heartbeat | power_lost | power_restored | boot")
    energized: bool | None = None
    ts: str = Field(..., description="Device clock, ISO 8601. Skew up to +-90 s.")
    seq: int | None = Field(None, description="Monotonic per device; resets to 0 on boot.")
    battery_mv: int | None = None
    rssi: int | None = None
    fw: str | None = Field(None, max_length=16)

    model_config = {"json_schema_extra": {"examples": [{
        "device_id": "KSPDB-SD07-D0112-4431", "pole_id": "P-024431",
        "event": "power_lost", "energized": False,
        "ts": "2026-07-29T02:14:07.412Z", "seq": 88213,
        "battery_mv": 3480, "rssi": -91, "fw": "1.4.2",
    }]}}


class IngestResult(BaseModel):
    accepted: int
    rejected: int
    reasons: dict[str, int]
    received_ms: float


@router.post("/telemetry", response_model=IngestResult, summary="Ingest one message")
async def ingest_one(msg: TelemetryIn, request: Request) -> IngestResult:
    return await _ingest([msg.model_dump()], request)


@router.post("/telemetry/batch", response_model=IngestResult,
             summary="Ingest a batch (gateways coalesce; use this under load)")
async def ingest_batch(msgs: list[TelemetryIn], request: Request) -> IngestResult:
    return await _ingest([m.model_dump() for m in msgs], request)


async def _ingest(payloads: list[dict], request: Request) -> IngestResult:
    t0 = time.perf_counter()
    engine = request.app.state.engine
    summary = engine.ingest.submit_many(payloads)
    return IngestResult(
        accepted=summary["accepted"],
        rejected=summary["rejected"],
        reasons=summary["reasons"],
        received_ms=round((time.perf_counter() - t0) * 1000, 3),
    )
