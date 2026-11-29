#!/usr/bin/env python3
"""
DEM terrain verification (runs inside the qgis/qgis:3.40 container: GDAL + psycopg2).

1. Fetch a corridor window of the NRCan Medium Resolution DEM (MRDEM, 30 m COG, EPSG:3979) with a
   windowed /vsicurl read, reprojected to EPSG:26917 at 90 m (only the overview tiles needed are read).
2. Hillshade for the briefing map.
3. Sample ground elevation at every cell site -> gis_infrastructure.cell_towers.ground_elev_m.
4. Terrain check for the sectors that served the briefing devices: sample the DEM along each
   sector's boresight out to its coverage radius and flag any point where terrain rises above the
   line from the antenna (ground + assumed 30 m mast) to a 1.5 m handset at that range — i.e. where
   terrain could distort Timing Advance distance or sector coverage (3 m DEM tolerance).
5. Elevation profile along the routed Hwy 401.
Writes docs/briefing_maps/terrain_check.json.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
from pathlib import Path

import psycopg2
from osgeo import gdal, osr

gdal.UseExceptions()
MRDEM = "/vsicurl/https://canelevation-dem.s3.ca-central-1.amazonaws.com/mrdem-30/mrdem-30-dtm.tif"
BBOX = (-83.25, 41.95, -78.95, 44.05)
MAST_M, HANDSET_M = 30.0, 1.5
DEM_TOLERANCE_M = 3.0   # MRDEM vertical accuracy: ignore terrain within 3 m of the sight line


class Dem:
    def __init__(self, path: str):
        self.ds = gdal.Open(path)
        self.band = self.ds.GetRasterBand(1)
        self.gt = self.ds.GetGeoTransform()
        self.nodata = self.band.GetNoDataValue()
        self.arr = self.band.ReadAsArray()
        src = osr.SpatialReference()
        src.ImportFromEPSG(4326)
        src.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        dst = osr.SpatialReference()
        dst.ImportFromWkt(self.ds.GetProjection())
        self.tx = osr.CoordinateTransformation(src, dst)

    def utm(self, lon, lat):
        x, y, _ = self.tx.TransformPoint(lon, lat)
        return x, y

    def at_xy(self, x, y):
        c = int((x - self.gt[0]) / self.gt[1])
        r = int((y - self.gt[3]) / self.gt[5])
        if 0 <= r < self.arr.shape[0] and 0 <= c < self.arr.shape[1]:
            v = float(self.arr[r, c])
            return None if (self.nodata is not None and v == self.nodata) or v < -500 else v
        return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--work", default="/work")
    ap.add_argument("--pg", default="host=cw-postgis port=5432 dbname=corridorwatch user=corridor password=corridor_dev_only")
    ap.add_argument("--msisdn", action="append", default=[], help="briefing devices whose serving sectors are checked")
    args = ap.parse_args()
    work = Path(args.work)
    dem_dir = work / "data" / "open_data" / "dem"
    out_dir = work / "docs" / "briefing_maps"
    dem_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    dem_path = dem_dir / "mrdem_corridor_90m_utm17.tif"
    if not dem_path.exists():
        print("fetching MRDEM corridor window (windowed /vsicurl read) …")
        gdal.SetConfigOption("GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR")
        gdal.Warp(str(dem_path), MRDEM, outputBounds=BBOX, outputBoundsSRS="EPSG:4326", dstSRS="EPSG:26917",
                  xRes=90, yRes=90, resampleAlg="average", multithread=True,
                  creationOptions=["COMPRESS=DEFLATE", "PREDICTOR=3", "TILED=YES"])
    print(f"DEM {dem_path.name}: {dem_path.stat().st_size / 1e6:.1f} MB")
    hill = dem_dir / "hillshade_corridor_90m.tif"
    if not hill.exists():
        gdal.DEMProcessing(str(hill), str(dem_path), "hillshade", zFactor=4, azimuth=315, altitude=40,
                           creationOptions=["COMPRESS=DEFLATE", "TILED=YES"])
    dem = Dem(str(dem_path))

    conn = psycopg2.connect(args.pg)
    cur = conn.cursor()
    cur.execute("SELECT tower_id, ST_X(site_geom), ST_Y(site_geom) FROM gis_infrastructure.cell_towers")
    towers = cur.fetchall()
    elev = [(dem.at_xy(*dem.utm(lon, lat)), tid) for tid, lon, lat in towers]
    cur.executemany("UPDATE gis_infrastructure.cell_towers SET ground_elev_m = %s WHERE tower_id = %s", elev)
    conn.commit()
    sampled = [e for e, _ in elev if e is not None]

    # Sectors that served the briefing devices.
    cur.execute("""SELECT DISTINCT t.tower_id, ST_X(t.site_geom), ST_Y(t.site_geom), t.azimuth_deg, t.max_radius_m,
                          t.ground_elev_m, max(p.ta_outer_m)
                   FROM investigative_events.cdr_pings p JOIN gis_infrastructure.cell_towers t USING (tower_id)
                   WHERE p.msisdn = ANY(%s) GROUP BY 1, 2, 3, 4, 5, 6""", (args.msisdn,))
    sectors = cur.fetchall()
    obstructed, worst = [], 0.0
    for tid, lon, lat, az, radius, g, ta_max in sectors:
        if g is None:
            continue
        x0, y0 = dem.utm(lon, lat)
        h0 = g + MAST_M
        reach = min(radius, (ta_max or radius) + 300)
        clear = True
        steps = max(10, int(reach // 90))
        a = math.radians(az)
        for i in range(1, steps + 1):
            d = reach * i / steps
            z = dem.at_xy(x0 + d * math.sin(a), y0 + d * math.cos(a))
            if z is None:
                continue
            # line from antenna to a handset at the end of the profile
            zend = dem.at_xy(x0 + reach * math.sin(a), y0 + reach * math.cos(a)) or g
            los = h0 + (zend + HANDSET_M - h0) * (d / reach)
            margin = z - los
            worst = max(worst, margin)
            if margin > DEM_TOLERANCE_M and i < steps:
                clear = False
        if not clear:
            obstructed.append(tid)

    cur.execute("SELECT ST_AsText(ST_Transform(ST_LineMerge(geom), 26917)) FROM gis_infrastructure.road_network WHERE highway_num = '401'")
    line = cur.fetchone()[0]
    pts = [tuple(map(float, p.split())) for p in line.replace("LINESTRING(", "").replace(")", "").split(",")]
    prof, dist, last = [], 0.0, None
    for x, y in pts:
        if last:
            dist += math.dist(last, (x, y))
        last = (x, y)
        if not prof or dist - prof[-1][0] >= 2000:
            z = dem.at_xy(x, y)
            if z is not None:
                prof.append((round(dist), round(z, 1)))
    out = {
        "dem": {"source": "NRCan MRDEM 30 m DTM (Open Government Licence – Canada)", "window_bbox_4326": BBOX,
                "resolution_m": 90, "crs": "EPSG:26917", "file": str(dem_path.relative_to(work))},
        "towers_with_elevation": len(sampled), "tower_ground_elev_m": {"min": round(min(sampled), 1), "max": round(max(sampled), 1),
                                                                       "mean": round(sum(sampled) / len(sampled), 1)},
        "briefing_sectors_checked": len(sectors), "sectors_with_terrain_obstruction": obstructed,
        "worst_terrain_above_line_of_sight_m": round(worst, 1),
        "assumptions": {"mast_height_m": MAST_M, "handset_height_m": HANDSET_M, "dem_tolerance_m": DEM_TOLERANCE_M},
        "hwy401_profile": {"samples_every_m": 2000, "min_m": min(z for _, z in prof), "max_m": max(z for _, z in prof),
                           "points": prof},
        "conclusion": ("No serving sector of the briefing devices has terrain rising above the antenna-to-handset line; "
                       "Timing Advance ranges are not terrain-distorted." if not obstructed else
                       f"{len(obstructed)} serving sector(s) have terrain above line of sight; treat their TA ranges with caution."),
    }
    (out_dir / "terrain_check.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in out.items() if k not in ("hwy401_profile",)}, indent=1)[:1200])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
