# Deployment

Written for someone who has this repo and nothing else.

- [Prerequisites](#prerequisites)
- [Run it](#run-it-one-command)
- [Verify it worked](#verify-it-worked)
- [Environment variables](#environment-variables)
- [Deploying to a public URL](#deploying-to-a-public-url)
- [Troubleshooting](#troubleshooting)
- [Reset to a clean state](#reset-to-a-clean-state)
- [Local development without Docker](#local-development-without-docker)

---

## Prerequisites

| Tool | Version | Notes |
|---|---|---|
| Docker Engine | ≥ 24 | Docker Desktop 4.30+ on macOS/Windows |
| Docker Compose | ≥ 2.20 | `docker compose`, not `docker-compose` |
| RAM available to Docker | ≥ 2 GB | The app uses ~350 MB; Postgres ~150 MB |
| Disk | ~1.5 GB | Base images plus the build |

Nothing else. No Python, no Node, no database client, no migration tool.

Verify:

```bash
docker --version          # Docker version 24.x or newer
docker compose version    # Docker Compose version v2.20.x or newer
docker info | grep -i "server version"   # daemon is actually running
```

---

## Run it (one command)

```bash
git clone https://github.com/Shreyanshsaboo/grid-sentinel.git
cd grid-sentinel
docker compose up
```

First run takes **2 to 4 minutes** (pulls `node:20-alpine`, `python:3.12-slim`,
`postgres:16-alpine`, builds the console). Subsequent runs start in **~15
seconds**.

You are looking for these lines:

```
grid-sentinel-db-1   | database system is ready to accept connections
grid-sentinel-app-1  | INFO  app.db: database ready: db:5432/grid
grid-sentinel-app-1  | INFO  app.core.topology: topology built: 29 surveyed DTs, 38 inferred, 5641 poles, 0.12s
grid-sentinel-app-1  | INFO  app.core.engine: engine ready in 0.19s
grid-sentinel-app-1  | INFO  gridsentinel: grid-sentinel ready in 0.21s
grid-sentinel-app-1  | INFO  Uvicorn running on http://0.0.0.0:8000
```

Then open **<http://localhost:8000>**.

To run detached: `docker compose up -d`, then `docker compose logs -f app`.

---

## Verify it worked

**1. The console loads with a working network.** <http://localhost:8000> shows
"0 open outages", a dark map of south Bengaluru with transformer markers, and a
right-hand panel reading *5,641 poles (5,184 monitored) · 29 surveyed, 38
inferred*.

**2. Health check:**

```bash
curl -s localhost:8000/api/v1/health | python3 -m json.tool | head -30
```

Expect `"status": "ok"`, `"poles": 5641`, and a `pole_states` histogram in which
most poles are `live`.

**3. Inject a fault and watch it become a ticket.** In the console, open the
**Simulator** tab (left rail) and press **"Snap an LT span · surveyed line"**.
Within ~20 seconds an incident appears in the feed, the map flies to it, and the
detail panel shows the span, the coordinates and the PIN code.

Or from the shell:

```bash
# Break a span. The response tells you the ground truth, which span it
# actually broke, so you can check the answer.
curl -sX POST localhost:8000/api/v1/sim/fault/span \
     -H 'content-type: application/json' -d '{"topology":"surveyed"}' | python3 -m json.tool

# Wait ~20s, then:
curl -s 'localhost:8000/api/v1/incidents?status=open' | python3 -m json.tool

# Repair it (use the fault_id from the first response). The ticket verifies
# itself from the restoration telemetry within ~60s.
curl -sX POST localhost:8000/api/v1/sim/repair/SIM-0001 | python3 -m json.tool
```

**4. The whole acceptance checklist in one command:**

```bash
pip install httpx                                        # the only dependency
python3 scripts/demo.py --base-url http://localhost:8000
```

`scripts/demo.py` runs every scenario the brief's self-check asks for and prints
PASS/FAIL for each:

| Scenario | Expected |
|---|---|
| One span fault | Exactly one ticket, located, with a PIN code |
| Three simultaneous faults | Three tickets, not one, not thirty |
| Dead modem, line still live | No ticket, ever |
| Published load shedding | No ticket; a suppression record with a reason |
| Repair | Auto-verified from telemetry, nobody clicks anything |
| Resolved while poles are dark | Disputed, and `close` refused with 409 |

It runs against the container from your shell (the script is not baked into the
image; it is a client, and it only needs `httpx`). A full run takes **4 to 6
minutes**, most of it deliberate waiting: detection is debounced 12 to 40 s and
restoration is held for 30 s after the poles report back. `--quick` skips the two
restoration scenarios. The exit code is 0 only if every scenario passed.

The last run against a clean `docker compose up` passed **6/6**. It ends like
this:

```
========================================================================
  PASS  one span fault -> exactly one ticket, located, with a PIN
  PASS  three simultaneous faults -> three separate tickets
  PASS  dead modem with power on -> no fault ticket
  PASS  published scheduled outage -> no fault ticket
  PASS  repair -> auto-verified without anyone clicking
  PASS  resolved while dark -> disputed, and close is refused
========================================================================
  6/6 scenarios passed
```

If a scenario fails, the line under it says what was observed rather than just
that it failed, and the two suppression bugs in DECISIONS.md #24 were both found
this way.

**5. API documentation:** <http://localhost:8000/docs>.

---

## Environment variables

Every variable has a working default. `docker compose up` needs **none** of
them. Copy `.env.example` to `.env` only to change something.

| Variable | Required | Default | What it does |
|---|---|---|---|
| `DATABASE_URL` | no | `postgresql+asyncpg://grid:grid@db:5432/grid` (set by compose) | Also accepts `sqlite+aiosqlite:////app/data/grid.db` (four slashes, an absolute path) for a single-container deploy. `postgres://` and `postgresql://` URLs are rewritten to the asyncpg driver automatically, which is what most hosts hand you. |
| `HOST_PORT` | no | `8000` | Host port for the console. Change if 8000 is taken. |
| `ANTHROPIC_API_KEY` | **no** | empty | Enables the LLM crew brief. **Without it everything still works**: the brief renders from a deterministic template and the console says so. |
| `ANTHROPIC_MODEL` | no | `claude-opus-5` | Model for the crew brief. |
| `AI_TIMEOUT_S` | no | `12` | After this the brief falls back to the template. |
| `AI_MAX_OUTPUT_TOKENS` | no | `2500` | Covers thinking plus the JSON brief. |
| `DETECTION_INTERVAL_S` | no | `3` | How often dirty transformers are re-evaluated. |
| `DEBOUNCE_S` | no | `40` | Hold before a 2 to 24 pole dark region becomes a ticket. |
| `DEBOUNCE_LARGE_S` / `DEBOUNCE_LARGE_POLES` | no | `12` / `25` | Fast path for large outages. |
| `SILENCE_THRESHOLD_S` | no | `1900` | Two missed heartbeats plus jitter. A device quiet this long is *unknown*, never dark. |
| `CLUSTER_RADIUS_M` | no | `55` | Dark-region grouping radius, used only where topology was inferred. |
| `RESTORE_FRACTION` / `RESTORE_HOLD_S` | no | `0.85` / `30` | Share of monitored dark poles that must report back, and for how long, before a ticket auto-verifies. |
| `SCHEDULED_OVERRUN_GRACE_S` | no | `2400` | Keep suppressing this long past a published shutdown's end before escalating. |
| `INGEST_QUEUE_MAX` | no | `200000` | Archive queue. Beyond this, audit rows are shed (counted, never state). |
| `SIMULATOR_ENABLED` | no | `true` | Set `false` for a production-shaped deployment with no injection endpoints. |
| `REGENERATE_NETWORK` | no | `false` | Rebuild the synthetic network instead of using the committed CSVs. |
| `LOG_LEVEL` | no | `INFO` | `DEBUG` is loud; the simulator emits ~6 msg/s of heartbeats. |

> **Secrets:** there are none in this repo, and `ANTHROPIC_API_KEY` is read from
> the environment only. `.env` is gitignored; `.env.example` contains no values.

---

## Deploying to a public URL

The app is **one container** that serves the API and the console, and it runs on
SQLite if you do not give it a Postgres. That makes it deployable to any host
that can build a Dockerfile.

### Render (what the live demo uses)

`render.yaml` is committed, so:

1. Push the repo to GitHub.
2. Render → **New → Blueprint** → point it at the repo.
3. Deploy. Render reads `render.yaml`, builds the Dockerfile, provisions a free
   Postgres, and wires `DATABASE_URL` in.
4. Optionally add `ANTHROPIC_API_KEY` under **Environment**.

### Fly.io

```bash
fly launch --no-deploy      # accept the Dockerfile it detects
fly volumes create griddata --size 1 --region blr
fly deploy
```

`fly.toml` is committed with the volume mounted at `/app/data`, `DATABASE_URL`
set to SQLite on that volume, and **512 MB of memory**, because the 256 MB default is
OOM-killed while inferring the topology at boot.

### Anything else

```bash
docker build -t grid-sentinel .
docker run -p 8000:8000 \
  -e DATABASE_URL="sqlite+aiosqlite:////app/data/grid.db" grid-sentinel
```

Note the **four** slashes. `sqlite+aiosqlite:///./data/grid.db` is a *relative*
path and resolves against the image's working directory (`/app/backend`), which
the non-root user cannot write to, so you get `PermissionError: [Errno 13]
Permission denied: 'data'` on startup. Only `/app/data` is writable.

> **Free tiers cold-start.** The live demo sleeps after inactivity and takes
> **40 to 60 seconds** to wake on the first request. If the page hangs, wait; it
> is not broken. This is also why the demo video exists.

---

## Troubleshooting

Everything in this section is a failure I actually hit building or deploying
this, in roughly the order I hit them.

### `Bind for 0.0.0.0:8000 failed: port is already allocated`

Another container or process owns 8000.

```bash
lsof -nP -iTCP:8000 -sTCP:LISTEN     # macOS/Linux: who has it
docker ps --format '{{.Names}}\t{{.Ports}}' | grep 8000
```

Fix: run on a different host port. The mapping is parameterised for exactly this.

```bash
HOST_PORT=8080 docker compose up      # then use http://localhost:8080
```

### The app container exits immediately with `connection refused` to the database

Postgres takes a few seconds to run `initdb` on first boot, and the app dies if
it connects before that. The compose file has a `healthcheck` on `db` and
`depends_on: condition: service_healthy` precisely to prevent this. If you have
edited the compose file and removed either, this is why.

```bash
docker compose logs db | tail -20     # look for "ready to accept connections"
docker compose up --force-recreate
```

### `sh: tsc: not found` / `vite: not found` during the build

npm skipped devDependencies. This happens when `NODE_ENV=production` is set in
the build environment or the npm config has `omit=dev`. I hit exactly this
locally. The Dockerfile pins it with `npm ci --include=dev`. If you have changed
that line, change it back.

```bash
npm config get omit    # 'dev' means your global npm config will skip them
```

### `no matching manifest for linux/arm64` (Apple Silicon) or a very slow build

All three base images (`node:20-alpine`, `python:3.12-slim`, `postgres:16-alpine`)
publish arm64 and amd64, so this should not happen. If it does, you are on a
mirror that only has amd64:

```bash
docker build --platform linux/amd64 -t grid-sentinel .   # works, ~3x slower under emulation
```

### `PermissionError: [Errno 13] Permission denied: 'data'` on startup

You passed a **relative** SQLite URL. `sqlite+aiosqlite:///./data/grid.db` (three
slashes) resolves against the image's working directory, `/app/backend`, and the
container runs as a non-root user that can only write to `/app/data`.

```bash
-e DATABASE_URL="sqlite+aiosqlite:////app/data/grid.db"    # four slashes
```

This is what `fly.toml` sets. It does not affect `docker compose`, which uses
Postgres.

### Tickets from a previous run sit in the console and never close

Fixed, but worth knowing what it looked like: after a restart, open tickets were
reloaded as database rows only, not back into the detection loop's working set.
Nothing checked them for restoration, so they stayed open forever, and new
evidence for the same wire raised a *second* ticket beside the first. If you see
this, you are running a build from before that fix. `IncidentManager.load_open`
should call `_from_row`, and `test_an_open_ticket_survives_a_restart_and_can_still_verify`
covers it.

### The console loads but every panel is empty, and `/api/v1/health` 404s

You are looking at a stale frontend build served without the backend, usually
`npm run preview` instead of the container. In production the console and the API
are the **same origin and the same process**. Use the container, or run the Vite
dev server (`npm run dev`), which proxies `/api` and `/ws` to `localhost:8000`.

### The transport indicator in the header says "polling", not "live"

The WebSocket upgrade is not getting through. This is common behind proxies that
do not forward `Upgrade`/`Connection` headers, and on some free tiers.

**Nothing is broken.** Pushes are hints, not state. The console re-reads REST on
every push, so with the socket down it just polls every 4 s and the only cost is
freshness. If you want the socket working behind nginx:

```nginx
location /ws {
    proxy_pass http://app:8000;
    proxy_http_version 1.1;
    proxy_set_header Upgrade    $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_read_timeout 3600s;
}
```

The app already runs with `--proxy-headers --forwarded-allow-ips "*"`, so
`X-Forwarded-Proto` is honoured and the client picks `wss://` on HTTPS.

### CORS errors in the browser console

You are serving the console from a different origin than the API. In the
container they are the same origin and CORS never applies. The API does send
`Access-Control-Allow-Origin: *` so a reviewer can drive it from their own
tooling. If you are seeing CORS errors, check that the request is actually
reaching the app and not a proxy returning an error page.

### Map tiles do not load

Tiles come from CARTO's free basemap CDN over the public internet. On a network
that blocks it the map renders empty (dark) but **everything else works**: the
incident feed, coordinates, PIN codes and the crew brief are all independent of
tiles. Coordinates are always shown as text and are copyable, precisely so the
map is never load-bearing.

### The container is killed on a free tier (OOM)

The app holds the whole network in memory: ~350 MB resident with 5,641 poles.
On a 512 MB instance that is tight once Python's allocator fragments. Options:

```bash
REGENERATE_NETWORK=true   # plus edit GenConfig in backend/app/sim/network_gen.py
                          # to reduce dts_per_feeder. A 2,000-pole network fits in ~200 MB
TELEMETRY_RETENTION_ROWS=200000   # smaller archive
```

Render's free web service (512 MB) runs it; Fly's smallest (256 MB) does not.

### Startup takes 40 to 60 s and the first request times out

Free-tier cold start. The instance was asleep. Wait and retry; the health check
will start answering. Say so to anyone reviewing, which is why it is also in the
README.

### "The simulator says it injected a fault but no ticket appeared"

Three legitimate reasons, in order of likelihood:

1. **It is still in the debounce window.** 12 to 40 s for most faults, and **15
   minutes** for a single-pole outage that has monitored poles below it (that
   wait is what distinguishes a snapped span from a failed lamp circuit, see
   ARCHITECTURE.md). The header shows a `debouncing` count.
2. **It was suppressed.** Check the **Filtered** tab or
   `GET /api/v1/suppressions`. A published load-shedding window is supposed to be
   suppressed.
3. **No gasps arrived.** ~2 to 3% of faults produce no dying gasp at all (30% loss
   per device, firmware 1.2.x sends none, 4% of the fleet is offline). The
   response from the injection endpoint tells you how many gasps were sent. If
   it says 0, this is the case, and detection would fall back to missed
   heartbeats ~30 minutes later.

### Tests fail with `ModuleNotFoundError: No module named 'app'`

Run pytest from `backend/`, which has the `pytest.ini` that sets `pythonpath`.

```bash
cd backend && python -m pytest -q
```

### `docker compose up` succeeds but the console shows 0 poles

The CSVs under `data/` are missing (they are committed, so this means they were
deleted or excluded). The app regenerates them from a fixed seed on boot; check
the logs for `generating synthetic network`. If `data/` is not writable in your
container, that regeneration fails; the Dockerfile chowns it to the `grid` user
for this reason.

---

## Reset to a clean state

```bash
# Repair every simulated fault and revive every device. Keeps the tickets.
curl -sX POST localhost:8000/api/v1/sim/reset

# Wipe the database (incidents, telemetry, everything) and start over.
docker compose down -v && docker compose up

# Also rebuild the image from scratch.
docker compose down -v
docker compose build --no-cache
docker compose up
```

`docker compose down -v` removes the `pgdata` volume. The synthetic network is
regenerated identically from a fixed seed, so a reset gives you the same
5,641-pole network every time.

---

## Local development without Docker

```bash
# Backend
python3 -m venv .venv && source .venv/bin/activate
pip install -r backend/requirements-dev.txt
cd backend && DATABASE_URL="sqlite+aiosqlite:///../data/grid.db" \
  uvicorn app.main:app --reload --port 8000

# Frontend (separate terminal). Proxies /api and /ws to :8000
cd frontend && npm install && npm run dev     # http://localhost:5173

# Tests and lint
cd backend && python -m pytest -q
ruff check backend/ scripts/

# The measured numbers in ARCHITECTURE.md
python scripts/eval_localization.py --trials 400 > docs/eval.json
python scripts/measure.py --base-url http://localhost:8000
```
