"""Spatio-temporal analytics in PostGIS (EPSG:26917 for all metric work)."""
from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy import Connection, text

from ..db import LOCAL_TZ

# --------------------------------------------------------------- co-travel --
# Time is bucketed into windows of `w` minutes and each bucket is hash-joined with itself
# and its neighbours (±1), then the exact ±w filter and the TA-ring intersection are applied.
# That avoids a nested-loop range join over every pair of pings.
COTRAVEL_SQL = """
WITH p AS (
  SELECT p.imei, p.msisdn, p.ping_utc, p.tower_id, p.ta_ring_geom, t.place_code,
         floor(extract(epoch FROM p.ping_utc) / (:w * 60))::bigint AS bkt
  FROM investigative_events.cdr_pings p JOIN gis_infrastructure.cell_towers t USING (tower_id)
  WHERE p.ping_utc >= :s AND p.ping_utc < :e AND p.imei IS NOT NULL),
q AS (SELECT p.*, o AS off FROM p, generate_series(-1, 1) o),
hits AS (
  SELECT a.imei AS imei_a, b.imei AS imei_b, a.msisdn AS msisdn_a, b.msisdn AS msisdn_b,
         a.tower_id, a.place_code, a.ping_utc
  FROM p a JOIN q b ON b.bkt + b.off = a.bkt AND a.imei < b.imei
   AND b.ping_utc BETWEEN a.ping_utc - make_interval(mins => :w) AND a.ping_utc + make_interval(mins => :w)
   AND a.ta_ring_geom && b.ta_ring_geom AND ST_Intersects(a.ta_ring_geom, b.ta_ring_geom))
SELECT imei_a, imei_b, array_agg(DISTINCT msisdn_a) AS msisdns_a, array_agg(DISTINCT msisdn_b) AS msisdns_b,
       count(*) AS colocated_events, count(DISTINCT tower_id) AS distinct_towers,
       count(DISTINCT place_code) AS distinct_municipalities,
       array_agg(DISTINCT place_code) AS municipalities,
       count(DISTINCT (ping_utc AT TIME ZONE 'America/Toronto')::date) AS distinct_days,
       min(ping_utc) AS first_utc, max(ping_utc) AS last_utc
FROM hits GROUP BY imei_a, imei_b
HAVING count(DISTINCT tower_id) >= :mt AND count(DISTINCT place_code) >= :mp
   AND count(DISTINCT (ping_utc AT TIME ZONE 'America/Toronto')::date) >= :md
ORDER BY distinct_towers DESC, colocated_events DESC
LIMIT :lim
"""


def cotravelers(conn: Connection, start: datetime, end: datetime, window_min: int = 10, min_towers: int = 12,
                min_municipalities: int = 3, min_days: int = 2, limit: int = 200) -> list[dict]:
    rows = conn.execute(text(COTRAVEL_SQL), {"s": start, "e": end, "w": window_min, "mt": min_towers,
                                             "mp": min_municipalities, "md": min_days, "lim": limit}).mappings().all()
    return [dict(r) for r in rows]


# ------------------------------------------------------------ ALPR <-> CDR --
ALPR_SQL = """
WITH r AS (
  SELECT a.read_id, a.plate_number, a.read_utc, a.confidence_pct, g.gantry_id, g.highway_exit, g.direction,
         ST_Transform(g.geom, 26917) AS g_utm
  FROM investigative_events.alpr_reads a JOIN gis_infrastructure.alpr_gantries g USING (gantry_id)
  WHERE (a.plate_number = :plate OR (CAST(:fuzzy AS boolean) AND levenshtein(a.plate_number, :plate) <= 1))),
m AS (
  SELECT DISTINCT ON (r.read_id, p.imei) r.read_id, p.imei, p.msisdn, p.ping_id, p.ping_utc,
         abs(extract(epoch FROM p.ping_utc - r.read_utc)) AS dt_sec,
         ST_Distance(ST_Transform(p.ta_ring_geom, 26917), r.g_utm) AS dist_m
  FROM r JOIN investigative_events.cdr_pings p
    ON p.ping_utc BETWEEN r.read_utc - make_interval(mins => :mins) AND r.read_utc + make_interval(mins => :mins)
   AND ST_DWithin(ST_Transform(p.ta_ring_geom, 26917), r.g_utm, :m)
  ORDER BY r.read_id, p.imei, abs(extract(epoch FROM p.ping_utc - r.read_utc)))
SELECT m.imei, array_agg(DISTINCT m.msisdn) AS msisdns, count(DISTINCT m.read_id) AS reads_matched,
       (SELECT count(*) FROM r) AS total_reads,
       round(count(DISTINCT m.read_id)::numeric / nullif((SELECT count(*) FROM r), 0), 3) AS match_ratio,
       round(avg(m.dt_sec)::numeric, 1) AS mean_dt_sec, round(avg(m.dist_m)::numeric, 1) AS mean_ring_to_gantry_m,
       (array_agg(m.ping_id::text ORDER BY m.ping_utc))[1:10] AS sample_ping_ids
FROM m GROUP BY m.imei
ORDER BY reads_matched DESC, mean_dt_sec
LIMIT :lim
"""


