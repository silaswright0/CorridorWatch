"""911 CAD high-call areas and deployment windows (synthetic CAD; analyst-scoped, audited by the caller).

* Temporal: calls by local hour x ISO day of week.
* Micro-places: each call is snapped to its nearest ORN road segment (the street-segment unit of
  Weisburd's "law of crime concentration"); the "power few" are the segments with the most calls,
  with their cumulative share of calls (Lorenz curve, Gini).
* Deployment windows: for each municipality, the contiguous `window_h`-hour blocks of the 168-hour
  week (wrapping Sunday -> Monday) that capture the most calls; reported as share of calls vs share of time.
"""
from __future__ import annotations

from datetime import datetime

import numpy as np
from sqlalchemy import Connection, text

from ..db import LOCAL_TZ

DOW = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

CAD_FILTER = """received_utc >= :s AND received_utc < :e
  AND (CAST(:types AS text[]) IS NULL OR event_type = ANY(CAST(:types AS text[])))
  AND priority <= :maxp
  AND (CAST(:muni AS text) IS NULL OR municipality = CAST(:muni AS text))"""


def _params(start, end, types, max_priority, municipality):
    return {"s": start, "e": end, "types": types, "maxp": max_priority, "muni": municipality}


def hour_dow(conn: Connection, start: datetime, end: datetime, types: list[str] | None, max_priority: int,
             municipality: str | None) -> dict:
    rows = conn.execute(text(f"""
        SELECT extract(isodow FROM received_utc AT TIME ZONE '{LOCAL_TZ}')::int AS d,
               extract(hour FROM received_utc AT TIME ZONE '{LOCAL_TZ}')::int AS h, count(*) AS n
        FROM investigative_events.cad_events WHERE {CAD_FILTER} GROUP BY 1, 2"""),
                        _params(start, end, types, max_priority, municipality)).all()
    m = np.zeros((7, 24), int)
    for d, h, n in rows:
        m[d - 1, h] = n
    return {"dow_labels": DOW, "matrix": m.tolist(), "total": int(m.sum()),
            "by_hour": m.sum(axis=0).tolist(), "by_dow": m.sum(axis=1).tolist()}


def micro_places(conn: Connection, start, end, types, max_priority, municipality, top: int = 25,
                 unit: str = "segment", cell_m: float = 250) -> dict:
    """unit='segment': nearest ORN road segment; unit='grid': `cell_m` UTM grid cell."""
    if unit == "grid":
        rows = conn.execute(text(f"""
            WITH c AS (SELECT ST_Transform(geom, 26917) g, priority, municipality, event_type
                       FROM investigative_events.cad_events WHERE {CAD_FILTER}),
            k AS (SELECT floor(ST_X(g) / :c)::int i, floor(ST_Y(g) / :c)::int j, count(*) calls,
                         count(*) FILTER (WHERE priority <= 2) urgent, mode() WITHIN GROUP (ORDER BY municipality) municipality,
                         mode() WITHIN GROUP (ORDER BY event_type) top_type FROM c GROUP BY 1, 2)
            SELECT i || ':' || j AS seg_id, NULL AS street_name, NULL AS road_class, municipality, calls, urgent, top_type,
                   ST_X(ST_Transform(ST_SetSRID(ST_MakePoint((i + 0.5) * :c, (j + 0.5) * :c), 26917), 4326)) AS lon,
                   ST_Y(ST_Transform(ST_SetSRID(ST_MakePoint((i + 0.5) * :c, (j + 0.5) * :c), 26917), 4326)) AS lat,
                   ST_AsGeoJSON(ST_Transform(ST_MakeEnvelope(i * :c, j * :c, (i + 1) * :c, (j + 1) * :c, 26917), 4326), 5)::json AS geometry
            FROM k ORDER BY calls DESC, urgent DESC"""),
                            {**_params(start, end, types, max_priority, municipality), "c": cell_m}).mappings().all()
        return _concentration(rows, top, unit, cell_m)
    rows = conn.execute(text(f"""
        WITH c AS (SELECT cad_id, event_type, priority, municipality, geom FROM investigative_events.cad_events WHERE {CAD_FILTER})
        SELECT s.seg_id, s.street_name, s.road_class, c.municipality, count(*) AS calls,
               count(*) FILTER (WHERE c.priority <= 2) AS urgent,
               mode() WITHIN GROUP (ORDER BY c.event_type) AS top_type,
               ST_X(ST_Centroid(ST_Collect(c.geom))) AS lon, ST_Y(ST_Centroid(ST_Collect(c.geom))) AS lat,
               ST_AsGeoJSON(s.geom, 5)::json AS geometry
        FROM c CROSS JOIN LATERAL (
          SELECT seg_id, street_name, road_class, geom FROM gis_infrastructure.road_segments r
          ORDER BY r.geom <-> c.geom LIMIT 1) s
        GROUP BY s.seg_id, s.street_name, s.road_class, c.municipality, s.geom
        ORDER BY calls DESC, urgent DESC"""), _params(start, end, types, max_priority, municipality)).mappings().all()
    out = _concentration(rows, top, unit, None)
    with_mun = conn.execute(text("""SELECT count(*) FROM gis_infrastructure.road_segments
                                    WHERE CAST(:m AS text) IS NULL OR municipality ILIKE '%' || CAST(:m AS text) || '%'"""),
                            {"m": municipality}).scalar_one()
    out["segments_in_area"] = int(with_mun)
    return out


