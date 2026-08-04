"""Application entry point.

One process serves the ingest endpoint, the operator console API, the console's
own static files, and the WebSocket. That is a deliberate simplification for a
single subdivision - ARCHITECTURE.md sets out where the seams are when this has
to become several services for thirty of them.
"""

from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.ai.brief import AIBriefService
from app.api import console, simulator, telemetry
from app.config import settings
from app.core.engine import Engine
from app.db import SessionLocal, init_db
from app.seed import seed

logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
)
log = logging.getLogger("gridsentinel")


@asynccontextmanager
async def lifespan(app: FastAPI):
    t0 = time.perf_counter()
    await init_db()
    await seed(SessionLocal, settings)

    engine = Engine(settings, SessionLocal)
    await engine.start(settings.data_dir)
    app.state.engine = engine
    app.state.ai = AIBriefService(settings)
    log.info("grid-sentinel ready in %.2fs", time.perf_counter() - t0)
    try:
        yield
    finally:
        await engine.stop()


app = FastAPI(
    title="Grid Sentinel",
    description="Fault localization and outage ticketing for one KSPDB subdivision.",
    version="1.0.0",
    lifespan=lifespan,
)

# The console is served from the same origin, so CORS is only here to make the
# API usable from a reviewer's own tooling.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], allow_methods=["*"], allow_headers=["*"],
)

app.include_router(telemetry.router)
app.include_router(console.router)
app.include_router(simulator.router)


@app.exception_handler(ValueError)
async def value_error_handler(request: Request, exc: ValueError):
    return JSONResponse(status_code=400, content={"detail": str(exc)})


@app.exception_handler(KeyError)
async def key_error_handler(request: Request, exc: KeyError):
    return JSONResponse(status_code=404, content={"detail": f"not found: {exc}"})


# --- static console -----------------------------------------------------------
_static = Path(settings.static_dir)
if _static.is_dir():
    app.mount("/assets", StaticFiles(directory=_static / "assets"), name="assets")

    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(_static / "index.html")

    @app.get("/{full_path:path}", include_in_schema=False)
    async def spa(full_path: str):
        """Single-page app fallback: any unmatched GET returns the console."""
        candidate = _static / full_path
        if candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(_static / "index.html")
else:                                                # pragma: no cover
    @app.get("/", include_in_schema=False)
    async def no_ui():
        return {"detail": "Console bundle not built. API is at /api/v1, docs at /docs."}
