"""Real-Time Operations Centre (RTOC) replay over Redis Streams.

Producer: reads CDR pings, ALPR reads and 911 CAD events (warrant-scoped) for a window, in time order, and XADDs them to a stream,
          pacing by `speed` (simulated seconds per wall-clock second). A final {"type":"end"}
          marker closes the replay.
Consumer: the WebSocket endpoints XREAD the stream and forward each event as JSON.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime

from sqlalchemy import text

from ..db import Analyst, audit, scoped

EVENTS_SQL = """
SELECT * FROM (
  SELECT 'CDR' AS type, p.ping_id::text AS id, p.ping_utc AS ts, p.msisdn, p.imei, p.event_type, p.tower_id,
         p.ta_inner_m, p.ta_outer_m, t.azimuth_deg, t.beamwidth_deg,
         ST_X(ST_Centroid(p.ta_ring_geom)) AS lon, ST_Y(ST_Centroid(p.ta_ring_geom)) AS lat,
         ST_X(t.site_geom) AS site_lon, ST_Y(t.site_geom) AS site_lat,
         NULL::text AS plate_number, NULL::text AS gantry_id, NULL::float AS confidence_pct
  FROM investigative_events.cdr_pings p JOIN gis_infrastructure.cell_towers t USING (tower_id)
  WHERE p.ping_utc >= :s AND p.ping_utc < :e AND :cdr
  UNION ALL
  SELECT 'ALPR', a.read_id::text, a.read_utc, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL,
         ST_X(g.geom), ST_Y(g.geom), NULL, NULL, a.plate_number, a.gantry_id, a.confidence_pct
  FROM investigative_events.alpr_reads a JOIN gis_infrastructure.alpr_gantries g USING (gantry_id)
  WHERE a.read_utc >= :s AND a.read_utc < :e AND :alpr
  UNION ALL
  SELECT 'CAD', c.cad_id, c.received_utc, NULL, NULL, c.event_type, NULL, NULL, NULL, NULL, NULL,
         ST_X(c.geom), ST_Y(c.geom), NULL, NULL, c.reported_plate, NULL, c.priority::float
  FROM investigative_events.cad_events c
  WHERE c.received_utc >= :s AND c.received_utc < :e AND :cad) ev
ORDER BY ts, id
LIMIT :lim
"""


def fetch_events(analyst: Analyst, start: datetime, end: datetime, cdr: bool = True, alpr: bool = True, cad: bool = True,
                 limit: int = 200_000) -> list[dict]:
    """Events visible to `analyst` (RLS-scoped). For CAD rows, `event_type` holds the call type and
    `confidence_pct` the priority."""
    with scoped(analyst) as c:
        rows = c.execute(text(EVENTS_SQL), {"s": start, "e": end, "cdr": cdr, "alpr": alpr, "cad": cad, "lim": limit}).mappings().all()
        audit(c, "RTOC_REPLAY", None, {"start": start, "end": end, "events": len(rows)})
    out = []
    for r in rows:
        d = {k: v for k, v in dict(r).items() if v is not None}
        d["ts"] = r["ts"].isoformat()
        out.append(d)
    return out


async def publish(redis, stream: str, events: list[dict], speed: float = 600.0, max_sleep: float = 2.0,
                  maxlen: int = 50_000) -> int:
    prev = None
    for ev in events:
        t = datetime.fromisoformat(ev["ts"])
        if prev is not None and speed > 0:
            await asyncio.sleep(min(max_sleep, max(0.0, (t - prev).total_seconds() / speed)))
        prev = t
        await redis.xadd(stream, {"json": json.dumps(ev)}, maxlen=maxlen, approximate=True)
    await redis.xadd(stream, {"json": json.dumps({"type": "end", "events": len(events)})}, maxlen=maxlen, approximate=True)
    return len(events)


async def consume(redis, stream: str, last_id: str = "0-0", block_ms: int = 1000):
    """Async generator of decoded events; stops after an 'end' marker."""
    while True:
        resp = await redis.xread({stream: last_id}, count=500, block=block_ms)
        for _, entries in resp or []:
            for eid, fields in entries:
                last_id = eid
                ev = json.loads(fields["json"])
                yield ev
                if ev.get("type") == "end":
                    return