def _concentration(rows, top: int, unit: str, cell_m) -> dict:
    counts = np.array([r["calls"] for r in rows], float)
    total = counts.sum()
    out = {"unit": unit, "cell_m": cell_m, "places_with_calls": len(rows), "calls": int(total),
           "places": [dict(r) for r in rows[:top]]}
    if total:
        cum = np.cumsum(counts) / total
        n = len(counts)
        for pct in (1, 5, 10, 25):
            k = max(1, int(round(n * pct / 100)))
            out[f"top_{pct}pct_share"] = round(float(cum[k - 1]), 3)
        # 50 % of calls are on how many places?
        out["places_for_half"] = int(np.searchsorted(cum, 0.5) + 1)
        x = np.sort(counts)
        lor = np.cumsum(x) / total
        out["gini"] = round(float(1 - 2 * (lor.sum() - lor[-1] / 2) / n), 3)
        out["lorenz"] = [round(float(v), 4) for v in cum[:: max(1, n // 50)]]
    return out


def deployment_windows(matrix: np.ndarray, window_h: int = 4, top: int = 3) -> list[dict]:
    """Best non-overlapping `window_h`-hour blocks of the circular 168-hour week."""
    week = np.asarray(matrix, float).reshape(-1)            # index = dow*24 + hour, Monday 00:00 first
    total = week.sum()
    if not total:
        return []
    ext = np.r_[week, week[:window_h]]
    sums = np.array([ext[k:k + window_h].sum() for k in range(168)])
    used = np.zeros(168, bool)
    picks = []
    for k in np.argsort(-sums, kind="stable"):
        span = [(k + j) % 168 for j in range(window_h)]
        if used[span].any() or sums[k] == 0:
            continue
        used[span] = True
        d, h = divmod(int(k), 24)
        e = (k + window_h) % 168
        ed, eh = divmod(int(e), 24)
        picks.append({"start": f"{DOW[d]} {h:02d}:00", "end": f"{DOW[ed]} {eh:02d}:00", "calls": int(sums[k]),
                      "share_of_calls": round(float(sums[k] / total), 3), "share_of_time": round(window_h / 168, 3),
                      "lift": round(float(sums[k] / total) / (window_h / 168), 2)})
        if len(picks) == top:
            break
    return picks


def deployment(conn: Connection, start, end, types, max_priority, window_h: int = 4) -> list[dict]:
    munis = [r[0] for r in conn.execute(text(f"""
        SELECT municipality FROM investigative_events.cad_events WHERE {CAD_FILTER}
        GROUP BY 1 ORDER BY count(*) DESC"""), _params(start, end, types, max_priority, None)).all()]
    out = []
    for m in munis:
        hd = hour_dow(conn, start, end, types, max_priority, m)
        out.append({"municipality": m, "calls": hd["total"], "windows": deployment_windows(np.array(hd["matrix"]), window_h)})
    return out


def grid_hotspots(conn: Connection, start, end, types, max_priority, municipality, cell_m: float = 500, top: int = 30):
    rows = conn.execute(text(f"""
        WITH c AS (SELECT ST_Transform(geom, 26917) g, priority, municipality FROM investigative_events.cad_events WHERE {CAD_FILTER}),
        k AS (SELECT floor(ST_X(g) / :c)::int i, floor(ST_Y(g) / :c)::int j, count(*) AS calls,
                     count(*) FILTER (WHERE priority <= 2) AS urgent, mode() WITHIN GROUP (ORDER BY municipality) AS municipality
              FROM c GROUP BY 1, 2)
        SELECT i, j, calls, urgent, municipality,
               ST_X(ST_Transform(ST_SetSRID(ST_MakePoint((i + 0.5) * :c, (j + 0.5) * :c), 26917), 4326)) AS lon,
               ST_Y(ST_Transform(ST_SetSRID(ST_MakePoint((i + 0.5) * :c, (j + 0.5) * :c), 26917), 4326)) AS lat,
               ST_AsGeoJSON(ST_Transform(ST_MakeEnvelope(i * :c, j * :c, (i + 1) * :c, (j + 1) * :c, 26917), 4326), 5)::json AS geometry
        FROM k ORDER BY calls DESC, urgent DESC LIMIT :top"""),
                        {**_params(start, end, types, max_priority, municipality), "c": cell_m, "top": top}).mappings().all()
    return [dict(r) for r in rows]


def notable_calls(conn: Connection, start, end, limit: int = 15) -> list[dict]:
    rows = conn.execute(text("""
        SELECT cad_id, event_type, priority, received_utc, municipality, location_text, reported_plate, disposition
        FROM investigative_events.cad_events
        WHERE received_utc >= :s AND received_utc < :e
          AND (priority = 1 OR event_type = 'Hotel Complaint - HT Indicators' OR reported_plate IS NOT NULL)
        ORDER BY (reported_plate IS NOT NULL) DESC, priority, received_utc DESC LIMIT :l"""),
                        {"s": start, "e": end, "l": limit}).mappings().all()
    return [dict(r) for r in rows]
