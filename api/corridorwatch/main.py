"""CorridorWatch FastAPI application.

Public open data (towers, roads, vector tiles, TPS occurrences, aoristic/KDE) needs no identity.
Phone pings, plate reads and 911 CAD need an analyst identity: every query runs under that analyst's
Postgres role and judicial authorizations (RLS), and every call is written to the hash-chained audit log.
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Response, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text

from . import __version__
from .analytics import router as analytics_router
from .db import (CORS, LIVE_STREAM, Analyst, audit, current_analyst, engine, redis_client, resolve_analyst, scoped)
from .services import replay, spatial

app = FastAPI(title="CorridorWatch API", version=__version__,
              description="Geospatial crime analysis & cell-tower trajectory along Hwy 401 / 6 / 403 (Charter s. 8 scoped).")
app.add_middleware(CORSMiddleware, allow_origins=list(CORS), allow_methods=["*"], allow_headers=["*"])
app.include_router(analytics_router)

EPOCH = datetime(2000, 1, 1, tzinfo=timezone.utc)
FAR = datetime(2100, 1, 1, tzinfo=timezone.utc)


def _bbox(bbox: str | None):
    if not bbox:
        return None
    try:
        v = tuple(float(x) for x in bbox.split(","))
        assert len(v) == 4
        return v
    except Exception:  # noqa: BLE001
        raise HTTPException(422, "bbox must be 'minLon,minLat,maxLon,maxLat'")


@app.get("/health")
async def health():
    with engine().connect() as c:
        c.execute(text("SELECT 1"))
    with scoped(Analyst(id="healthcheck", role="analyst")) as c:
        c.execute(text("SELECT 1"))
    r = redis_client()
    try:
        await r.ping()
    finally:
        await r.aclose()
    return {"status": "ok", "version": __version__}


@app.get("/meta")
def meta(a: Analyst = Depends(current_analyst)):
    """Dataset extent and counts; sensitive counts are what *this analyst* may see."""
    with engine().connect() as c:
        public = {t: c.execute(text(f"SELECT count(*) FROM {t}")).scalar_one() for t in (
            "gis_infrastructure.cell_towers", "gis_infrastructure.road_network", "gis_infrastructure.road_segments",
            "gis_infrastructure.alpr_gantries", "investigative_events.occurrences")}
        bbox = c.execute(text("SELECT ST_XMin(e), ST_YMin(e), ST_XMax(e), ST_YMax(e) FROM "
                              "(SELECT ST_Extent(geom) AS e FROM gis_infrastructure.road_network) x")).one()
        sources = dict(c.execute(text("SELECT source, count(*) FROM gis_infrastructure.cell_towers GROUP BY 1")).all())
    with scoped(a) as c:
        scoped_counts = {t: c.execute(text(f"SELECT count(*) FROM {t}")).scalar_one() for t in (
            "investigative_events.cdr_pings", "investigative_events.alpr_reads", "investigative_events.cad_events")}
        win = c.execute(text("SELECT min(received_utc), max(received_utc) FROM investigative_events.cad_events")).one()
    return {"analyst": a.model_dump(), "event_window_utc": [win[0], win[1]], "counts": {**public, **scoped_counts},
            "bbox": list(bbox), "tower_sources": sources}


@app.get("/me")
def me(a: Analyst = Depends(current_analyst)):
    with scoped(a) as c:
        w = c.execute(text("""SELECT warrant_ref, authorization_type, target_type, target_identifier, valid_from, valid_to
                              FROM governance.judicial_authorizations ORDER BY valid_from, warrant_ref""")).mappings().all()
    return {"analyst_id": a.id, "role": a.role, "authorizations": w}


# ------------------------------------------------------------ analytics -----
@app.get("/spatial/cotravelers")
def cotravelers(start: datetime = EPOCH, end: datetime = FAR, window_min: int = Query(10, ge=1, le=60),
                min_towers: int = Query(12, ge=2), min_municipalities: int = Query(3, ge=1), min_days: int = Query(2, ge=1),
                limit: int = Query(200, le=2000), a: Analyst = Depends(current_analyst)):
    with scoped(a) as c:
        res = spatial.cotravelers(c, start, end, window_min, min_towers, min_municipalities, min_days, limit)
        audit(c, "COTRAVELERS", None, {"min_towers": min_towers, "results": len(res)})
    return {"params": {"window_min": window_min, "min_towers": min_towers, "min_municipalities": min_municipalities,
                       "min_days": min_days}, "results": res}


@app.get("/spatial/alpr-correlate/{plate}")
def alpr_correlate(plate: str, minutes: int = Query(5, ge=1, le=30), km: float = Query(3.0, gt=0, le=20),
                   fuzzy: bool = False, limit: int = Query(25, le=200), a: Analyst = Depends(current_analyst)):
    with scoped(a) as c:
        out = spatial.alpr_correlate(c, plate, minutes, km, fuzzy, limit)
        audit(c, "ALPR_CORRELATE", plate, {"reads": len(out["reads"]), "devices": len(out["devices"])})
    if not out["reads"]:
        raise HTTPException(404, f"no ALPR reads for {out['plate']} within your authorizations")
    return out


@app.get("/spatial/cad-correlate/{ident}")
def cad_correlate(ident: str, plate: str | None = None, minutes: int = Query(120, ge=5, le=360),
                  meters: float = Query(300, gt=0, le=5000), all_types: bool = False, limit: int = Query(50, le=500),
                  a: Analyst = Depends(current_analyst)):
    """911 calls that a device's own pings place it near (optionally flagging a caller-reported plate)."""
    with scoped(a) as c:
        res = spatial.cad_correlate(c, ident, plate, minutes, meters, all_types, limit)
        audit(c, "CAD_CORRELATE", ident, {"plate": plate, "results": len(res)})
    return {"ident": ident, "plate": plate, "results": res}


