#!/usr/bin/env python3
"""
Synthetic 911 CAD events + judicial authorizations for CorridorWatch (run after seed_corridor_movement.py).

CAD (computer-aided dispatch)
  * Background calls for every corridor municipality, scaled by population, with realistic call types,
    priorities, hour-of-day profiles and dispatch -> on-scene -> clear intervals. Locations are random
    points on real ORN road segments (freeway segments for collisions) when road_segments is loaded.
  * Scenario calls: while suspect vehicles stop overnight, callers report "suspicious vehicle" /
    "hotel complaint - human-trafficking indicators" near the stop, sometimes with a full or partial plate.
    These are recorded in the answer key; CAD correlation tests score against them.

Judicial authorizations (Charter s. 8 scoping of phone pings and plate reads)
  * analyst_01: s. 487.016 transmission-data orders on the handsets of suspect vehicles SV01-SV05,
    s. 492.1 tracking warrants on their plates, and a tower dump (towers around one hotel complaint, +-1 h).
  * analyst_02: one tracking warrant on SV06's plate for five days.
  * supervisor: unrestricted (role-based).
"""
from __future__ import annotations

import argparse
import json
import math
import random
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent))
from corridor_common import DSN, PLACES, TO_UTM, TO_WGS  # noqa: E402

TZ = ZoneInfo("America/Toronto")
ROOT = Path(__file__).resolve().parents[1]
NS = uuid.UUID("9c1d0911-0911-4911-8911-401401401401")

DAILY_CALLS = {"TOR": 120, "MIS": 50, "LON": 30, "KIT": 25, "WIN": 25, "GUE": 12, "MIL": 10, "CHA": 6, "WDS": 5}
RADIUS_M = {"TOR": 11000, "MIS": 9000}
DAY = [0.4, 0.3, 0.25, 0.2, 0.2, 0.3, 0.6, 1.0, 1.2, 1.2, 1.2, 1.2, 1.3, 1.3, 1.3, 1.4, 1.5, 1.6, 1.6, 1.5, 1.3, 1.1, 0.9, 0.6]
NIGHT = [1.4, 1.3, 1.2, 1.0, 0.7, 0.5, 0.4, 0.4, 0.5, 0.6, 0.6, 0.7, 0.7, 0.7, 0.7, 0.8, 0.9, 1.0, 1.1, 1.2, 1.3, 1.4, 1.5, 1.5]
# (event type, priority, weight, hour profile, freeway?, dispositions)
CALL_TYPES = [
    ("MVC - Property Damage", 3, 14, DAY, True, ["Collision Reported", "Report Taken"]),
    ("MVC - Personal Injury", 1, 4, DAY, True, ["Collision Reported", "Charges Laid"]),
    ("Suspicious Person", 3, 9, NIGHT, False, ["Gone on Arrival", "Advised", "Unfounded"]),
    ("Suspicious Vehicle", 3, 8, NIGHT, False, ["Gone on Arrival", "Advised", "Unfounded"]),
    ("Theft from Vehicle", 4, 9, NIGHT, False, ["Report Taken"]),
    ("Auto Theft - Report", 4, 7, DAY, False, ["Report Taken"]),
    ("Break and Enter", 2, 6, NIGHT, False, ["Report Taken", "Arrest"]),
    ("Disturbance", 2, 10, NIGHT, False, ["Advised", "Arrest", "Gone on Arrival"]),
    ("Domestic", 1, 6, NIGHT, False, ["Arrest", "Advised", "Report Taken"]),
    ("Alarm - Commercial", 3, 7, NIGHT, False, ["False Alarm", "Advised"]),
    ("Impaired Driver Complaint", 2, 4, NIGHT, True, ["Gone on Arrival", "Arrest"]),
    ("Check Address / Wellbeing", 4, 8, DAY, False, ["Advised", "Assisted"]),
    ("Noise Complaint", 5, 5, NIGHT, False, ["Advised", "Unfounded"]),
]
SCENARIO_TYPES = [
    ("Suspicious Vehicle", 3, "Caller reports vehicle idling in hotel lot overnight; occupants moving between rooms."),
    ("Hotel Complaint - HT Indicators", 2, "Front desk reports young female(s) escorted by an older male, cash payment, "
                                           "steady stream of room visitors."),
    ("Suspicious Person", 3, "Caller reports male collecting cash from several people in parking lot."),
]
OCR = {"0": "O", "O": "0", "8": "B", "B": "8", "1": "I", "5": "S", "S": "5", "2": "Z"}


def cid(*parts) -> str:
    return str(uuid.uuid5(NS, "|".join(map(str, parts))))


