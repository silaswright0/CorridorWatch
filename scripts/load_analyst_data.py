#!/usr/bin/env python3
"""
Load the open data behind the crime-analyst statistics (migration 003). Run with `python -I` because it
reads downloaded files; run it after ingest_open_data.py (which rebuilds `occurrences`).

  --tps-csv FILE [FILE ...]   TPS MCI CSVs (fetch_open_data.py layout). Every file goes into
                              occurrence_history; rows already in `occurrences` also get division,
                              offence detail, neighbourhood id and local date/hour.
  --neighbourhoods GEOJSON    City of Toronto 158 neighbourhoods (Neighbourhoods - 4326.geojson)
  --census XLSX               Census 2021 neighbourhood profile, 158 model (nbhd_2021_census_profile_full_158model.xlsx)
  --orn-addresses CSV         ORN Composite house-number ranges by OBJECTID (fetch_open_data.py --only orn_addr)
  --collisions CSV            TPS Traffic Collisions open data
  --ksi CSV                   TPS Killed or Seriously Injured (TOTAL_KSI)
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent))
from corridor_common import DSN  # noqa: E402

HOOD_RE = re.compile(r"\((\d+)\)\s*$")


def hood_id(name: str | None) -> int | None:
    m = HOOD_RE.search(name or "")
    return int(m.group(1)) if m else None


def _int(v) -> int | None:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def _float(v) -> float | None:
    try:
        f = float(v)
        return f if f == f else None
    except (TypeError, ValueError):
        return None


def _yes(v) -> bool:
    return str(v or "").strip().upper() in ("YES", "Y", "TRUE", "1")


# ----------------------------------------------------------------- TPS MCI --
def load_tps(cur, paths: list[Path]) -> tuple[int, int]:
    cur.execute("""CREATE TEMP TABLE _mci (occ_id text, offence_type text, offence_detail text, premises_type text,
                   division text, hood smallint, occ_date date, occ_hour smallint, report_date date,
                   lon float8, lat float8) ON COMMIT DROP""")
    with cur.copy("COPY _mci FROM STDIN") as cp:
        for path in paths:
            with path.open(encoding="utf-8", newline="") as fh:
                for r in csv.DictReader(fh):
                    if not r.get("EVENT_UNIQUE_ID") or not r.get("OCC_DATE"):
                        continue
                    lon, lat = _float(r.get("LONG_WGS84")), _float(r.get("LAT_WGS84"))
                    if not lon or not lat:
                        lon = lat = None
                    cp.write_row((r["EVENT_UNIQUE_ID"], r.get("CSI_CATEGORY") or r.get("MCI_CATEGORY"), r.get("OFFENCE"),
                                  r.get("PREMISES_TYPE"), r.get("DIVISION") or None, hood_id(r.get("NEIGHBOURHOOD_158")),
                                  r["OCC_DATE"][:10], _int(r.get("OCC_HOUR")), (r.get("REPORT_DATE") or "")[:10] or None,
                                  lon, lat))
    # One EVENT_UNIQUE_ID can carry several offences; keep one row per event (as ingest_open_data does).
    cur.execute("""INSERT INTO investigative_events.occurrence_history AS h
                   SELECT DISTINCT ON (occ_id) occ_id, offence_type, offence_detail, premises_type, division, hood,
                          occ_date, occ_hour, report_date,
                          CASE WHEN lon IS NULL THEN NULL ELSE ST_SetSRID(ST_MakePoint(lon, lat), 4326) END
                   FROM _mci WHERE offence_type IS NOT NULL ORDER BY occ_id
                   ON CONFLICT (occ_id) DO UPDATE SET offence_type = EXCLUDED.offence_type,
                     offence_detail = EXCLUDED.offence_detail, premises_type = EXCLUDED.premises_type,
                     division = EXCLUDED.division, hood_158 = EXCLUDED.hood_158, occ_local_date = EXCLUDED.occ_local_date,
                     occ_local_hour = EXCLUDED.occ_local_hour, report_local_date = EXCLUDED.report_local_date,
                     geom = EXCLUDED.geom""")
    n_hist = cur.rowcount
    cur.execute("""UPDATE investigative_events.occurrences o
                   SET division = m.division, offence_detail = m.offence_detail, hood_158 = m.hood,
                       occ_local_date = m.occ_date, occ_local_hour = m.occ_hour
                   FROM (SELECT DISTINCT ON (occ_id) * FROM _mci ORDER BY occ_id) m WHERE m.occ_id = o.occ_id""")
    n_occ = cur.rowcount
    cur.execute("ANALYZE investigative_events.occurrence_history")
    return n_hist, n_occ


# ----------------------------------------------------------- neighbourhoods --
def load_neighbourhoods(cur, path: Path) -> int:
    data = json.loads(path.read_text(encoding="utf-8"))
    cur.execute("TRUNCATE gis_infrastructure.neighbourhoods")
    n = 0
    for f in data["features"]:
        p = {k.upper(): v for k, v in f["properties"].items()}
        hid = _int(p.get("AREA_SHORT_CODE") or p.get("AREA_S_CD") or p.get("HOOD_ID"))
        name = p.get("AREA_NAME") or p.get("AREA_DESC") or ""
        if hid is None or not f.get("geometry"):
            continue
        cur.execute("""INSERT INTO gis_infrastructure.neighbourhoods (hood_id, hood_name, area_km2, geom)
                       SELECT %s, %s, ST_Area(ST_Transform(g, 26917)) / 1e6, g
                       FROM (SELECT ST_Multi(ST_MakeValid(ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326)))::geometry(MultiPolygon, 4326) AS g) x
                       ON CONFLICT (hood_id) DO NOTHING""",
                    (hid, re.sub(r"\s*\(\d+\)\s*$", "", name), json.dumps(f["geometry"])))
        n += cur.rowcount
    cur.execute("ANALYZE gis_infrastructure.neighbourhoods")
    return n


# ------------------------------------------------------------------ census --
def load_census(cur, path: Path) -> int:
    """The City's 158-model profile: one row per characteristic, one column per neighbourhood.
    Row 'Neighbourhood Number' carries the hood ids for the columns."""
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = wb[wb.sheetnames[0]]
    rows = ws.iter_rows(values_only=True)
    header = next(rows)
    ids: list[int | None] | None = None
    buf = []
    for i, r in enumerate(rows, start=1):
        label = str(r[0] or "").strip()
        if ids is None and label.lower().startswith("neighbourhood number"):
            ids = [_int(v) for v in r[1:]]
            continue
        buf.append((i, label, r[1:]))
    if ids is None:
        raise SystemExit(f"no 'Neighbourhood Number' row in {path.name}; header={header[:4]}")
    cur.execute("TRUNCATE gis_infrastructure.census_2021_profile")
    with cur.copy("COPY gis_infrastructure.census_2021_profile FROM STDIN") as cp:
        n = 0
        for i, label, vals in buf:
            for hid, v in zip(ids, vals):
                if hid is None:
                    continue
                cp.write_row((hid, i, label, _float(v)))
                n += 1
    return n


# -------------------------------------------------------- ORN addresses -----
def load_orn_addresses(cur, path: Path) -> int:
    cols = ["seg_id", "dir_prefix", "type_prefix", "name_body", "type_suffix", "dir_suffix", "l_first_hn", "l_last_hn",
            "l_hn_struct", "l_municipality", "r_first_hn", "r_last_hn", "r_hn_struct", "r_municipality"]
    cur.execute(f"CREATE TEMP TABLE _addr ({', '.join(c + (' bigint' if c == 'seg_id' else ' integer' if c.endswith('_hn') else ' text') for c in cols)}) ON COMMIT DROP")
    src = ["OBJECTID", "DIRECTIONAL_PREFIX", "STREET_TYPE_PREFIX", "STREET_NAME_BODY", "STREET_TYPE_SUFFIX",
           "DIRECTIONAL_SUFFIX", "L_FIRST_HOUSE_NUMBER", "L_LAST_HOUSE_NUMBER", "L_HOUSE_NUMBER_STRUCTURE",
           "L_STANDARD_MUNICIPALITY", "R_FIRST_HOUSE_NUMBER", "R_LAST_HOUSE_NUMBER", "R_HOUSE_NUMBER_STRUCTURE",
           "R_STANDARD_MUNICIPALITY"]
    with cur.copy("COPY _addr FROM STDIN") as cp, path.open(encoding="utf-8", newline="") as fh:
        for r in csv.DictReader(fh):
            row = []
            for c, s in zip(cols, src):
                v = (r.get(s) or "").strip()
                if c == "seg_id":
                    row.append(int(v))
                elif c.endswith("_hn"):
                    n = _int(v)
                    row.append(n if n and n > 0 else None)
                else:
                    row.append(v or None)
            cp.write_row(row)
    cur.execute(f"""UPDATE gis_infrastructure.road_segments s SET {', '.join(f'{c} = a.{c}' for c in cols[1:])}
                    FROM _addr a WHERE a.seg_id = s.seg_id""")
    n = cur.rowcount
    cur.execute("ANALYZE gis_infrastructure.road_segments")
    return n


# ------------------------------------------------------------- traffic ------
def load_collisions(cur, path: Path) -> int:
    cur.execute("TRUNCATE investigative_events.traffic_collisions")
    dows = {d: i for i, d in enumerate(["MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY"], 1)}
    with cur.copy("""COPY investigative_events.traffic_collisions (event_id, occ_local_date, occ_local_hour, occ_dow, division,
                     hood_158, fatalities, injury, fail_to_remain, property_damage, automobile, motorcycle, passenger,
                     bicycle, pedestrian, geom) FROM STDIN""") as cp, path.open(encoding="utf-8", newline="") as fh:
        seen = set()
        n = 0
        for r in csv.DictReader(fh):
            eid = r.get("EVENT_UNIQUE_ID")
            if not eid or eid in seen or not r.get("OCC_DATE"):
                continue
            seen.add(eid)
            lon, lat = _float(r.get("LONG_WGS84")), _float(r.get("LAT_WGS84"))
            geom = f"SRID=4326;POINT({lon} {lat})" if lon and lat else None
            cp.write_row((eid, r["OCC_DATE"][:10], _int(r.get("OCC_HOUR")), dows.get(str(r.get("OCC_DOW", "")).upper()),
                          r.get("DIVISION") or None, _int(r.get("HOOD_158")), _int(r.get("FATALITIES")) or 0,
                          _yes(r.get("INJURY_COLLISIONS")), _yes(r.get("FTR_COLLISIONS")), _yes(r.get("PD_COLLISIONS")),
                          _yes(r.get("AUTOMOBILE")), _yes(r.get("MOTORCYCLE")), _yes(r.get("PASSENGER")),
                          _yes(r.get("BICYCLE")), _yes(r.get("PEDESTRIAN")), geom))
            n += 1
    cur.execute("ANALYZE investigative_events.traffic_collisions")
    return n


def load_ksi(cur, path: Path) -> int:
    cur.execute("TRUNCATE investigative_events.ksi_persons")
    with cur.copy("""COPY investigative_events.ksi_persons (object_id, accnum, occ_local_date, occ_time, street1, street2,
                     road_class, district, acclass, invtype, invage, injury, impactype, light, visibility, rdsfcond,
                     speeding, ag_driv, redlight, alcohol, hood_158, division, geom) FROM STDIN""") as cp, \
            path.open(encoding="utf-8", newline="") as fh:
        n = 0
        for r in csv.DictReader(fh):
            if not r.get("DATE"):
                continue
            lon, lat = _float(r.get("LONGITUDE")), _float(r.get("LATITUDE"))
            geom = f"SRID=4326;POINT({lon} {lat})" if lon and lat else None
            s = lambda k: (r.get(k) or "").strip() or None   # noqa: E731
            cp.write_row((_int(r["OBJECTID"]), s("ACCNUM"), r["DATE"][:10], _int(r.get("TIME")), s("STREET1"), s("STREET2"),
                          s("ROAD_CLASS"), s("DISTRICT"), s("ACCLASS"), s("INVTYPE"), s("INVAGE"), s("INJURY"),
                          s("IMPACTYPE"), s("LIGHT"), s("VISIBILITY"), s("RDSFCOND"), _yes(r.get("SPEEDING")),
                          _yes(r.get("AG_DRIV")), _yes(r.get("REDLIGHT")), _yes(r.get("ALCOHOL")), _int(r.get("HOOD_158")),
                          s("DIVISION"), geom))
            n += 1
    cur.execute("ANALYZE investigative_events.ksi_persons")
    return n


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dsn", default=DSN)
    ap.add_argument("--tps-csv", type=Path, nargs="+")
    ap.add_argument("--neighbourhoods", type=Path)
    ap.add_argument("--census", type=Path)
    ap.add_argument("--orn-addresses", type=Path)
    ap.add_argument("--collisions", type=Path)
    ap.add_argument("--ksi", type=Path)
    a = ap.parse_args()
    with psycopg.connect(a.dsn) as conn, conn.cursor() as cur:
        if a.tps_csv:
            h, o = load_tps(cur, a.tps_csv)
            print(f"  occurrence_history: {h} rows; occurrences enriched: {o}")
        if a.neighbourhoods:
            print(f"  neighbourhoods: {load_neighbourhoods(cur, a.neighbourhoods)}")
        if a.census:
            print(f"  census_2021_profile: {load_census(cur, a.census)} values")
        if a.orn_addresses:
            print(f"  road_segments with address fields: {load_orn_addresses(cur, a.orn_addresses)}")
        if a.collisions:
            print(f"  traffic_collisions: {load_collisions(cur, a.collisions)}")
        if a.ksi:
            print(f"  ksi_persons: {load_ksi(cur, a.ksi)}")
        conn.commit()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