def alpr_correlate(conn: Connection, plate: str, minutes: int = 5, km: float = 3.0, fuzzy: bool = False,
                   limit: int = 25) -> dict:
    plate = plate.upper().replace(" ", "").replace("-", "")
    reads = conn.execute(text("""
        SELECT a.read_id::text, a.plate_number, a.read_utc, a.confidence_pct, g.gantry_id, g.highway_exit, g.direction,
               ST_X(g.geom) AS lon, ST_Y(g.geom) AS lat
        FROM investigative_events.alpr_reads a JOIN gis_infrastructure.alpr_gantries g USING (gantry_id)
        WHERE a.plate_number = :p OR (CAST(:f AS boolean) AND levenshtein(a.plate_number, :p) <= 1) ORDER BY a.read_utc"""),
                         {"p": plate, "f": fuzzy}).mappings().all()
    devices = conn.execute(text(ALPR_SQL), {"plate": plate, "fuzzy": fuzzy, "mins": minutes, "m": km * 1000,
                                            "lim": limit}).mappings().all()
    return {"plate": plate, "fuzzy": fuzzy, "reads": [dict(r) for r in reads], "devices": [dict(d) for d in devices]}


# ---------------------------------------------------------- aoristic + KDE --
AORISTIC_CTE = """
occ AS (
  SELECT occ_id, offence_type, geom, start_window_utc AS s,
         greatest(end_window_utc, start_window_utc + interval '1 second') AS e
  FROM investigative_events.occurrences
  WHERE (CAST(:offence AS text) IS NULL OR offence_type = CAST(:offence AS text))
    AND start_window_utc < :t1 AND end_window_utc >= :t0),
slices AS (   -- each occurrence's probability mass spread uniformly over its window, per clock hour
  SELECT o.occ_id, o.geom, h AS hour_start,
         extract(epoch FROM least(o.e, h + interval '1 hour') - greatest(o.s, h)) / extract(epoch FROM o.e - o.s) AS w
  FROM occ o, generate_series(date_trunc('hour', o.s), o.e - interval '1 second', interval '1 hour') h)
"""


def aoristic_hourly(conn: Connection, offence: str | None, t0: datetime, t1: datetime) -> dict:
    sql = f"""WITH {AORISTIC_CTE}
      SELECT extract(hour FROM hour_start AT TIME ZONE '{LOCAL_TZ}')::int AS hour,
             extract(isodow FROM hour_start AT TIME ZONE '{LOCAL_TZ}')::int AS dow, sum(w) AS weight
      FROM slices GROUP BY 1, 2 ORDER BY 1, 2"""
    rows = conn.execute(text(sql), {"offence": offence, "t0": t0, "t1": t1}).all()
    hourly = [0.0] * 24
    matrix = [[0.0] * 24 for _ in range(7)]
    for h, dow, w in rows:
        hourly[h] += float(w)
        matrix[dow - 1][h] += float(w)
    n = conn.execute(text("""SELECT count(*) FROM investigative_events.occurrences
                             WHERE (CAST(:offence AS text) IS NULL OR offence_type = CAST(:offence AS text))
                               AND start_window_utc < :t1 AND end_window_utc >= :t0"""),
                     {"offence": offence, "t0": t0, "t1": t1}).scalar_one()
    return {"occurrences": n, "total_weight": round(sum(hourly), 6), "hourly": [round(x, 4) for x in hourly],
            "dow_hour": [[round(x, 4) for x in r] for r in matrix], "timezone": LOCAL_TZ}