def road_points(cur, place: str, n: int, freeway: bool, rnd: random.Random) -> list[tuple[float, float, str]]:
    _, lon, lat = PLACES[place]
    classes = ("Freeway", "Expressway / Highway") if freeway else ("Arterial", "Collector", "Local / Street")
    r = (RADIUS_M.get(place, 6000) + (8000 if freeway else 0))
    cur.execute("SELECT setseed(%s)", (rnd.random() * 2 - 1,))
    cur.execute("""
        SELECT ST_X(p), ST_Y(p), coalesce(street_name, road_class)
        FROM (SELECT ST_LineInterpolatePoint(ST_GeometryN(geom, 1), random()) AS p, street_name, road_class
              FROM gis_infrastructure.road_segments
              WHERE road_class = ANY(%s) AND ST_DWithin(geom_3857, ST_Transform(ST_SetSRID(ST_MakePoint(%s, %s), 4326), 3857), %s)
              ORDER BY random() LIMIT %s) s""", (list(classes), lon, lat, r * 1.4, n))   # 3857 metres ~ x1.4 at 43N
    pts = cur.fetchall()
    while len(pts) < n:   # no road data loaded: fall back to random points round the municipality
        x, y = TO_UTM.transform(lon, lat)
        plon, plat = TO_WGS.transform(x + rnd.gauss(0, r / 2), y + rnd.gauss(0, r / 2))
        pts.append((plon, plat, "unknown road"))
    return pts


