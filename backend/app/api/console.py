"""Operator console API: incidents, the network for the map, alerts, health.

Shape note: list endpoints return exactly what the incident list renders and
nothing else. The full affected-pole array on a feeder outage is several
thousand IDs, and shipping that to a browser thirty times to draw a table is how
a console ends up taking eight seconds to load. The detail endpoint has it.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field
from sqlalchemy import desc, func, select

from app.ai.brief import build_context
from app.core.incidents import ALLOWED_TRANSITIONS, OPEN_STATUSES
from app.core.scheduled import day_bounds, parse_iso
from app.core.state import DARK
from app.models import DeviceAlert, Incident, IncidentEvent, SuppressedEvent

router = APIRouter(tags=["console"])
API = "/api/v1"


# --- serialization ------------------------------------------------------------

def _iso(dt) -> str | None:
    return dt.isoformat() if dt else None


def incident_summary(row: Incident) -> dict:
    """What the incident list needs. Nothing that costs kilobytes."""
    return {
        "id": row.id,
        "kind": row.kind,
        "status": row.status,
        "severity": row.severity,
        "feeder_id": row.feeder_id,
        "dt_id": row.dt_id,
        "span_from": row.span_from,
        "span_to": row.span_to,
        "nav": [row.nav_lat, row.nav_lon],
        "pincode": row.pincode,
        "pincode_inferred": row.pincode_inferred,
        "ward": row.ward,
        "confidence": row.confidence,
        "confidence_band": row.confidence_band,
        "topology_source": row.topology_source,
        "corridor_length_m": row.corridor_length_m,
        "affected_pole_count": row.affected_pole_count,
        "monitored_dark_count": row.monitored_dark_count,
        "households_affected": row.households_affected,
        "detected_at": _iso(row.detected_at),
        "first_symptom_at": _iso(row.first_symptom_at),
        "detect_latency_s": row.detect_latency_s,
        "restored_fraction": row.restored_fraction,
        "restoration_disputed": row.restoration_disputed,
        "crew_id": row.crew_id,
        "acknowledged_at": _iso(row.acknowledged_at),
        "resolved_at": _iso(row.resolved_at),
        "verified_at": _iso(row.verified_at),
        "closed_at": _iso(row.closed_at),
        "scheduled_outage_id": row.scheduled_outage_id,
        "age_s": round(time.time() - row.detected_at.timestamp(), 1) if row.detected_at else None,
    }


def incident_detail(row: Incident, events: list[IncidentEvent], graph) -> dict:
    out = incident_summary(row)
    out.update({
        "confidence_factors": row.confidence_factors,
        "candidate_spans": row.candidate_spans,
        "search_corridor": row.search_corridor,
        "affected_poles": row.affected_poles,
        "affected_pole_points": [
            [graph.poles[p].lat, graph.poles[p].lon]
            for p in (row.affected_poles or []) if p in graph.poles
        ],
        "ai_brief": row.ai_brief,
        "notes": row.notes,
        "verify_latency_s": row.verify_latency_s,
        "allowed_transitions": sorted(ALLOWED_TRANSITIONS.get(row.status, set())),
        "timeline": [{
            "at": _iso(e.at), "kind": e.kind, "actor": e.actor,
            "message": e.message, "payload": e.payload,
        } for e in events],
    })
    return out


# --- incidents ----------------------------------------------------------------

@router.get(API + "/incidents", summary="Incident list for the console")
async def list_incidents(
    request: Request,
    status: str | None = Query(None, description="Comma-separated statuses, or 'open'"),
    feeder_id: str | None = None,
    limit: int = Query(200, le=1000),
) -> dict:
    engine = request.app.state.engine
    stmt = select(Incident).order_by(desc(Incident.detected_at)).limit(limit)
    if status == "open":
        stmt = stmt.where(Incident.status.in_(OPEN_STATUSES))
    elif status:
        stmt = stmt.where(Incident.status.in_([s.strip() for s in status.split(",")]))
    if feeder_id:
        stmt = stmt.where(Incident.feeder_id == feeder_id)

    async with engine.session_factory() as session:
        rows = (await session.execute(stmt)).scalars().all()
    items = [incident_summary(r) for r in rows]
    return {
        "incidents": items,
        "counts": {
            "open": sum(1 for i in items if i["status"] in OPEN_STATUSES),
            "disputed": sum(1 for i in items if i["restoration_disputed"]),
            "unacknowledged": sum(1 for i in items if i["status"] == "detected"),
        },
        "debouncing": len(engine.incidents.pending),
        "server_time": datetime.now(UTC).isoformat(),
    }


@router.get(API + "/incidents/{incident_id}", summary="Full incident record")
async def get_incident(incident_id: str, request: Request) -> dict:
    engine = request.app.state.engine
    async with engine.session_factory() as session:
        row = await session.get(Incident, incident_id)
        if row is None:
            raise HTTPException(404, f"no incident {incident_id}")
        events = (await session.execute(
            select(IncidentEvent).where(IncidentEvent.incident_id == incident_id)
            .order_by(IncidentEvent.id))).scalars().all()
    return incident_detail(row, events, engine.graph)


class TransitionIn(BaseModel):
    to: str = Field(..., description="acknowledged | crew_assigned | resolved | cancelled")
    actor: str = "Control Room Operator"
    crew_id: str | None = None
    note: str | None = None


@router.post(API + "/incidents/{incident_id}/transition",
             summary="Move a ticket through the lifecycle")
async def transition(incident_id: str, body: TransitionIn, request: Request) -> dict:
    engine = request.app.state.engine
    try:
        result = await engine.incidents.transition(
            incident_id, body.to, body.actor, body.crew_id, body.note)
    except KeyError:
        raise HTTPException(404, f"no incident {incident_id}") from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    await engine.hub.broadcast({"type": "incident_updated", "incident_id": incident_id})
    return result


@router.post(API + "/incidents/{incident_id}/close",
             summary="Close a ticket (only after telemetry has verified restoration)")
async def close_incident(incident_id: str, request: Request) -> dict:
    engine = request.app.state.engine
    try:
        return await engine.incidents.close(incident_id, actor="Control Room Operator")
    except KeyError:
        raise HTTPException(404, f"no incident {incident_id}") from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


# --- the AI feature -----------------------------------------------------------

@router.post(API + "/incidents/{incident_id}/brief",
             summary="Crew field brief (LLM, with a deterministic fallback)")
async def incident_brief(incident_id: str, request: Request,
                         refresh: bool = False) -> dict:
    engine = request.app.state.engine
    ai = request.app.state.ai
    async with engine.session_factory() as session:
        row = await session.get(Incident, incident_id)
        if row is None:
            raise HTTPException(404, f"no incident {incident_id}")
        if row.ai_brief and not refresh:
            return row.ai_brief
        ctx = build_context(row, engine.graph)
        brief = await ai.brief(ctx)
        row.ai_brief = brief
        await session.commit()
    return brief


class AskIn(BaseModel):
    question: str = Field(..., max_length=600)


@router.post(API + "/incidents/{incident_id}/ask",
             summary="Ask a question about one incident, answered only from its record")
async def incident_ask(incident_id: str, body: AskIn, request: Request) -> dict:
    engine = request.app.state.engine
    async with engine.session_factory() as session:
        row = await session.get(Incident, incident_id)
        if row is None:
            raise HTTPException(404, f"no incident {incident_id}")
        ctx = build_context(row, engine.graph)
    return await request.app.state.ai.answer(ctx, body.question)


# --- network for the map ------------------------------------------------------

@router.get(API + "/network/summary", summary="Counts and topology provenance")
async def network_summary(request: Request) -> dict:
    engine = request.app.state.engine
    g = engine.graph
    counts = engine.state.snapshot_counts()
    return {
        **g.stats(),
        "pole_states": counts,
        "substations": sorted({f.substation_id for f in g.feeders.values()}),
        "households_total": sum(d.households_served for d in g.dts.values()),
    }


@router.get(API + "/network/transformers", summary="Transformer layer for the map")
async def transformers(request: Request) -> dict:
    engine = request.app.state.engine
    g = engine.graph
    now = time.time()
    out = []
    for dt_id, dt in g.dts.items():
        poles = g.dt_poles.get(dt_id, [])
        dark = sum(1 for p in poles if engine.state.effective_status(p, now) == DARK)
        out.append({
            "dt_id": dt_id, "feeder_id": dt.feeder_id,
            "lat": dt.lat, "lon": dt.lon,
            "capacity_kva": dt.capacity_kva,
            "households_served": dt.households_served,
            "pole_count": len(poles), "dark_poles": dark,
            "topology_source": g.dt_topology_source.get(dt_id),
            "topology_confidence": g.dt_topology_conf.get(dt_id),
            "ward": dt.ward, "pincode": dt.pincode,
        })
    return {"transformers": out}


@router.get(API + "/network/dt/{dt_id}", summary="One transformer's poles and spans")
async def dt_detail(dt_id: str, request: Request) -> dict:
    engine = request.app.state.engine
    g = engine.graph
    if dt_id not in g.dt_poles:
        raise HTTPException(404, f"no transformer {dt_id}")
    now = time.time()
    poles, spans = [], []
    for pid in g.dt_poles[dt_id]:
        p = g.poles[pid]
        poles.append({
            "pole_id": pid, "lat": p.lat, "lon": p.lon,
            "status": engine.state.effective_status(pid, now),
            "has_device": p.has_device, "pole_type": p.pole_type,
            "pincode": p.pincode, "pincode_inferred": p.pincode_inferred,
        })
        parent = g.parent.get(pid)
        frm = ([g.poles[parent].lat, g.poles[parent].lon] if parent
               else [g.dts[dt_id].lat, g.dts[dt_id].lon])
        spans.append({
            "from_pole": parent, "to_pole": pid,
            "from": frm, "to": [p.lat, p.lon],
            "edge_confidence": g.edge_conf.get(pid),
            "source": g.edge_source.get(pid),
        })
    dt = g.dts[dt_id]
    return {
        "dt_id": dt_id, "lat": dt.lat, "lon": dt.lon,
        "topology_source": g.dt_topology_source.get(dt_id),
        "topology_confidence": g.dt_topology_conf.get(dt_id),
        "poles": poles, "spans": spans,
    }


# --- noise and audit surfaces -------------------------------------------------

@router.get(API + "/device-alerts", summary="Devices we believe are broken (never outages)")
async def device_alerts(request: Request, limit: int = 60) -> dict:
    """Two different problems share this table, and the console separates them.

    `impossible_dark` is a device contradicting itself - it reports darkness
    while the poles below it report light. That is one pole's lamp circuit, and
    it is the false positive we most want to avoid raising.

    `silent_device` is a modem that has simply stopped talking. Never an outage,
    but it is a blind spot, and there are usually a few hundred of them across a
    subdivision. `counts` carries the true total so the console can say how many
    there are without shipping a list of every one.
    """
    engine = request.app.state.engine
    async with engine.session_factory() as session:
        rows = (await session.execute(
            select(DeviceAlert).where(DeviceAlert.resolved.is_(False))
            .order_by(DeviceAlert.kind, desc(DeviceAlert.last_seen)).limit(limit)
        )).scalars().all()
        counts = dict((await session.execute(
            select(DeviceAlert.kind, func.count())
            .where(DeviceAlert.resolved.is_(False)).group_by(DeviceAlert.kind))).all())
    g = engine.graph
    return {"alerts": [{
        "pole_id": r.pole_id, "device_id": r.device_id, "kind": r.kind,
        "first_seen": _iso(r.first_seen), "last_seen": _iso(r.last_seen),
        "detail": r.detail,
        "lat": g.poles[r.pole_id].lat if r.pole_id in g.poles else None,
        "lon": g.poles[r.pole_id].lon if r.pole_id in g.poles else None,
    } for r in rows], "counts": counts, "returned": len(rows)}


@router.get(API + "/suppressions", summary="Dark regions we deliberately did not ticket")
async def suppressions(request: Request, limit: int = 50) -> dict:
    engine = request.app.state.engine
    async with engine.session_factory() as session:
        rows = (await session.execute(
            select(SuppressedEvent).order_by(desc(SuppressedEvent.at)).limit(limit)
        )).scalars().all()
    return {"suppressed": [{
        "at": _iso(r.at), "reason": r.reason, "scope": r.scope,
        "target_id": r.target_id, "pole_count": r.pole_count, "detail": r.detail,
    } for r in rows]}


@router.get("/scheduled-outages",
            summary="The department's planned-shutdown feed (mocked, exact upstream shape)")
async def scheduled_outages(request: Request,
                            **_: str) -> list[dict]:
    """Mirrors `GET /scheduled-outages?from=&to=` from the brief, including the
    response shape, so the ingest side could be pointed at the real feed by
    changing a base URL."""
    engine = request.app.state.engine
    params = request.query_params
    now = time.time()
    frm = parse_iso(params["from"]) if "from" in params else day_bounds(now)[0]
    to = parse_iso(params["to"]) if "to" in params else day_bounds(now)[1]
    return [w.as_api_dict() for w in engine.scheduled.between(frm, to)]


@router.get(API + "/scheduled-outages/state",
            summary="Our view of the feed, including what telemetry confirmed")
async def scheduled_state(request: Request) -> dict:
    engine = request.app.state.engine
    now = time.time()
    return {"windows": [{
        **w.as_api_dict(),
        "cancelled": w.cancelled,
        "confirmed_by_telemetry": w.confirmed_by_telemetry,
        "active_now": w.covers(now, engine.scheduled.overrun_grace_s),
        "overran_by_s": round(w.overran_by(now), 0),
    } for w in engine.scheduled.between(now - 86400, now + 172800)]}


# --- health and metrics -------------------------------------------------------

@router.get(API + "/health", summary="Liveness plus every internal counter")
async def health(request: Request) -> dict:
    engine = request.app.state.engine
    ai = request.app.state.ai
    return {"status": "ok", "ai": {"enabled": ai.enabled, "model": ai.s.anthropic_model,
                                   **ai.stats}, **engine.health()}


@router.get(API + "/poles/{pole_id}", summary="One pole's live state and evidence")
async def pole_state(pole_id: str, request: Request) -> dict:
    engine = request.app.state.engine
    g = engine.graph
    if pole_id not in g.poles:
        raise HTTPException(404, f"no pole {pole_id}")
    p = g.poles[pole_id]
    st = engine.state.states.get(pole_id)
    now = time.time()
    return {
        "pole_id": pole_id, "lat": p.lat, "lon": p.lon,
        "dt_id": p.dt_id, "feeder_id": p.feeder_id, "ward": p.ward,
        "pincode": p.pincode, "pincode_inferred": p.pincode_inferred,
        "pole_type": p.pole_type, "device_id": p.device_id,
        "parent_pole_id": g.parent.get(pole_id),
        "edge_source": g.edge_source.get(pole_id),
        "edge_confidence": g.edge_conf.get(pole_id),
        "children": g.children.get(pole_id, []),
        "downstream_poles": len(g.descendants(pole_id)) - 1,
        "status": engine.state.effective_status(pole_id, now),
        "telemetry": None if st is None else {
            "last_message_s_ago": round(now - st.last_msg_at, 1) if st.last_msg_at else None,
            "last_seq": st.last_seq, "battery_mv": st.battery_mv, "rssi": st.rssi,
            "fw": st.fw, "sends_dying_gasp": st.sends_dying_gasp,
            "clock_skew_s": round(st.clock_skew_s, 1),
            "messages": st.msgs, "dropped": st.dropped, "boots": st.boots,
        },
    }


# --- realtime -----------------------------------------------------------------

@router.websocket("/ws")
async def ws(websocket: WebSocket):
    """Push hints only. Every message tells the client to re-read a REST
    endpoint, so a proxy that refuses the upgrade costs nothing but freshness -
    the console falls back to polling. See DEPLOYMENT.md."""
    await websocket.accept()
    engine = websocket.app.state.engine
    await engine.hub.register(websocket)
    try:
        await websocket.send_json({"type": "hello", "server_time": time.time()})
        while True:
            # The client sends nothing; this is a keepalive read that also
            # detects a closed socket promptly.
            try:
                await asyncio.wait_for(websocket.receive_text(), timeout=30)
            except TimeoutError:
                await websocket.send_json({"type": "ping", "t": time.time()})
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        await engine.hub.unregister(websocket)