def kde_hotspots(conn: Connection, offence: str | None, t0: datetime, t1: datetime, bandwidth_m: float = 750,
                 cell_m: float = 250, hours: list[int] | None = None, top: int = 25) -> list[dict]:
    """Quartic-kernel density on a UTM grid. Each occurrence contributes its aoristic weight that
    falls inside the selected local hours (all hours if none given)."""
    k = int(bandwidth_m // cell_m) + 1
    sql = f"""WITH {AORISTIC_CTE},
      pts AS (
        SELECT occ_id, ST_X(ST_Transform(geom, 26917)) AS x, ST_Y(ST_Transform(geom, 26917)) AS y, sum(w) AS w
        FROM slices
        WHERE CAST(:hours AS int[]) IS NULL
           OR extract(hour FROM hour_start AT TIME ZONE '{LOCAL_TZ}')::int = ANY(CAST(:hours AS int[]))
        GROUP BY occ_id, geom),
      cells AS (
        SELECT (floor(p.x / :c) + i) * :c + :c / 2 AS cx, (floor(p.y / :c) + j) * :c + :c / 2 AS cy, p.w, p.x, p.y
        FROM pts p, generate_series(-{k}, {k}) i, generate_series(-{k}, {k}) j),
      dens AS (
        SELECT cx, cy, sum(w * 3 / (pi() * :h ^ 2) * (1 - ((cx - x) ^ 2 + (cy - y) ^ 2) / :h ^ 2) ^ 2) AS density,
               count(*) AS contributing
        FROM cells WHERE (cx - x) ^ 2 + (cy - y) ^ 2 < :h ^ 2 GROUP BY cx, cy)
      SELECT cx, cy, density * 1e6 AS density_per_km2, contributing,
             ST_X(ST_Transform(ST_SetSRID(ST_MakePoint(cx, cy), 26917), 4326)) AS lon,
             ST_Y(ST_Transform(ST_SetSRID(ST_MakePoint(cx, cy), 26917), 4326)) AS lat
      FROM dens ORDER BY density DESC LIMIT :top"""
    rows = conn.execute(text(sql), {"offence": offence, "t0": t0, "t1": t1, "c": cell_m, "h": bandwidth_m,
                                    "hours": hours, "top": top}).mappings().all()
    return [dict(r) for r in rows]


# ----------------------------------------------------------------- layers ---
def feature_collection_text(conn: Connection, sql: str, params: dict, precision: int = 6) -> str:
    """Whole FeatureCollection assembled in PostGIS and returned as one JSON string, so large
    layers (18k real sector polygons) never get decoded into Python objects."""
    return conn.execute(text(f"""
        SELECT json_build_object('type', 'FeatureCollection', 'features', coalesce(json_agg(
                 json_build_object('type', 'Feature', 'geometry', ST_AsGeoJSON(t.geom, {int(precision)})::json,
                                   'properties', to_jsonb(t) - 'geom')), '[]'::json))::text
        FROM ({sql}) t"""), params).scalar_one()


def feature_collection(conn: Connection, sql: str, params: dict) -> dict:
    return json.loads(feature_collection_text(conn, sql, params))


BBOX = "ST_MakeEnvelope(:x0, :y0, :x1, :y1, 4326)"


def layer(conn: Connection, name: str, bbox: tuple[float, float, float, float] | None, limit: int,
          display_radius_m: float | None = None) -> str:
    """`display_radius_m` (towers only) caps the drawn wedge length for legibility; the true
    coverage radius stays in the max_radius_m property and in sector_geom used by the analytics."""
    p = dict(zip(("x0", "y0", "x1", "y1"), bbox or (-180, -90, 180, 90)), lim=limit, dr=display_radius_m)
    sqls = {
        "towers": f"""SELECT tower_id, site_id, carrier, technology, frequency_mhz, azimuth_deg, beamwidth_deg, max_radius_m,
                             place_code, source,
                             CASE WHEN CAST(:dr AS float8) IS NULL THEN sector_geom
                                  ELSE gis_infrastructure.fn_sector_wedge(site_geom, azimuth_deg, beamwidth_deg,
                                         LEAST(max_radius_m, CAST(:dr AS float8)), 8) END AS geom
                      FROM gis_infrastructure.cell_towers
                      WHERE sector_geom && {BBOX} LIMIT :lim""",
        "sites": f"""SELECT DISTINCT ON (site_id) site_id, carrier, place_code, site_geom AS geom
                     FROM gis_infrastructure.cell_towers WHERE site_geom && {BBOX} LIMIT :lim""",
        "roads": f"""SELECT road_id, road_name, highway_num, source, geom FROM gis_infrastructure.road_network
                     WHERE geom && {BBOX} LIMIT :lim""",
        "gantries": f"""SELECT gantry_id, highway_exit, highway_num, direction, geom FROM gis_infrastructure.alpr_gantries
                        WHERE geom && {BBOX} LIMIT :lim""",
        "occurrences": f"""SELECT occ_id, offence_type, premises_type, neighbourhood, start_window_utc, end_window_utc,
                                  window_hours, geom FROM investigative_events.occurrences WHERE geom && {BBOX} LIMIT :lim""",
        "places": "SELECT place_code, place_name, geom FROM gis_infrastructure.corridor_places LIMIT :lim",
    }
    return feature_collection_text(conn, sqls[name], p, precision=5)   # ~1 m, keeps the payload small


def track(conn: Connection, ident: str, start: datetime, end: datetime, rings: bool = True) -> dict:
    """Pings for an MSISDN or IMEI, with TA ring polygons (CellHawk-style) or tower sites."""
    geom = "p.ta_ring_geom" if rings else "t.site_geom"
    return feature_collection(conn, f"""
        SELECT p.ping_id, p.msisdn, p.imei, p.event_type, p.ping_utc, p.tower_id, p.ta_inner_m, p.ta_outer_m,
               t.azimuth_deg, t.place_code, ST_X(t.site_geom) AS site_lon, ST_Y(t.site_geom) AS site_lat, {geom} AS geom
        FROM investigative_events.cdr_pings p JOIN gis_infrastructure.cell_towers t USING (tower_id)
        WHERE (p.msisdn = :i OR p.imei = :i) AND p.ping_utc >= :s AND p.ping_utc < :e
        ORDER BY p.ping_utc""", {"i": ident, "s": start, "e": end})


# -------------------------------------------------------------------- CAD ---
CAD_CORRELATE_SQL = """
WITH p AS (SELECT ping_id, ping_utc, ta_ring_geom FROM investigative_events.cdr_pings WHERE msisdn = :i OR imei = :i)
SELECT c.cad_id, c.event_type, c.priority, c.received_utc, c.municipality, c.location_text, c.reported_plate,
       c.narrative, c.disposition, ST_X(c.geom) AS lon, ST_Y(c.geom) AS lat,
       count(*) AS supporting_pings,
       round(min(abs(extract(epoch FROM p.ping_utc - c.received_utc)))::numeric / 60, 1) AS nearest_ping_min,
       round(min(ST_Distance(ST_Transform(p.ta_ring_geom, 26917), ST_Transform(c.geom, 26917)))::numeric) AS ring_distance_m,
       CASE WHEN CAST(:plate AS text) IS NULL OR c.reported_plate IS NULL THEN false
            WHEN CAST(:plate AS text) LIKE c.reported_plate || '%' THEN true
            WHEN length(c.reported_plate) = length(CAST(:plate AS text))
                 AND levenshtein(c.reported_plate, CAST(:plate AS text)) <= 1 THEN true
            ELSE false END AS plate_match,
       (array_agg(p.ping_id::text ORDER BY p.ping_utc))[1:5] AS sample_ping_ids
FROM investigative_events.cad_events c
JOIN p ON p.ping_utc BETWEEN c.received_utc - make_interval(mins => :m) AND c.received_utc + make_interval(mins => :m)
      AND ST_DWithin(ST_Transform(p.ta_ring_geom, 26917), ST_Transform(c.geom, 26917), :d)
WHERE c.event_type = ANY(:types) OR CAST(:all_types AS boolean)
GROUP BY c.cad_id
ORDER BY plate_match DESC, ring_distance_m, nearest_ping_min
LIMIT :lim
"""
SUSPICIOUS_TYPES = ["Suspicious Vehicle", "Suspicious Person", "Hotel Complaint - HT Indicators"]


def cad_correlate(conn: Connection, ident: str, plate: str | None, minutes: int = 120, meters: float = 300,
                  all_types: bool = False, limit: int = 50) -> list[dict]:
    """CAD calls that the device's own (warrant-scoped) pings place it near: a ping's TA ring within
    `meters` of the call location, within +-`minutes` of the call. A caller-reported plate that matches
    `plate` (prefix or one OCR-style character) is flagged and ranked first."""
    rows = conn.execute(text(CAD_CORRELATE_SQL), {"i": ident, "plate": plate.upper() if plate else None, "m": minutes,
                                                  "d": meters, "types": SUSPICIOUS_TYPES, "all_types": all_types,
                                                  "lim": limit}).mappings().all()
    return [dict(r) for r in rows]


def cad_layer(conn: Connection, start, end, types: list[str] | None, limit: int) -> str:
    return feature_collection_text(conn, """
        SELECT cad_id, event_type, priority, received_utc, cleared_utc, disposition, municipality, location_text,
               reported_plate, geom
        FROM investigative_events.cad_events
        WHERE received_utc >= :s AND received_utc < :e AND (CAST(:t AS text[]) IS NULL OR event_type = ANY(CAST(:t AS text[])))
        ORDER BY received_utc LIMIT :lim""", {"s": start, "e": end, "t": types, "lim": limit}, precision=5)


def roads_mvt(conn: Connection, z: int, x: int, y: int) -> bytes:
    return bytes(conn.execute(text("SELECT gis_infrastructure.fn_roads_mvt(:z, :x, :y)"), {"z": z, "x": x, "y": y}).scalar_one() or b"")