def partial_plate(plate: str, rnd: random.Random) -> str | None:
    r = rnd.random()
    if r < 0.45:
        return None
    if r < 0.75:
        return plate[: rnd.choice([3, 4])]                    # "plate starts with JWR"
    if r < 0.9:
        i = rnd.choice([j for j, c in enumerate(plate) if c in OCR] or [0])
        return plate[:i] + OCR.get(plate[i], plate[i]) + plate[i + 1:]
    return plate


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dsn", default=DSN)
    ap.add_argument("--seed", type=int, default=911)
    args = ap.parse_args()
    rnd = random.Random(args.seed)
    key_path = ROOT / "data" / "ground_truth" / "corridor_answer_key.json"
    key = json.loads(key_path.read_text(encoding="utf-8"))
    t0 = datetime.fromisoformat(key["window_utc"][0])
    days = (datetime.fromisoformat(key["window_utc"][1]) - t0).days
    plates = {v["vehicle_id"]: v["plate"] for v in key["suspect_vehicles"]}

    rows, scenario = [], []
    with psycopg.connect(args.dsn) as conn, conn.cursor() as cur:
        # ---------------------------------------------------- background CAD
        n = 0
        weights = [c[2] for c in CALL_TYPES]
        for place, per_day in DAILY_CALLS.items():
            total = per_day * days
            picks = rnd.choices(CALL_TYPES, weights, k=total)
            fw = sum(1 for p in picks if p[4])
            pts_fw, pts_rd = road_points(cur, place, fw, True, rnd), road_points(cur, place, total - fw, False, rnd)
            for typ, prio, _, prof, freeway, disp in picks:
                lon, lat, street = (pts_fw if freeway else pts_rd).pop()
                day = rnd.randrange(days)
                hour = rnd.choices(range(24), prof)[0]
                local = (t0.astimezone(TZ) + timedelta(days=day)).replace(hour=hour, minute=rnd.randrange(60), second=rnd.randrange(60))
                rec = local.astimezone(timezone.utc)
                disp_t = rec + timedelta(minutes=rnd.uniform(1, 4) if prio <= 2 else rnd.uniform(3, 25))
                scene = disp_t + timedelta(minutes=rnd.uniform(3, 15) if prio <= 2 else rnd.uniform(5, 30))
                n += 1
                rows.append((f"CAD-26-{n:07d}", typ, prio, rec, disp_t, scene, scene + timedelta(minutes=rnd.uniform(15, 120)),
                             rnd.choice(disp), PLACES[place][0], street, None, f"{typ} - caller report.", lon, lat))
        # ----------------------------------------------------- scenario CAD
        for st in key["stays"]:
            if st["role"] != "SUSPECT":
                continue
            s0, s1 = datetime.fromisoformat(st["start_utc"]), datetime.fromisoformat(st["end_utc"])
            if (s1 - s0) < timedelta(minutes=45):
                continue
            h = s0.astimezone(TZ).hour
            if not (h >= 20 or h <= 4) or rnd.random() > 0.45:
                continue
            typ, prio, narrative = rnd.choice(SCENARIO_TYPES)
            rec = s0 + (s1 - s0) * rnd.uniform(0.15, 0.85)
            x, y = TO_UTM.transform(st["lon"], st["lat"])
            ang = rnd.uniform(0, 6.283)
            d = rnd.uniform(40, 250)
            lon, lat = TO_WGS.transform(x + d * math.cos(ang), y + d * math.sin(ang))
            n += 1
            plate = partial_plate(plates[st["vehicle_id"]], rnd)
            cad_id = f"CAD-26-{n:07d}"
            disp_t = rec + timedelta(minutes=rnd.uniform(4, 20))
            scene = disp_t + timedelta(minutes=rnd.uniform(5, 25))
            rows.append((cad_id, typ, prio, rec, disp_t, scene, scene + timedelta(minutes=rnd.uniform(20, 60)),
                         rnd.choice(["Gone on Arrival", "Advised", "Report Taken"]), PLACES[st["place"]][0],
                         "Hotel / motel lot", plate, narrative + (f" Plate: {plate}." if plate else ""), lon, lat))
            scenario.append({"cad_id": cad_id, "vehicle_id": st["vehicle_id"], "reported_plate": plate,
                             "received_utc": rec.isoformat(), "devices": st["devices"], "event_type": typ})
        rows.sort(key=lambda r: r[3])
        cur.execute("TRUNCATE investigative_events.cad_events")
        with cur.copy("""COPY investigative_events.cad_events (cad_id, event_type, priority, received_utc, dispatched_utc,
                         on_scene_utc, cleared_utc, disposition, municipality, location_text, reported_plate, narrative, geom)
                         FROM STDIN""") as cp:
            for r in rows:
                cp.write_row((*r[:12], f"SRID=4326;POINT({r[12]} {r[13]})"))

        # ---------------------------------------------- judicial authorizations
        start, end = key["window_utc"]
        warrants = []

        def w(ref, typ, ttype, ident, a, b, analyst):
            warrants.append((cid(ref, ident, a), ref, typ, ttype, ident, a, b, analyst, "Ontario Court of Justice — Toronto Region",
                             datetime.fromisoformat(a) - timedelta(days=1)))
        for i, v in enumerate(key["suspect_vehicles"][:5]):
            for d in v["devices"]:
                w(f"PO-CW-{7100 + i}", "PRODUCTION_ORDER_487.016", "IMEI", d["imei"], start, end, "analyst_01")
            w(f"TW-CW-{7200 + i}", "TRACKING_WARRANT_492.1", "PLATE", v["plate"], start, end, "analyst_01")
        dump = next((c for c in scenario if c["vehicle_id"] == "SV01" and "Hotel" in c["event_type"]), scenario[0] if scenario else None)
        tower_dump = None
        if dump:
            rec = datetime.fromisoformat(dump["received_utc"])
            a, b = (rec - timedelta(hours=1)).isoformat(), (rec + timedelta(hours=1)).isoformat()
            cur.execute("""SELECT DISTINCT p.tower_id FROM investigative_events.cdr_pings p, investigative_events.cad_events c
                           WHERE c.cad_id = %s AND p.ping_utc BETWEEN %s AND %s
                             AND ST_DWithin(ST_Transform(p.ta_ring_geom, 26917), ST_Transform(c.geom, 26917), 1500)""",
                        (dump["cad_id"], a, b))
            towers = [r[0] for r in cur.fetchall()]
            for t in towers:
                w("PO-CW-7300-TD", "PRODUCTION_ORDER_487.016", "TOWER", t, a, b, "analyst_01")
            tower_dump = {"cad_id": dump["cad_id"], "towers": towers, "valid_from": a, "valid_to": b}
        sv6 = key["suspect_vehicles"][5]
        a6 = (t0 + timedelta(days=3)).isoformat()
        b6 = (t0 + timedelta(days=8)).isoformat()
        w("TW-CW-7400", "TRACKING_WARRANT_492.1", "PLATE", sv6["plate"], a6, b6, "analyst_02")
        cur.execute("DELETE FROM governance.judicial_authorizations")
        cur.executemany("""INSERT INTO governance.judicial_authorizations (warrant_id, warrant_ref, authorization_type, target_type,
                           target_identifier, valid_from, valid_to, authorized_analyst_id, issuing_court, issued_at)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""", warrants)
        cur.execute("""INSERT INTO governance.audit_log (analyst_id, action_type, payload)
                       VALUES ('system', 'DATA_LOAD', %s::jsonb)""",
                    (json.dumps({"cad_events": len(rows), "scenario_cad": len(scenario), "warrants": len(warrants)}),))
        cur.execute("ANALYZE investigative_events.cad_events")

    key["scenario_cad"] = scenario
    key["warrants"] = {"analyst_01": {"vehicles": [v["vehicle_id"] for v in key["suspect_vehicles"][:5]], "tower_dump": tower_dump},
                       "analyst_02": {"plate": sv6["plate"], "valid_from": a6, "valid_to": b6}}
    key_path.write_text(json.dumps(key, indent=2), encoding="utf-8")
    print(f"cad_events={len(rows)} (scenario {len(scenario)})  warrants={len(warrants)}  "
          f"tower_dump_towers={len(tower_dump['towers']) if tower_dump else 0}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
