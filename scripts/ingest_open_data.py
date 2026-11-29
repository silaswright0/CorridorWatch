#!/usr/bin/env python3
"""
Load corridor infrastructure + occurrence data into PostGIS (EPSG:4326).

Real open-data inputs (each optional; pass a local file you downloaded):
  --ised-csv   ISED Spectrum Management System site/antenna extract (CSV). Column names
               vary by extract, so map them with --ised-map '{"tower_id":"...","lat":"...",...}'.
               Required keys: lat, lon, azimuth_deg. Optional: tower_id, site_id, carrier,
               beamwidth_deg, frequency_mhz, technology.
  --orn        Ontario Road Network (ORN) layer (GeoPackage / Shapefile / GeoJSON / FGDB).
               Segments whose --orn-field matches Hwy 401 / 403 / 6 are dissolved per highway.
  --orn-all    ORN Composite GeoJSON with every road class -> road_segments (vector-tile basemap, CAD placement).
  --tps-csv    TPS Public Safety Data Portal export (Auto Theft or Break and Enter, MCI layout:
               EVENT_UNIQUE_ID, OCC_DATE, OCC_HOUR, REPORT_DATE, REPORT_HOUR, PREMISES_TYPE,
               MCI_CATEGORY|OFFENCE, NEIGHBOURHOOD_158, LAT_WGS84, LONG_WGS84).

Any input not supplied is replaced by an offline FIXTURE (flagged source='FIXTURE'):
approximate highway centre-lines, synthetic 3-sector cell sites along the corridor,
and synthetic overnight auto-theft / B&E occurrences. ALPR gantries are always synthetic
(no public ALPR dataset exists).
"""
from __future__ import annotations

import argparse
import json
import math
import random
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import psycopg
from shapely import wkt as shp_wkt
from shapely.geometry import LineString, MultiLineString, Point
from shapely.ops import linemerge, transform

sys.path.insert(0, str(Path(__file__).resolve().parent))
from corridor_common import (CORRIDOR_BBOX, DIRS, DSN, FIXTURE_ROADS, GANTRIES, PLACES,  # noqa: E402
                             TO_UTM, TO_WGS, sid)

TZ = ZoneInfo("America/Toronto")
utm = lambda g: transform(TO_UTM.transform, g)      # noqa: E731
wgs = lambda g: transform(TO_WGS.transform, g)      # noqa: E731


# ------------------------------------------------------------------- roads --
def roads_fixture() -> list[dict]:
    out = []
    for hwy, (name, pts) in FIXTURE_ROADS.items():
        line_utm = utm(LineString(pts)).segmentize(250.0)          # densify to <=250 m vertices
        out.append({"road_name": name, "highway_num": hwy, "source": "FIXTURE",
                    "geom": MultiLineString([wgs(line_utm)])})
    return out


# Routed extent of each highway inside the corridor: (start lon/lat, end lon/lat), west->east / south->north.
ORN_ROUTE_ENDS = {
    "401": ((-83.06, 42.25), (-79.14, 43.80)),     # Windsor terminus -> east Toronto
    "403": ((-80.70, 43.12), (-79.63, 43.63)),     # Woodstock (401 jct) -> Mississauga (401/410 jct)
    "6": ((-80.178, 43.451), (-80.27, 43.53)),     # Hanlon Expressway: 401 jct -> Guelph
}
# Longest straight gap that may be bridged per highway: 401 is co-signed Hwy 6 for ~3 km near Guelph;
# 403 is co-signed QEW (different ROUTE_NUMBER) for ~22 km between Burlington and Oakville.
ORN_MAX_BRIDGE_M = {"401": 6000, "403": 25000, "6": 3000}