@app.get("/spatial/aoristic-hotspots")
def aoristic(offence: str | None = None, start: datetime = EPOCH, end: datetime = FAR,
             hours: str | None = Query(None, description="local hours for the KDE, e.g. '22,23,0,1,2,3,4,5'"),
             bandwidth_m: float = Query(750, ge=100, le=5000), cell_m: float = Query(250, ge=50, le=2000),
             top: int = Query(25, le=500)):
    hrs = [int(h) for h in hours.split(",")] if hours else None
    if hrs and any(h < 0 or h > 23 for h in hrs):
        raise HTTPException(422, "hours must be 0-23")
    with engine().connect() as c:
        hourly = spatial.aoristic_hourly(c, offence, start, end)
        cells = spatial.kde_hotspots(c, offence, start, end, bandwidth_m, cell_m, hrs, top)
    return {**hourly, "kde": {"bandwidth_m": bandwidth_m, "cell_m": cell_m, "hours": hrs, "kernel": "quartic",
                              "crs": "EPSG:26917", "cells": cells}}


# ------------------------------------------------------------ map layers ----
@app.get("/layers/{name}")
def layers(name: Literal["towers", "sites", "roads", "gantries", "occurrences", "places"], bbox: str | None = None,
           limit: int = Query(5000, le=50000), display_radius_m: float | None = Query(None, gt=0, le=20000)):
    with engine().connect() as c:
        return Response(content=spatial.layer(c, name, _bbox(bbox), limit, display_radius_m), media_type="application/json")


@app.get("/tiles/roads/{z}/{x}/{y}.pbf")
def road_tiles(z: int, x: int, y: int):
    """Self-hosted Mapbox Vector Tiles of every ORN road segment (replaces the external raster basemap)."""
    if not (0 <= z <= 22 and 0 <= x < 2 ** z and 0 <= y < 2 ** z):
        raise HTTPException(404, "tile out of range")
    with engine().connect() as c:
        data = spatial.roads_mvt(c, z, x, y)
    return Response(content=data, media_type="application/vnd.mapbox-vector-tile",
                    headers={"Cache-Control": "public, max-age=86400"})


