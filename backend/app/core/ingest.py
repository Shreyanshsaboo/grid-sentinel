"""Telemetry ingest.

SHAPE OF THE LOAD
-----------------
34,900 devices heartbeating every 15 minutes is ~39 msg/s steady state. That is
nothing. The interesting number is the burst: a feeder trip produces a few
thousand dying gasps inside a couple of seconds, and those are precisely the
messages we must not drop, because they are the entire evidence base for the
incident we are about to raise.

So the pipeline splits the work by what is allowed to fail:

    HTTP handler  ->  in-memory state update   (synchronous, never dropped)
                  ->  bounded queue -> batched DB writer   (may shed load)

Liveness lives in a dict, so a burst of 5,000 messages costs 5,000 dict updates
and the detection pass that follows sees all of them. The durable archive is
written behind a queue in batches of up to 1,000 rows. If the writer falls
behind far enough to fill the queue, we shed *archive* rows and count them - we
never shed state. Losing an audit row degrades forensics; losing a gasp loses
the outage.

In production the HTTPS endpoint is replaced by an MQTT subscriber over NB-IoT
and the queue by a Kafka topic partitioned on `pole_id`, which is the same
design with a durable buffer instead of a process-local one. Nothing above the
queue changes; see ARCHITECTURE.md.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from datetime import datetime, timezone

from sqlalchemy import delete, func, insert, select

from app.core.state import StateStore
from app.models import Telemetry

log = logging.getLogger(__name__)

VALID_EVENTS = {"heartbeat", "power_lost", "power_restored", "boot"}


def parse_ts(value) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def normalize(payload: dict, received_at: float) -> dict | None:
    """Validate a raw device payload into the internal message shape.

    Deliberately lenient about optional fields (`battery_mv`, `rssi`, `fw` are
    all absent on some firmware builds) and strict about the three that the
    pipeline cannot work without: which pole, what state, and when.
    """
    pole_id = payload.get("pole_id")
    if not pole_id or not isinstance(pole_id, str):
        return None
    ts = parse_ts(payload.get("ts"))
    if ts is None:
        return None
    event = payload.get("event")
    if event not in VALID_EVENTS:
        event = "heartbeat" if payload.get("energized") else "power_lost"
    energized = payload.get("energized")
    if energized is None:
        energized = event in ("heartbeat", "power_restored", "boot")
    seq = payload.get("seq")
    return {
        "device_id": (payload.get("device_id") or "")[:64],
        "pole_id": pole_id[:32],
        "event": event,
        "energized": bool(energized),
        "_ts_epoch": ts,
        "_received_at": received_at,
        "seq": int(seq) if isinstance(seq, (int, float)) else None,
        "battery_mv": payload.get("battery_mv"),
        "rssi": payload.get("rssi"),
        "fw": payload.get("fw"),
    }


class IngestPipeline:
    def __init__(self, state: StateStore, session_factory, *, queue_max: int = 200_000,
                 flush_ms: int = 250, flush_rows: int = 1000,
                 retention_rows: int = 2_000_000):
        self.state = state
        self.session_factory = session_factory
        self.queue_max = queue_max
        self.flush_ms = flush_ms
        self.flush_rows = flush_rows
        self.retention_rows = retention_rows
        self._queue: deque[dict] = deque()
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self.metrics = {
            "received": 0, "accepted": 0, "rejected": 0,
            "archived": 0, "archive_dropped": 0, "batches": 0,
            "max_queue_depth": 0, "last_flush_ms": 0.0,
        }
        self._rate_window: deque[tuple[float, int]] = deque(maxlen=120)

    # -- hot path ------------------------------------------------------------

    def submit_many(self, payloads: list[dict], received_at: float | None = None) -> dict:
        """Ingest a batch. Returns a small summary the caller can echo back."""
        received_at = received_at or time.time()
        accepted = rejected = 0
        reasons: dict[str, int] = {}
        for raw in payloads:
            msg = normalize(raw, received_at)
            if msg is None:
                rejected += 1
                reasons["bad_payload"] = reasons.get("bad_payload", 0) + 1
                self.state.counters["bad_payload"] += 1
                continue
            result = self.state.apply(msg, received_at)
            if result.accepted:
                accepted += 1
            else:
                rejected += 1
                reasons[result.reason] = reasons.get(result.reason, 0) + 1
            self._enqueue(msg, result.accepted, result.reason, result.clock_skew_s)

        self.metrics["received"] += len(payloads)
        self.metrics["accepted"] += accepted
        self.metrics["rejected"] += rejected
        self.metrics["max_queue_depth"] = max(self.metrics["max_queue_depth"], len(self._queue))
        self._rate_window.append((received_at, len(payloads)))
        return {"accepted": accepted, "rejected": rejected, "reasons": reasons}

    def _enqueue(self, msg: dict, accepted: bool, reason: str, skew: float) -> None:
        if len(self._queue) >= self.queue_max:
            # Shed the audit copy, never the state update that already happened.
            self.metrics["archive_dropped"] += 1
            return
        self._queue.append({
            "device_id": msg["device_id"],
            "pole_id": msg["pole_id"],
            "event": msg["event"],
            "energized": msg["energized"],
            "device_ts": datetime.fromtimestamp(msg["_ts_epoch"], tz=timezone.utc),
            "received_at": datetime.fromtimestamp(msg["_received_at"], tz=timezone.utc),
            "seq": msg["seq"] if msg["seq"] is not None else -1,
            "battery_mv": msg["battery_mv"],
            "rssi": msg["rssi"],
            "fw": msg["fw"],
            "accepted": accepted,
            "reject_reason": reason or None,
            "clock_skew_s": round(skew, 2),
        })

    def ingest_rate(self) -> float:
        """Messages per second over the last 30 seconds of submissions."""
        now = time.time()
        recent = [(t, n) for t, n in self._rate_window if now - t <= 30]
        if len(recent) < 2:
            return 0.0
        span = max(1e-6, recent[-1][0] - recent[0][0])
        return sum(n for _, n in recent) / span

    # -- writer --------------------------------------------------------------

    async def start(self) -> None:
        self._stop.clear()
        self._task = asyncio.create_task(self._writer_loop(), name="telemetry-writer")

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            await asyncio.wait([self._task], timeout=5)

    async def _writer_loop(self) -> None:
        interval = self.flush_ms / 1000.0
        rows_since_prune = 0
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass
            n = await self.flush_once()
            rows_since_prune += n
            if rows_since_prune > 200_000:
                rows_since_prune = 0
                await self._prune()

    async def flush_once(self) -> int:
        if not self._queue:
            return 0
        batch: list[dict] = []
        while self._queue and len(batch) < self.flush_rows:
            batch.append(self._queue.popleft())
        t0 = time.perf_counter()
        try:
            async with self.session_factory() as session:
                await session.execute(insert(Telemetry), batch)
                await session.commit()
        except Exception:                       # pragma: no cover - archive is best effort
            log.exception("telemetry archive write failed; dropping %d rows", len(batch))
            self.metrics["archive_dropped"] += len(batch)
            return 0
        self.metrics["archived"] += len(batch)
        self.metrics["batches"] += 1
        self.metrics["last_flush_ms"] = round((time.perf_counter() - t0) * 1000, 2)
        return len(batch)

    async def _prune(self) -> None:
        """Keep the archive bounded. In production this is a retention policy on
        a hypertable; here it is a delete of the oldest ids."""
        async with self.session_factory() as session:
            total = await session.scalar(select(func.count(Telemetry.id)))
            if total and total > self.retention_rows:
                cutoff = await session.scalar(
                    select(Telemetry.id).order_by(Telemetry.id.desc())
                    .offset(self.retention_rows).limit(1))
                if cutoff:
                    await session.execute(delete(Telemetry).where(Telemetry.id <= cutoff))
                    await session.commit()

    def snapshot(self) -> dict:
        return {**self.metrics, "queue_depth": len(self._queue),
                "ingest_rate_msg_s": round(self.ingest_rate(), 1),
                **{f"filter_{k}": v for k, v in self.state.counters.items()}}
