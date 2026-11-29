#!/usr/bin/env python3
"""
Phase 1 verification for CorridorWatch.

  1. Row counts (DB == generated MANIFEST) and source provenance
  2. RF sector + Timing Advance ring geometry: present, valid, correct shape
  3. Geometry engine accuracy: true GPS point lies inside its ping's TA ring
  4. Embedded pattern sanity (Phase 2 builds the real endpoints + pytest):
     co-traveler pairs, convoy ALPR hits, aoristic-eligible occurrence windows
  5. Redis reachable
Exit code 0 only if every check passes.
"""
from __future__ import annotations

import csv
import json
import subprocess
import sys
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent))
from corridor_common import DSN  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
results: list[bool] = []


def check(ok, msg):
    results.append(bool(ok))
    print(f"  [{'PASS' if ok else 'FAIL'}] {msg}")


COTRAVEL_SQL = """
WITH a AS (SELECT * FROM investigative_events.cdr_pings WHERE msisdn = ANY(%(a)s)),
     b AS (SELECT * FROM investigative_events.cdr_pings WHERE msisdn = ANY(%(b)s))
SELECT count(DISTINCT a.tower_id)
FROM a JOIN b ON b.ping_utc BETWEEN a.ping_utc - interval '10 minutes' AND a.ping_utc + interval '10 minutes'
             AND ST_Intersects(a.ta_ring_geom, b.ta_ring_geom)
"""