@app.get("/cad")
def cad(start: datetime = EPOCH, end: datetime = FAR, types: str | None = None, limit: int = Query(5000, le=50000),
        a: Analyst = Depends(current_analyst)):
    tl = [t.strip() for t in types.split(",")] if types else None
    with scoped(a) as c:
        body = spatial.cad_layer(c, start, end, tl, limit)
        audit(c, "CAD_VIEW", None, {"start": start, "end": end, "types": tl})
    return Response(content=body, media_type="application/json")


@app.get("/tracks/{ident}")
def tracks(ident: str, start: datetime = EPOCH, end: datetime = FAR, rings: bool = True, a: Analyst = Depends(current_analyst)):
    with scoped(a) as c:
        fc = spatial.track(c, ident, start, end, rings)
        audit(c, "TRACK_VIEW", ident, {"pings": len(fc["features"])})
    if not fc["features"]:
        raise HTTPException(404, "no pings for identifier in window within your authorizations")
    return fc


@app.get("/alpr/reads")
def alpr_reads(plate: str | None = None, start: datetime = EPOCH, end: datetime = FAR, limit: int = Query(5000, le=50000),
               a: Analyst = Depends(current_analyst)):
    with scoped(a) as c:
        rows = c.execute(text("""
          SELECT a.read_id::text, a.plate_number, a.read_utc, a.confidence_pct, g.gantry_id, g.highway_exit, g.direction,
                 ST_X(g.geom) AS lon, ST_Y(g.geom) AS lat
          FROM investigative_events.alpr_reads a JOIN gis_infrastructure.alpr_gantries g USING (gantry_id)
          WHERE (CAST(:p AS text) IS NULL OR a.plate_number = CAST(:p AS text)) AND a.read_utc >= :s AND a.read_utc < :e
          ORDER BY a.read_utc LIMIT :l"""), {"p": plate, "s": start, "e": end, "l": limit}).mappings().all()
        audit(c, "ALPR_VIEW", plate, {"rows": len(rows)})
    return {"results": rows}


# ------------------------------------------------------------ RTOC replay ---
@app.websocket("/ws/replay")
async def ws_replay(ws: WebSocket, start: datetime, end: datetime, speed: float = 600.0,
                    cdr: bool = True, alpr: bool = True, cad: bool = True, analyst: str | None = None):
    """Private replay of the events this analyst may see (pings, plate reads, CAD) for [start, end),
    published to a per-session Redis stream at `speed`x; a final {"type":"end"} closes it.
    DEV-ONLY: the identity rides in ?analyst= because browsers cannot set WebSocket headers."""
    try:
        a = resolve_analyst(analyst)
    except HTTPException:
        await ws.close(code=4401, reason="unknown or missing analyst identity")
        return
    await ws.accept()
    r = redis_client()
    stream = f"rtoc:replay:{uuid.uuid4()}"
    try:
        events = await asyncio.to_thread(replay.fetch_events, a, start, end, cdr, alpr, cad)
        await ws.send_json({"type": "start", "stream": stream, "events": len(events), "speed": speed})
        producer = asyncio.create_task(replay.publish(r, stream, events, speed))
        async for ev in replay.consume(r, stream):
            await ws.send_json(ev)
        await producer
    except WebSocketDisconnect:
        pass
    finally:
        await r.delete(stream)
        await r.aclose()
        try:
            await ws.close()
        except RuntimeError:
            pass


@app.websocket("/ws/rtoc")
async def ws_rtoc(ws: WebSocket, from_start: bool = False, analyst: str | None = None):
    """Tail the shared live RTOC stream (fed by scripts/replay_feed.py with supervisor scope), so it is
    restricted to supervisors."""
    try:
        a = resolve_analyst(analyst)
    except HTTPException:
        a = None
    if not a or a.role != "supervisor":
        await ws.close(code=4403, reason="supervisor role required")
        return
    await ws.accept()
    r = redis_client()
    last = "0-0" if from_start else "$"
    try:
        while True:
            resp = await r.xread({LIVE_STREAM: last}, count=500, block=1000)
            for _, entries in resp or []:
                for eid, fields in entries:
                    last = eid
                    await ws.send_text(fields["json"])
    except WebSocketDisconnect:
        pass
    finally:
        await r.aclose()
