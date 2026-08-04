"""Startup seeding.

Acceptance gate G3 says the reviewer must see a working system on first load,
not an empty screen. So the network CSVs are committed to the repo and loaded on
boot; if they are missing (someone cleared `data/`), they are regenerated from
the same seed, which produces a byte-identical network.
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime

from sqlalchemy import func, select

from app.models import Meta, Telemetry

log = logging.getLogger(__name__)

REQUIRED = ["poles.csv", "transformers.csv", "feeders.csv", "ground_truth_topology.csv"]


async def seed(session_factory, settings) -> None:
    data_dir = settings.data_dir
    missing = [f for f in REQUIRED if not (data_dir / f).exists()]
    if missing or settings.regenerate_network:
        from app.sim.network_gen import write_csvs
        log.info("generating synthetic network (missing: %s)", missing or "regenerate=true")
        t0 = time.perf_counter()
        counts = write_csvs(data_dir)
        log.info("network generated in %.2fs: %s", time.perf_counter() - t0, counts)

    async with session_factory() as session:
        row = await session.get(Meta, "seed")
        telemetry_rows = await session.scalar(select(func.count(Telemetry.id)))
        if row is None:
            session.add(Meta(key="seed", value={
                "seeded_at": datetime.now(UTC).isoformat(),
                "data_dir": str(data_dir),
            }, updated_at=datetime.now(UTC)))
            await session.commit()
            log.info("first boot: database initialised")
        else:
            log.info("existing database reused (%s telemetry rows archived)",
                     telemetry_rows or 0)
