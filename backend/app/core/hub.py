"""WebSocket fan-out, with polling as a first-class fallback.

Every push the UI receives is a *hint*, never state: the message says "incident
INC-... changed", and the client re-reads the REST endpoint. That makes the
socket optional. If a host's proxy refuses the upgrade - the classic free-tier
deployment failure - the console falls back to polling `/api/v1/incidents` every
four seconds and nothing else changes. See DEPLOYMENT.md.
"""

from __future__ import annotations

import asyncio
import logging

log = logging.getLogger(__name__)


class Hub:
    def __init__(self) -> None:
        self._clients: set = set()
        self._lock = asyncio.Lock()
        self.sent = 0

    async def register(self, ws) -> None:
        async with self._lock:
            self._clients.add(ws)

    async def unregister(self, ws) -> None:
        async with self._lock:
            self._clients.discard(ws)

    @property
    def client_count(self) -> int:
        return len(self._clients)

    async def broadcast(self, message: dict) -> None:
        if not self._clients:
            return
        dead = []
        for ws in list(self._clients):
            try:
                await ws.send_json(message)
                self.sent += 1
            except Exception:
                dead.append(ws)
        if dead:
            async with self._lock:
                for ws in dead:
                    self._clients.discard(ws)
