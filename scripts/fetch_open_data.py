#!/usr/bin/env python3
"""
Download the real open datasets used by ingest_open_data.py into data/open_data/<source>/.

  ised/  Terrestrial Spectrum Licence Site Data Extract (ISED SMS), official monthly zip
  orn/   Ontario Road Network (ORN) Composite: Hwy 401 / 403 / 6 segments, plus every road class in the corridor
  tps/   Toronto Police Service Major Crime Indicators: Auto Theft + Break and Enter (ArcGIS query -> CSV)
  census/   City of Toronto Census 2021 neighbourhood profiles (158 model) + neighbourhood boundaries
  orn/orn_address_ranges_corridor.csv   ORN house-number ranges + street-name parts (no geometry; joins on OBJECTID)
  traffic/  TPS Traffic Collisions open data + TPS Killed or Seriously Injured (KSI)

Each file gets a .sha256 sidecar and an entry in data/open_data/SOURCES.json (URL, retrieved_at, bytes, sha256).
Licences: Open Government Licence - Canada (ISED), Open Government Licence - Ontario (ORN), TPS Open Data Licence.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import time
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "data" / "open_data"
UA = {"User-Agent": "CorridorWatch-open-data-fetch/1.0"}

ISED_URL = "https://www.ic.gc.ca/engineering/SMS_TAFL_Files/Site_Data_Extract_FX.zip"
ORN_URL = ("https://services1.arcgis.com/TJH5KDher0W13Kgo/arcgis/rest/services/"
           "Ontario_Road_Network_Composite_Service_GeoHub_View_EN/FeatureServer/5/query")
TPS_URL = "https://services.arcgis.com/S9th0jAJ7bqgIRjw/ArcGIS/rest/services/Major_Crime_Indicators_Open_Data/FeatureServer/0/query"
CORRIDOR_BBOX = "-83.25,41.95,-78.95,44.05"
TPS_SVC = "https://services.arcgis.com/S9th0jAJ7bqgIRjw/ArcGIS/rest/services"
COLLISIONS_URL = f"{TPS_SVC}/Traffic_Collisions_Open_Data/FeatureServer/0/query"
KSI_URL = f"{TPS_SVC}/TOTAL_KSI/FeatureServer/0/query"
CENSUS_URL = ("https://ckan0.cf.opendata.inter.prod-toronto.ca/dataset/6e19a90f-971c-46b3-852c-0c48c436d1fc/resource/"
              "19d4a806-7385-4889-acf2-256f1e079060/download/nbhd_2021_census_profile_full_158model.xlsx")
HOODS_URL = ("https://ckan0.cf.opendata.inter.prod-toronto.ca/dataset/fc443770-ef0a-4025-9c2c-2cb558bfab00/resource/"
             "0719053b-28b7-48ea-b863-068823a93aaa/download/neighbourhoods-4326.geojson")
ORN_ADDR_FIELDS = ["OBJECTID", "DIRECTIONAL_PREFIX", "STREET_TYPE_PREFIX", "STREET_NAME_BODY", "STREET_TYPE_SUFFIX",
                   "DIRECTIONAL_SUFFIX", "L_FIRST_HOUSE_NUMBER", "L_LAST_HOUSE_NUMBER", "L_HOUSE_NUMBER_STRUCTURE",
                   "L_STANDARD_MUNICIPALITY", "R_FIRST_HOUSE_NUMBER", "R_LAST_HOUSE_NUMBER", "R_HOUSE_NUMBER_STRUCTURE",
                   "R_STANDARD_MUNICIPALITY"]


def _get(url: str, params: dict | None = None, retries: int = 4) -> bytes:
    full = url + ("?" + urllib.parse.urlencode(params) if params else "")
    for i in range(retries):
        try:
            with urllib.request.urlopen(urllib.request.Request(full, headers=UA), timeout=120) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001
            if i == retries - 1:
                raise
            print(f"  retry {i + 1}: {e}")
            time.sleep(2 * (i + 1))
    raise RuntimeError("unreachable")


def _record(sources: dict, key: str, path: Path, url: str, extra: dict | None = None):
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    path.with_suffix(path.suffix + ".sha256").write_text(f"{sha}  {path.name}\n", encoding="utf-8")
    sources[key] = {"file": str(path.relative_to(ROOT)), "url": url, "bytes": path.stat().st_size, "sha256": sha,
                    "retrieved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), **(extra or {})}
    print(f"  {path.relative_to(ROOT)}  {path.stat().st_size / 1e6:.1f} MB  sha256={sha[:16]}…")


def _arcgis_pages(url: str, params: dict, page: int = 2000):
    offset = 0
    while True:
        p = {**params, "resultOffset": offset, "resultRecordCount": page}
        d = json.loads(_get(url, p))
        if "error" in d:
            raise RuntimeError(d["error"])
        feats = d.get("features", [])
        yield feats
        if len(feats) < page and not d.get("exceededTransferLimit") and not d.get("properties", {}).get("exceededTransferLimit"):
            return
        offset += len(feats)


def fetch_ised(sources: dict):
    out = ROOT / "ised"
    out.mkdir(parents=True, exist_ok=True)
    z = out / "Site_Data_Extract_FX.zip"
    print("ISED site data extract …")
    z.write_bytes(_get(ISED_URL))
    _record(sources, "ised_site_data", z, ISED_URL)
    with zipfile.ZipFile(z) as zf:
        for m in zf.infolist():
            name = Path(m.filename).name                     # flatten: never trust archive paths
            if not name or m.is_dir() or not name.lower().endswith((".csv", ".txt")):
                continue
            target = out / name
            with zf.open(m) as src, target.open("wb") as dst:
                while chunk := src.read(1 << 20):
                    dst.write(chunk)
            print(f"  extracted {name} ({target.stat().st_size / 1e6:.1f} MB)")


def fetch_orn(sources: dict):
    out = ROOT / "orn"
    out.mkdir(parents=True, exist_ok=True)
    where = "ROUTE_NUMBER IN ('401','403','6') AND ROAD_CLASS IN ('Freeway','Expressway / Highway','Arterial')"
    params = {"where": where, "geometry": CORRIDOR_BBOX, "geometryType": "esriGeometryEnvelope", "inSR": 4326,
              "spatialRel": "esriSpatialRelIntersects", "outFields": "*", "outSR": 4326, "f": "geojson",
              "orderByFields": "OBJECTID"}
    print("ORN composite segments (401/403/6) …")
    feats = [f for page in _arcgis_pages(ORN_URL, params) for f in page]
    path = out / "orn_segments_401_403_6.geojson"
    path.write_text(json.dumps({"type": "FeatureCollection", "features": feats}), encoding="utf-8")
    _record(sources, "orn_segments", path, ORN_URL, {"where": where, "bbox": CORRIDOR_BBOX, "features": len(feats)})


def fetch_orn_all(sources: dict):
    """Every ORN Composite segment (all road classes) in the corridor box, streamed to GeoJSON."""
    out = ROOT / "orn"
    out.mkdir(parents=True, exist_ok=True)
    fields = ["OBJECTID", "FULL_STREET_NAME", "ROAD_CLASS", "ROUTE_NUMBER", "SPEED_LIMIT", "NUMBER_OF_LANES",
              "DIRECTION_OF_TRAFFIC_FLOW", "L_STANDARD_MUNICIPALITY", "JURISDICTION"]
    # The service rejects a single query over the whole corridor, so tile it into 0.25° cells and
    # de-duplicate segments that cross cell edges by OBJECTID.
    x0, y0, x1, y1 = map(float, CORRIDOR_BBOX.split(","))
    step = 0.25
    path = out / "orn_all_roads_corridor.geojson"
    seen: set[int] = set()
    n = 0
    print("ORN composite, all road classes (tiled) …")
    with path.open("w", encoding="utf-8") as fh:
        fh.write('{"type":"FeatureCollection","features":[')
        x = x0
        while x < x1:
            y = y0
            while y < y1:
                cell = f"{x},{y},{min(x + step, x1)},{min(y + step, y1)}"
                params = {"where": "OBJECTID>0", "geometry": cell, "geometryType": "esriGeometryEnvelope", "inSR": 4326,
                          "spatialRel": "esriSpatialRelIntersects", "outFields": ",".join(fields), "outSR": 4326,
                          "f": "geojson", "orderByFields": "OBJECTID"}
                for page in _arcgis_pages(ORN_URL, params):
                    for f in page:
                        oid = f.get("properties", {}).get("OBJECTID")
                        if oid in seen:
                            continue
                        seen.add(oid)
                        fh.write(("," if n else "") + json.dumps(f, separators=(",", ":")))
                        n += 1
                y += step
            print(f"  lon {x:.2f}: {n} segments")
            x += step
        fh.write("]}")
    _record(sources, "orn_all_roads", path, ORN_URL, {"where": "1=1", "bbox": CORRIDOR_BBOX, "features": n})


def fetch_tps(sources: dict, start: str, end: str):
    out = ROOT / "tps"
    out.mkdir(parents=True, exist_ok=True)
    where = (f"CSI_CATEGORY IN ('Auto Theft','Break and Enter') AND OCC_DATE >= TIMESTAMP '{start} 00:00:00' "
             f"AND OCC_DATE < TIMESTAMP '{end} 00:00:00'")
    fields = ["EVENT_UNIQUE_ID", "OCC_DATE", "OCC_HOUR", "REPORT_DATE", "REPORT_HOUR", "DIVISION", "PREMISES_TYPE",
              "OFFENCE", "CSI_CATEGORY", "NEIGHBOURHOOD_158", "LAT_WGS84", "LONG_WGS84"]
    params = {"where": where, "outFields": ",".join(fields), "returnGeometry": "false", "f": "json", "orderByFields": "OBJECTID"}
    print(f"TPS Auto Theft + B&E {start} -> {end} …")
    rows = []
    for page in _arcgis_pages(TPS_URL, params):
        for f in page:
            a = f["attributes"]
            for k in ("OCC_DATE", "REPORT_DATE"):        # epoch ms (UTC midnight of the local date) -> ISO date
                if a.get(k) is not None:
                    a[k] = datetime.fromtimestamp(a[k] / 1000, tz=timezone.utc).date().isoformat()
            rows.append(a)
    path = out / f"tps_autotheft_bne_{start}_{end}.csv"
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, lineterminator="\n")
        w.writeheader()
        w.writerows({k: r.get(k) for k in fields} for r in rows)
    _record(sources, "tps_mci", path, TPS_URL, {"where": where, "records": len(rows)})


def _epoch_date(v):
    return datetime.fromtimestamp(v / 1000, tz=timezone.utc).date().isoformat() if v is not None else None


def _arcgis_csv(url: str, where: str, fields: list[str], path: Path, date_fields=()) -> int:
    params = {"where": where, "outFields": ",".join(fields), "returnGeometry": "false", "f": "json", "orderByFields": "OBJECTID"}
    n = 0
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, lineterminator="\n")
        w.writeheader()
        for page in _arcgis_pages(url, params):
            for f in page:
                a = f["attributes"]
                for k in date_fields:
                    a[k] = _epoch_date(a.get(k))
                w.writerow({k: a.get(k) for k in fields})
                n += 1
            print(f"  {path.name}: {n} rows")
    return n


def fetch_census(sources: dict):
    out = ROOT / "census"
    out.mkdir(parents=True, exist_ok=True)
    for key, url, name in (("census_2021_profiles", CENSUS_URL, "nbhd_2021_census_profile_full_158model.xlsx"),
                           ("toronto_neighbourhoods", HOODS_URL, "neighbourhoods-4326.geojson")):
        print(f"{name} …")
        path = out / name
        path.write_bytes(_get(url))
        _record(sources, key, path, url)


def fetch_tps_history(sources: dict, start: str, end: str):
    out = ROOT / "tps"
    out.mkdir(parents=True, exist_ok=True)
    where = (f"CSI_CATEGORY IN ('Auto Theft','Break and Enter') AND OCC_DATE >= TIMESTAMP '{start} 00:00:00' "
             f"AND OCC_DATE < TIMESTAMP '{end} 00:00:00'")
    fields = ["EVENT_UNIQUE_ID", "OCC_DATE", "OCC_HOUR", "REPORT_DATE", "REPORT_HOUR", "DIVISION", "PREMISES_TYPE",
              "OFFENCE", "CSI_CATEGORY", "NEIGHBOURHOOD_158", "LAT_WGS84", "LONG_WGS84"]
    path = out / f"tps_autotheft_bne_{start}_{end}.csv"
    print(f"TPS MCI history {start} -> {end} …")
    n = _arcgis_csv(TPS_URL, where, fields, path, ("OCC_DATE", "REPORT_DATE"))
    _record(sources, "tps_mci_history", path, TPS_URL, {"where": where, "records": n})


def fetch_orn_addresses(sources: dict):
    """House-number ranges for every corridor segment that has one, attributes only (tiled like orn_all)."""
    out = ROOT / "orn"
    out.mkdir(parents=True, exist_ok=True)
    path = out / "orn_address_ranges_corridor.csv"
    x0, y0, x1, y1 = map(float, CORRIDOR_BBOX.split(","))
    step = 0.25
    seen: set[int] = set()
    where = "L_FIRST_HOUSE_NUMBER > 0 OR R_FIRST_HOUSE_NUMBER > 0"
    print("ORN address ranges (tiled, no geometry) …")
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=ORN_ADDR_FIELDS, lineterminator="\n")
        w.writeheader()
        x = x0
        while x < x1:
            y = y0
            while y < y1:
                cell = f"{x},{y},{min(x + step, x1)},{min(y + step, y1)}"
                params = {"where": where, "geometry": cell, "geometryType": "esriGeometryEnvelope", "inSR": 4326,
                          "spatialRel": "esriSpatialRelIntersects", "outFields": ",".join(ORN_ADDR_FIELDS),
                          "returnGeometry": "false", "f": "json", "orderByFields": "OBJECTID"}
                for page in _arcgis_pages(ORN_URL, params):
                    for f in page:
                        a = f["attributes"]
                        if a["OBJECTID"] in seen:
                            continue
                        seen.add(a["OBJECTID"])
                        w.writerow({k: a.get(k) for k in ORN_ADDR_FIELDS})
                y += step
            print(f"  lon {x:.2f}: {len(seen)} segments")
            x += step
    _record(sources, "orn_address_ranges", path, ORN_URL, {"where": where, "bbox": CORRIDOR_BBOX, "features": len(seen)})


def fetch_traffic(sources: dict, start: str, end: str):
    out = ROOT / "traffic"
    out.mkdir(parents=True, exist_ok=True)
    where = f"OCC_DATE >= TIMESTAMP '{start} 00:00:00' AND OCC_DATE < TIMESTAMP '{end} 00:00:00'"
    fields = ["OBJECTID", "EVENT_UNIQUE_ID", "OCC_DATE", "OCC_MONTH", "OCC_DOW", "OCC_YEAR", "OCC_HOUR", "DIVISION",
              "FATALITIES", "INJURY_COLLISIONS", "FTR_COLLISIONS", "PD_COLLISIONS", "HOOD_158", "NEIGHBOURHOOD_158",
              "LONG_WGS84", "LAT_WGS84", "AUTOMOBILE", "MOTORCYCLE", "PASSENGER", "BICYCLE", "PEDESTRIAN"]
    path = out / f"tps_collisions_{start}_{end}.csv"
    print(f"TPS traffic collisions {start} -> {end} …")
    n = _arcgis_csv(COLLISIONS_URL, where, fields, path, ("OCC_DATE",))
    _record(sources, "tps_collisions", path, COLLISIONS_URL, {"where": where, "records": n})
    kfields = ["OBJECTID", "ACCNUM", "DATE", "TIME", "STREET1", "STREET2", "ROAD_CLASS", "DISTRICT", "LATITUDE", "LONGITUDE",
               "ACCLASS", "IMPACTYPE", "INVTYPE", "INVAGE", "INJURY", "LIGHT", "VISIBILITY", "RDSFCOND", "SPEEDING",
               "AG_DRIV", "REDLIGHT", "ALCOHOL", "HOOD_158", "NEIGHBOURHOOD_158", "DIVISION"]
    path = out / "tps_ksi_2006_2023.csv"
    print("TPS KSI (all years) …")
    n = _arcgis_csv(KSI_URL, "1=1", kfields, path, ("DATE",))
    _record(sources, "tps_ksi", path, KSI_URL, {"where": "1=1", "records": n})


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", choices=["ised", "orn", "orn_all", "tps", "census", "tps_history", "orn_addr", "traffic"],
                    action="append")
    ap.add_argument("--history-start", default="2019-01-01")
    ap.add_argument("--traffic-start", default="2024-10-01")
    ap.add_argument("--traffic-end", default="2026-10-01")
    ap.add_argument("--tps-start", default="2025-10-01")
    ap.add_argument("--tps-end", default="2026-10-01")
    args = ap.parse_args()
    ROOT.mkdir(parents=True, exist_ok=True)
    src_file = ROOT / "SOURCES.json"
    sources = json.loads(src_file.read_text(encoding="utf-8")) if src_file.exists() else {}
    todo = args.only or ["orn", "orn_all", "tps", "ised"]
    if "orn" in todo:
        fetch_orn(sources)
    if "orn_all" in todo:
        fetch_orn_all(sources)
    if "tps" in todo:
        fetch_tps(sources, args.tps_start, args.tps_end)
    if "ised" in todo:
        fetch_ised(sources)
    if "census" in todo:
        fetch_census(sources)
    if "tps_history" in todo:
        fetch_tps_history(sources, args.history_start, args.tps_start)
    if "orn_addr" in todo:
        fetch_orn_addresses(sources)
    if "traffic" in todo:
        fetch_traffic(sources, args.traffic_start, args.traffic_end)
    src_file.write_text(json.dumps(sources, indent=2), encoding="utf-8")
    return
    src_file.write_text(json.dumps(sources, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