def main() -> int:
    key = json.loads((ROOT / "data/ground_truth/corridor_answer_key.json").read_text(encoding="utf-8"))
    man = json.loads((ROOT / "data/generated/MANIFEST.json").read_text(encoding="utf-8"))
    with psycopg.connect(DSN) as conn, conn.cursor() as cur:
        print("1. Row counts")
        for t, lo in (("gis_infrastructure.road_network", 3), ("gis_infrastructure.cell_towers", 300),
                      ("gis_infrastructure.alpr_gantries", 30), ("investigative_events.occurrences", 1000),
                      ("gis_infrastructure.corridor_places", 9)):
            cur.execute(f"SELECT count(*) FROM {t}")
            n = cur.fetchone()[0]
            check(n >= lo, f"{t:40} rows={n}")
        for f in man["files"]:
            cur.execute(f"SELECT count(*) FROM {f['table']}")
            n = cur.fetchone()[0]
            check(n == f["rows"], f"{f['table']:40} rows={n} manifest={f['rows']} sha256={f['sha256'][:12]}")
        cur.execute("SELECT source, count(*) FROM gis_infrastructure.cell_towers GROUP BY 1")
        print(f"     tower sources: {dict(cur.fetchall())}")

        print("2. Geometry")
        cur.execute("""SELECT count(*) FILTER (WHERE sector_geom IS NULL), count(*) FILTER (WHERE NOT ST_IsValid(sector_geom)),
                              round(avg(ST_Area(ST_Transform(sector_geom, 26917)) /
                                        (pi() * max_radius_m ^ 2 * beamwidth_deg / 360))::numeric, 4)
                       FROM gis_infrastructure.cell_towers""")
        nul, inv, ratio = cur.fetchone()
        check(nul == 0 and inv == 0, f"all sector wedges present and valid (null={nul}, invalid={inv})")
        check(0.99 < ratio <= 1.0, f"wedge area / ideal circular-sector area = {ratio} (UTM 17N)")
        cur.execute("""SELECT count(*) FILTER (WHERE ta_ring_geom IS NULL), count(*) FILTER (WHERE NOT ST_IsValid(ta_ring_geom)),
                              round(avg(ST_Area(ST_Transform(p.ta_ring_geom, 26917)) /
                                    (pi() * (p.ta_outer_m ^ 2 - p.ta_inner_m ^ 2) * t.beamwidth_deg / 360))::numeric, 4)
                       FROM investigative_events.cdr_pings p JOIN gis_infrastructure.cell_towers t USING (tower_id)""")
        nul, inv, ratio = cur.fetchone()
        check(nul == 0 and inv == 0, f"all TA annular rings present and valid (null={nul}, invalid={inv})")
        check(0.98 < ratio < 1.02, f"TA ring area / ideal annular-sector area = {ratio}")
        cur.execute("""SELECT count(*) FROM investigative_events.cdr_pings p JOIN gis_infrastructure.cell_towers t USING (tower_id)
                       WHERE p.ta_inner_m > 0 AND ST_Intersects(p.ta_ring_geom, t.site_geom)""")
        check(cur.fetchone()[0] == 0, "rings with inner radius > 0 exclude the tower site (ST_Difference hole)")

        print("3. Accuracy vs GPS ground truth")
        cur.execute("CREATE TEMP TABLE gps_truth (ping_id uuid, device_id text, vehicle_id text, lon float8, lat float8, true_dist_m float8)")
        with cur.copy("COPY gps_truth FROM STDIN WITH (FORMAT csv, HEADER true)") as cp:
            cp.write((ROOT / "data/ground_truth/gps_truth.csv").read_bytes())
        cur.execute("""SELECT avg((ST_Intersects(p.ta_ring_geom, ST_SetSRID(ST_MakePoint(g.lon, g.lat), 4326)))::int),
                              avg((ST_Intersects(t.sector_geom,  ST_SetSRID(ST_MakePoint(g.lon, g.lat), 4326)))::int)
                       FROM investigative_events.cdr_pings p JOIN gps_truth g USING (ping_id)
                       JOIN gis_infrastructure.cell_towers t USING (tower_id)""")
        in_ring, in_sector = cur.fetchone()
        check(in_sector > 0.999, f"true position inside serving sector wedge: {in_sector:.2%}")
        check(in_ring > 0.95, f"true position inside TA ring (noise sigma 35 m, band +-1 step): {in_ring:.2%}")

        print("4. Embedded pattern sanity")
        sus = {v["vehicle_id"]: v for v in key["suspect_vehicles"]}
        passes = []
        for v in key["suspect_vehicles"][:5]:            # 5 two-device clean/dirty vehicles
            d0, d1 = v["devices"]
            cur.execute(COTRAVEL_SQL, {"a": d0["msisdns"], "b": d1["msisdns"]})
            passes.append(cur.fetchone()[0])
        check(min(passes) >= 4, f"clean/dirty pairs share >=4 towers within +-10 min with intersecting rings: {passes}")
        a = [m for d in sus["SV03"]["devices"] for m in d["msisdns"]]
        b = [m for d in sus["SV04"]["devices"] for m in d["msisdns"]]
        cur.execute(COTRAVEL_SQL, {"a": a, "b": b})
        n_conv = cur.fetchone()[0]
        check(n_conv >= 4, f"SV03/SV04 convoy devices co-travel on {n_conv} towers across {len(key['convoy']['days'])} convoy days")
        bg = [v for v in key["background_vehicles"] if v["role"] == "LONGHAUL" and len(v["devices"]) == 1][:6]
        bg_hits = []
        for i in range(0, len(bg) - 1, 2):
            cur.execute(COTRAVEL_SQL, {"a": bg[i]["devices"][0]["msisdns"], "b": bg[i + 1]["devices"][0]["msisdns"]})
            bg_hits.append(cur.fetchone()[0])
        check(max(bg_hits) < 4, f"unrelated background pairs stay below threshold: {bg_hits}")
        cur.execute("""SELECT count(*) FROM investigative_events.alpr_reads a JOIN investigative_events.alpr_reads b
                         ON a.gantry_id = b.gantry_id AND b.read_utc > a.read_utc AND b.read_utc - a.read_utc < interval '10 minutes'
                       WHERE a.plate_number = %s AND b.plate_number = %s""", (sus["SV03"]["plate"], sus["SV04"]["plate"]))
        n_alpr = cur.fetchone()[0]
        check(n_alpr >= 10, f"convoy: SV04 read within 10 min after SV03 at the same gantry {n_alpr} times")
        cur.execute("SELECT count(*) FROM investigative_events.alpr_reads WHERE plate_number = ANY(%s)",
                    ([v["plate"] for v in key["suspect_vehicles"]],))
        check(cur.fetchone()[0] > 100, "suspect plates have ALPR gantry hits")
        swapped = [d for v in key["suspect_vehicles"] for d in v["devices"] if d["sim_swap_utc"]]
        cur.execute("""SELECT count(*) FROM (SELECT imei FROM investigative_events.cdr_pings WHERE imei = ANY(%s)
                       GROUP BY imei HAVING count(DISTINCT msisdn) = 2) x""", ([d["imei"] for d in swapped],))
        check(cur.fetchone()[0] == len(swapped) == 2, "2 suspect handsets show a SIM swap (2 MSISDNs on one IMEI)")
        cur.execute("""SELECT count(*), count(*) FILTER (WHERE window_hours > 1),
                              round(avg(window_hours) FILTER (WHERE offence_type = 'Auto Theft')::numeric, 1)
                       FROM investigative_events.occurrences""")
        n, wide, avg_at = cur.fetchone()
        check(wide > 0.8 * n, f"aoristic-eligible occurrences (window > 1 h): {wide}/{n}; mean auto-theft window {avg_at} h")
        print(f"     pings dropped for no coverage: {key['pings_dropped_no_coverage']}")

    print("5. Redis")
    out = subprocess.run(["docker", "exec", "cw-redis", "redis-cli", "ping"], capture_output=True, text=True)
    check(out.stdout.strip() == "PONG", f"redis-cli ping -> {out.stdout.strip() or out.stderr.strip()}")

    print(f"\n{sum(results)}/{len(results)} checks passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
