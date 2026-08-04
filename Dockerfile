# syntax=docker/dockerfile:1
#
# One image: the console is built here and served by the same process that
# serves the API. That is a deliberate choice for a single-subdivision
# deployment - it removes a whole class of "the frontend can't reach the
# backend" failures (CORS, mixed content, a second URL to configure) and it
# means the public demo is one container on any free tier.

# ---- stage 1: build the operator console -------------------------------------
FROM node:20-alpine AS ui
WORKDIR /ui

COPY frontend/package.json frontend/package-lock.json ./
# --include=dev because the build needs vite/tsc/tailwind, and some CI images
# set NODE_ENV=production which would otherwise skip them.
RUN npm ci --include=dev --no-audit --no-fund

COPY frontend/ ./
RUN npm run build


# ---- stage 2: runtime --------------------------------------------------------
FROM python:3.12-slim AS app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Dependencies first, so a code change does not re-resolve the wheel set.
COPY backend/requirements.txt /app/backend/requirements.txt
RUN pip install --no-cache-dir -r /app/backend/requirements.txt

COPY backend/ /app/backend/
COPY data/ /app/data/
COPY --from=ui /ui/dist /app/static

# Non-root. The container needs to write only to /app/data (the SQLite fallback
# and any regenerated network CSVs).
RUN useradd --create-home --uid 10001 grid && chown -R grid:grid /app/data
USER grid

WORKDIR /app/backend
EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=4s --start-period=25s --retries=4 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health', timeout=3).status==200 else 1)"

# One worker on purpose. Pole liveness lives in this process's memory, so a
# second worker would hold a second, divergent copy of the network state. The
# path to horizontal scale is in ARCHITECTURE.md and it is not "add workers".
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", \
     "--workers", "1", "--proxy-headers", "--forwarded-allow-ips", "*"]