def roads_orn(path: Path, field: str | None) -> list[dict]:
    """ORN Composite segments -> one continuous routed centre-line per highway.

    ORN carries each carriageway, ramp and interchange piece as a separate segment, so the
    segments are turned into a graph (vertices snapped to ~1 m) and a shortest path is taken
    between the configured ends. Gaps where a highway is co-signed under another ROUTE_NUMBER
    are bridged with straight links (limits in ORN_MAX_BRIDGE_M) and reported."""
    import geopandas as gpd
    import networkx as nx
    gdf = gpd.read_file(path).to_crs(4326)
    route_col = field or "ROUTE_NUMBER"
    out = []
    for hwy, (a, b) in ORN_ROUTE_ENDS.items():
        sub = gdf[gdf[route_col].astype(str).str.strip() == hwy]
        # Only segments near the routed extent (Hwy 6 alone spans most of southern Ontario).
        env = LineString([a, b]).envelope.buffer(0.12)
        sub = sub[sub.geometry.intersects(env)]
        if sub.empty:
            print(f"  ORN: no segments for highway {hwy}")
            continue
        g = nx.Graph()
        key = lambda xy: (round(xy[0]), round(xy[1]))         # noqa: E731  (UTM metres -> 1 m snap)
        for geom in sub.geometry.explode(index_parts=False):
            pts = [TO_UTM.transform(x, y) for x, y in geom.coords]
            for p, q in zip(pts, pts[1:]):
                g.add_edge(key(p), key(q), w=math.dist(p, q), real=True)
        comps = sorted(nx.connected_components(g), key=len, reverse=True)
        bridges = 0
        while len(comps) > 1:                                  # bridge nearest components (gap closing)
            main = np.array(list(comps[0]), dtype=float)
            best = None
            for c in comps[1:]:
                arr = np.array(list(c), dtype=float)
                step = max(1, len(arr) // 400)
                sub_arr = arr[::step]
                d = np.hypot(main[:, None, 0] - sub_arr[None, :, 0], main[:, None, 1] - sub_arr[None, :, 1])
                i, j = np.unravel_index(np.argmin(d), d.shape)
                if best is None or d[i, j] < best[0]:
                    best = (d[i, j], tuple(main[i]), tuple(sub_arr[j]))
            if best[0] > ORN_MAX_BRIDGE_M[hwy]:
                break
            g.add_edge(best[1], best[2], w=best[0], real=False)
            bridges += 1
            comps = sorted(nx.connected_components(g), key=len, reverse=True)
        nodes = np.array(list(g.nodes), dtype=float)

        def nearest(lonlat):
            x, y = TO_UTM.transform(*lonlat)
            return tuple(nodes[np.argmin(np.hypot(nodes[:, 0] - x, nodes[:, 1] - y))])
        path_nodes = nx.shortest_path(g, nearest(a), nearest(b), weight="w")
        line_utm = LineString(path_nodes)
        gap_m = sum(g[u][v]["w"] for u, v in zip(path_nodes, path_nodes[1:]) if not g[u][v]["real"])
        print(f"  ORN {hwy}: {len(sub)} segments -> routed {line_utm.length / 1000:.1f} km "
              f"({bridges} gap bridges, {gap_m / 1000:.1f} km bridged on route)")
        out.append({"road_name": sub.iloc[0].get("FULL_STREET_NAME") or f"Highway {hwy}", "highway_num": hwy,
                    "source": "ORN", "geom": MultiLineString([wgs(line_utm.simplify(2.0))])})
    return out


def load_road_segments(cur, path: Path) -> int:
    """Every ORN Composite segment (all road classes) -> gis_infrastructure.road_segments."""
    data = json.loads(path.read_text(encoding="utf-8"))
    cur.execute("""CREATE TEMP TABLE _seg (seg_id bigint, street_name text, road_class text, route_number text,
                   speed_limit smallint, lanes smallint, municipality text, jurisdiction text, gj text) ON COMMIT DROP""")
    with cur.copy("COPY _seg FROM STDIN") as cp:
        for f in data["features"]:
            if not f.get("geometry"):
                continue
            p = f["properties"]
            num = lambda v: int(v) if isinstance(v, (int, float)) and v > 0 else None   # noqa: E731
            cp.write_row((p["OBJECTID"], p.get("FULL_STREET_NAME"), p.get("ROAD_CLASS") or None, p.get("ROUTE_NUMBER") or None,
                          num(p.get("SPEED_LIMIT")), num(p.get("NUMBER_OF_LANES")), p.get("L_STANDARD_MUNICIPALITY"),
                          p.get("JURISDICTION"), json.dumps(f["geometry"])))
    cur.execute("TRUNCATE gis_infrastructure.road_segments")
    cur.execute("""INSERT INTO gis_infrastructure.road_segments
                   SELECT DISTINCT ON (seg_id) seg_id, street_name, road_class, route_number, speed_limit, lanes,
                          municipality, jurisdiction, g, ST_Transform(g, 3857)
                   FROM (SELECT *, ST_Multi(ST_SetSRID(ST_GeomFromGeoJSON(gj), 4326))::geometry(MultiLineString, 4326) AS g
                         FROM _seg) s
                   WHERE NOT ST_IsEmpty(g)""")
    n = cur.rowcount
    cur.execute("ANALYZE gis_infrastructure.road_segments")
    return n


# ------------------------------------------------------------------ towers --
def towers_fixture(roads: list[dict], rng: random.Random) -> list[dict]:
    """3-sector sites every ~3 km along each highway + 2 km urban grids round each municipality."""
    sites = []
    for r in roads:
        line = utm(max(r["geom"].geoms, key=lambda g: g.length))
        d, k = 0.0, 0
        while d < line.length:
            p, q = line.interpolate(d), line.interpolate(min(d + 50, line.length))
            bearing = math.degrees(math.atan2(q.x - p.x, q.y - p.y)) % 360
            side = 1 if k % 2 == 0 else -1
            off = rng.uniform(200, 1200) * side
            nx, ny = math.cos(math.radians(bearing)), -math.sin(math.radians(bearing))   # perpendicular
            sites.append(("HWY", r["highway_num"], p.x + nx * off, p.y + ny * off, bearing, 6000.0))
            d += rng.uniform(2600, 3400)
            k += 1
    for code, (_, lon, lat) in PLACES.items():
        cx, cy = TO_UTM.transform(lon, lat)
        span = 7000 if code in ("TOR", "MIS") else 4000
        for gx in np.arange(-span, span + 1, 2000):
            for gy in np.arange(-span, span + 1, 2000):
                if gx * gx + gy * gy <= span * span:
                    sites.append(("URB", code, cx + gx + rng.uniform(-300, 300), cy + gy + rng.uniform(-300, 300),
                                  rng.uniform(0, 120), 3500.0))
    rows = []
    carriers = ["FIXTURE-CARRIER-A", "FIXTURE-CARRIER-B", "FIXTURE-CARRIER-C"]
    for i, (kind, area, x, y, base_az, radius) in enumerate(sites):
        lon, lat = TO_WGS.transform(x, y)
        carrier = carriers[i % 3]
        for s, rot in enumerate((0, 120, 240)):
            rows.append({"tower_id": f"FX-{area}-{i:04d}-{s + 1}", "site_id": f"FX-{area}-{i:04d}", "carrier": carrier,
                         "technology": "LTE", "frequency_mhz": rng.choice([700.0, 850.0, 1900.0, 2100.0]),
                         "azimuth_deg": round((base_az + rot) % 360, 1), "beamwidth_deg": rng.choice([65.0, 65.0, 90.0]),
                         "max_radius_m": radius, "source": "FIXTURE", "lon": lon, "lat": lat})
    return rows


CARRIERS = {"Bell Mobility": "BELL", "Rogers Communications": "ROGERS", "FIDO SOLUTIONS": "ROGERS",
            "Vid": "VIDEOTRON", "TELUS": "TELUS"}            # Vidéotron also operates Freedom Mobile's network


def _radius_for(freq_mhz: float) -> float:
    """Nominal macro-cell coverage radius by band (no clutter model available in the extract)."""
    if freq_mhz < 1000:
        return 7000.0
    if freq_mhz < 2300:
        return 4500.0
    if freq_mhz < 3000:
        return 3000.0
    return 1500.0


def towers_ised_official(path: Path, roads: list[dict], max_km: float = 10.0) -> list[dict]:
    """Official ISED 'Terrestrial Spectrum Licence Site Data Extract' (Site_Data_Extract_FX.csv).

    Keeps Ontario LTE / 5G sectors of the national cellular carriers inside the corridor box and
    within `max_km` of a loaded highway or municipal anchor, then collapses band-level records to
    one sector per (carrier, site, azimuth): lowest frequency (largest footprint), median beamwidth.
    Licensee contact columns (names, emails, phones) are never read."""
    import pandas as pd
    from shapely import STRtree
    from shapely.geometry import Point as P
    cols = {"licensee_name", "technology", "province_code", "latitude", "longitude", "tx_frequency",
            "tx_ant_horiz_beamwidth", "tx_ant_azimuth", "location"}
    lo0, la0, lo1, la1 = CORRIDOR_BBOX
    keep = []
    for ch in pd.read_csv(path, usecols=lambda c: c.strip().rstrip("*") in cols, dtype=str, chunksize=400_000,
                          encoding="utf-8-sig", encoding_errors="replace"):
        ch.columns = [c.strip().rstrip("*") for c in ch.columns]
        ch = ch[(ch.province_code == "ON") & ch.technology.isin(["LTE", "5GNR", "5GDSS"])]
        ch = ch.assign(lat=pd.to_numeric(ch.latitude, errors="coerce"), lon=pd.to_numeric(ch.longitude, errors="coerce"),
                       az=pd.to_numeric(ch.tx_ant_azimuth, errors="coerce"), bw=pd.to_numeric(ch.tx_ant_horiz_beamwidth, errors="coerce"),
                       f=pd.to_numeric(ch.tx_frequency, errors="coerce"))
        ch = ch[ch.lon.between(lo0, lo1) & ch.lat.between(la0, la1) & ch.az.notna() & ch.f.notna()]
        ch["carrier"] = ch.licensee_name.map(lambda n: next((v for k, v in CARRIERS.items() if str(n).startswith(k)), None))
        keep.append(ch[ch.carrier.notna()])
    df = pd.concat(keep)
    df["bw"] = df.bw.where((df.bw > 0) & (df.bw < 360), 360.0)
    df["az"] = df.az % 360
    agg = (df.groupby(["carrier", "lat", "lon", "az"], as_index=False)
             .agg(f=("f", "min"), bw=("bw", "median"), tech=("technology", lambda s: "/".join(sorted(set(s)))),
                  location=("location", "first")))
    # Proximity filter: near a highway or a municipal anchor (UTM metres).
    anchors = [utm(max(r["geom"].geoms, key=lambda g: g.length)).buffer(max_km * 1000) for r in roads]
    anchors += [P(*TO_UTM.transform(lon, lat)).buffer(max_km * 800) for _, lon, lat in PLACES.values()]
    tree = STRtree(anchors)
    xs, ys = TO_UTM.transform(agg.lon.values, agg.lat.values)
    near = np.array([len(tree.query(P(x, y), predicate="intersects")) > 0 for x, y in zip(xs, ys)])
    agg = agg[near].reset_index(drop=True)
    rows = []
    for r in agg.itertuples():
        site = f"{r.lat:.5f}_{r.lon:.5f}"
        rows.append({"tower_id": f"{r.carrier}-{site}-{int(round(r.az)):03d}", "site_id": f"{r.carrier}-{site}",
                     "carrier": r.carrier, "technology": r.tech[:12], "frequency_mhz": float(r.f),
                     "azimuth_deg": float(r.az), "beamwidth_deg": float(r.bw), "max_radius_m": _radius_for(r.f),
                     "source": "ISED_SMS", "lon": float(r.lon), "lat": float(r.lat)})
    rows = list({r["tower_id"]: r for r in rows}.values())
    print(f"  ISED: {len(df)} band records -> {len(rows)} sectors within {max_km} km of the corridor "
          f"({len({r['site_id'] for r in rows})} sites)")
    return rows


def towers_ised(path: Path, colmap: dict, roads: list[dict] | None = None) -> list[dict]:
    import pandas as pd
    with path.open(encoding="utf-8-sig", errors="replace") as fh:
        if "licensee_name" in fh.readline() and not colmap:
            return towers_ised_official(path, roads or [])
    df = pd.read_csv(path, dtype=str, encoding_errors="replace")
    need = {"lat", "lon", "azimuth_deg"}
    if not need <= set(colmap):
        raise SystemExit(f"--ised-map must map at least {sorted(need)}; CSV columns: {list(df.columns)[:40]}")
    g = lambda k: df[colmap[k]] if k in colmap else None   # noqa: E731
    out = pd.DataFrame({"lat": pd.to_numeric(g("lat"), errors="coerce"), "lon": pd.to_numeric(g("lon"), errors="coerce"),
                        "azimuth_deg": pd.to_numeric(g("azimuth_deg"), errors="coerce")})
    out["beamwidth_deg"] = pd.to_numeric(g("beamwidth_deg"), errors="coerce") if "beamwidth_deg" in colmap else 65.0
    out["beamwidth_deg"] = out["beamwidth_deg"].fillna(65.0).clip(1, 360)
    out["frequency_mhz"] = pd.to_numeric(g("frequency_mhz"), errors="coerce") if "frequency_mhz" in colmap else None
    out["carrier"] = g("carrier") if "carrier" in colmap else None
    out["technology"] = g("technology") if "technology" in colmap else "LTE"
    out["site_id"] = g("site_id") if "site_id" in colmap else None
    out["tower_id"] = g("tower_id") if "tower_id" in colmap else None
    lo0, la0, lo1, la1 = CORRIDOR_BBOX
    out = out.dropna(subset=["lat", "lon", "azimuth_deg"])
    out = out[(out.lon.between(lo0, lo1)) & (out.lat.between(la0, la1))].copy()
    out["azimuth_deg"] = out["azimuth_deg"] % 360
    out["tower_id"] = [t if isinstance(t, str) and t else f"ISED-{i}" for i, t in enumerate(out["tower_id"])]
    out = out.drop_duplicates(subset=["tower_id"])
    out["max_radius_m"] = 5000.0
    out["source"] = "ISED_SMS"
    return out.to_dict("records")


# ------------------------------------------------------------- occurrences --
def occurrences_fixture(rng: random.Random, n: int = 1500) -> list[dict]:
    hotspots = [  # (name, lon, lat, sigma_m, weight)
        ("Etobicoke - Hwy 401/427", -79.585, 43.700, 900, 0.18), ("Yorkdale - Hwy 401/400", -79.455, 43.725, 700, 0.16),
        ("Bayview Village", -79.385, 43.768, 800, 0.10), ("Malvern", -79.222, 43.805, 900, 0.10),
        ("Mississauga Heartland", -79.695, 43.610, 900, 0.12), ("Pearson Airport Area", -79.620, 43.685, 1000, 0.09),
    ]
    rows = []
    window_end = datetime(2026, 10, 19, tzinfo=TZ)
    for i in range(n):
        if rng.random() < 0.75:
            name, lon, lat, sig, _ = rng.choices(hotspots, [h[4] for h in hotspots])[0]
            x, y = TO_UTM.transform(lon, lat)
            x, y = x + rng.gauss(0, sig), y + rng.gauss(0, sig)
            lon, lat = TO_WGS.transform(x, y)
            hood = name
        else:
            lon, lat, hood = rng.uniform(-79.62, -79.15), rng.uniform(43.60, 43.84), "Other"
        auto = rng.random() < 0.6
        day = window_end - timedelta(days=rng.randint(0, 89))
        if auto:   # parked in the evening, discovered missing next morning
            start = day.replace(hour=rng.choice([18, 19, 20, 21, 22, 23]), minute=rng.randint(0, 59))
            end = start + timedelta(hours=rng.uniform(5, 14))
            otype, prem = "Auto Theft", rng.choice(["House", "Apartment", "Outside", "Commercial"])
        else:
            start = day.replace(hour=rng.randint(0, 23), minute=rng.randint(0, 59))
            end = start + timedelta(hours=rng.choice([rng.uniform(0.5, 4), rng.uniform(6, 12), rng.uniform(24, 96)]))
            otype, prem = "Break and Enter", rng.choice(["House", "Apartment", "Commercial", "Other"])
        rows.append({"occ_id": f"FX-{'AT' if auto else 'BE'}-{i:05d}", "offence_type": otype, "premises_type": prem,
                     "neighbourhood": hood, "source": "FIXTURE", "start": start.astimezone(timezone.utc),
                     "end": end.astimezone(timezone.utc), "lon": lon, "lat": lat})
    return rows


def occurrences_tps(path: Path) -> list[dict]:
    import pandas as pd
    df = pd.read_csv(path, dtype=str)
    cols = {c.upper(): c for c in df.columns}

    def col(*names):
        for n in names:
            if n in cols:
                return df[cols[n]]
        return None

    def stamp(d, h):
        base = pd.to_datetime(d, errors="coerce", utc=False).dt.tz_localize(None)
        hrs = pd.to_numeric(h, errors="coerce").fillna(0) if h is not None else 0
        return (base.dt.normalize() + pd.to_timedelta(hrs, unit="h")).dt.tz_localize(TZ, ambiguous="NaT", nonexistent="NaT")

    start = stamp(col("OCC_DATE"), col("OCC_HOUR"))
    end = stamp(col("REPORT_DATE"), col("REPORT_HOUR"))
    out = pd.DataFrame({
        "occ_id": col("EVENT_UNIQUE_ID", "OBJECTID"), "offence_type": col("CSI_CATEGORY", "MCI_CATEGORY", "OFFENCE"),
        "premises_type": col("PREMISES_TYPE"), "neighbourhood": col("NEIGHBOURHOOD_158", "NEIGHBOURHOOD_140"),
        "lon": pd.to_numeric(col("LONG_WGS84", "X"), errors="coerce"), "lat": pd.to_numeric(col("LAT_WGS84", "Y"), errors="coerce"),
        "start": start, "end": end})
    out = out.dropna(subset=["lon", "lat", "start", "end"])
    out = out[(out.lon != 0) & (out.lat != 0)]
    out["end"] = out[["start", "end"]].max(axis=1)
    out["end"] = out[["end"]].assign(cap=out["start"] + pd.Timedelta(hours=72)).min(axis=1)   # cap window at 72 h
    out = out.drop_duplicates(subset=["occ_id"])
    out["source"] = "TPS_OPEN_DATA"
    return out.to_dict("records")


# -------------------------------------------------------------------- load --
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dsn", default=DSN)
    ap.add_argument("--seed", type=int, default=401)
    ap.add_argument("--ised-csv", type=Path)
    ap.add_argument("--ised-map", type=json.loads, default={})
    ap.add_argument("--orn", type=Path)
    ap.add_argument("--orn-field")
    ap.add_argument("--orn-all", type=Path, help="ORN Composite GeoJSON with every road class (road_segments)")
    ap.add_argument("--tps-csv", type=Path)
    args = ap.parse_args()
    rng = random.Random(args.seed)

    roads = roads_orn(args.orn, args.orn_field) if args.orn else roads_fixture()
    towers = towers_ised(args.ised_csv, args.ised_map, roads) if args.ised_csv else towers_fixture(roads, rng)
    occs = occurrences_tps(args.tps_csv) if args.tps_csv else occurrences_fixture(rng)

    with psycopg.connect(args.dsn) as conn, conn.cursor() as cur:
        cur.execute("""TRUNCATE investigative_events.cdr_pings, investigative_events.alpr_reads,
                       investigative_events.cad_events,
                       investigative_events.occurrences, gis_infrastructure.alpr_gantries,
                       gis_infrastructure.cell_towers, gis_infrastructure.road_network,
                       gis_infrastructure.corridor_places RESTART IDENTITY""")
        if args.orn_all:
            print(f"  road_segments: {load_road_segments(cur, args.orn_all)} ORN segments (all classes)")
        for code, (name, lon, lat) in PLACES.items():
            cur.execute("INSERT INTO gis_infrastructure.corridor_places VALUES (%s,%s,ST_SetSRID(ST_MakePoint(%s,%s),4326))",
                        (code, name, lon, lat))
        for r in roads:
            cur.execute("""INSERT INTO gis_infrastructure.road_network (road_name, highway_num, source, geom)
                           VALUES (%s,%s,%s,ST_GeomFromText(%s,4326))""",
                        (r["road_name"], r["highway_num"], r["source"], r["geom"].wkt))
        with cur.copy("""COPY gis_infrastructure.cell_towers (tower_id, site_id, carrier, technology, frequency_mhz,
                         azimuth_deg, beamwidth_deg, max_radius_m, source, site_geom) FROM STDIN""") as cp:
            for t in towers:
                cp.write_row((t["tower_id"], t.get("site_id"), t.get("carrier"), t.get("technology"), t.get("frequency_mhz"),
                              t["azimuth_deg"], t["beamwidth_deg"], t["max_radius_m"], t["source"],
                              f"SRID=4326;POINT({t['lon']} {t['lat']})"))
        # Gantries: project each interchange onto its highway, one gantry per direction.
        cur.execute("SELECT highway_num, ST_AsText(ST_LineMerge(geom)) FROM gis_infrastructure.road_network")
        lines = {h: utm(shp_wkt.loads(w)) for h, w in cur.fetchall()}
        n_g = 0
        for hwy, label, lon, lat in GANTRIES:
            if hwy not in lines:
                continue
            line = lines[hwy] if isinstance(lines[hwy], LineString) else max(lines[hwy].geoms, key=lambda g: g.length)
            ch = line.project(Point(TO_UTM.transform(lon, lat)))
            p = wgs(line.interpolate(ch))
            for d in DIRS[hwy]:
                n_g += 1
                cur.execute("""INSERT INTO gis_infrastructure.alpr_gantries VALUES
                               (%s,%s,%s,%s,%s,ST_SetSRID(ST_MakePoint(%s,%s),4326))""",
                            (f"G{hwy}-{n_g:03d}-{d}", label, hwy, d, round(ch, 1), p.x, p.y))
        with cur.copy("""COPY investigative_events.occurrences (occ_id, offence_type, premises_type, neighbourhood, source,
                         start_window_utc, end_window_utc, geom) FROM STDIN""") as cp:
            for o in occs:
                cp.write_row((o["occ_id"], o["offence_type"], o.get("premises_type"), o.get("neighbourhood"), o["source"],
                              o["start"], o["end"], f"SRID=4326;POINT({o['lon']} {o['lat']})"))
        cur.execute("""UPDATE gis_infrastructure.cell_towers c SET place_code =
                       (SELECT place_code FROM gis_infrastructure.corridor_places p ORDER BY p.geom <-> c.site_geom LIMIT 1)""")
        cur.execute("ANALYZE gis_infrastructure.cell_towers; ANALYZE gis_infrastructure.road_network;")
        for t in ("gis_infrastructure.road_network", "gis_infrastructure.cell_towers",
                  "gis_infrastructure.alpr_gantries", "investigative_events.occurrences"):
            cur.execute(f"SELECT count(*), string_agg(DISTINCT source, ',') FROM {t}" if "gantries" not in t
                        else f"SELECT count(*), 'SYNTHETIC' FROM {t}")
            n, src = cur.fetchone()
            print(f"  {n:>6}  {t:38} source={src}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
