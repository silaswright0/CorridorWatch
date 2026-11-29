#!/usr/bin/env python3
"""
Synthetic corridor movement generator (run after ingest_open_data.py).

Simulates 14 days of travel on the loaded Hwy 401 / 6 / 403 geometry:
  * 10 suspect vehicles carrying 25 suspect devices (5 two-device clean/dirty pairs,
    5 three-device crews), incl. a 2-vehicle convoy and 2 burners that swap SIMs.
  * 60 background vehicles / 63 background devices (commuters, long-haul, locals,
    3 innocent couples who genuinely co-travel = realistic false positives).

For every device event, picks the nearest tower whose RF sector covers the true GPS
point (80 %; 20 % second-best for load balancing), converts the true distance to a noisy
LTE Timing Advance band (78.12 m steps, +-1 step uncertainty) and emits a CDR ping.
Vehicles passing an ALPR gantry in its direction of travel produce plate reads
(8 % missed, 3 % misread with OCR-confusable characters).

Outputs data/generated/*.csv (+ MANIFEST.json with SHA-256) and data/ground_truth/
corridor_answer_key.json + gps_truth.csv, then COPYs pings/reads into PostGIS
(the trg_ta_ring trigger builds each ta_ring_geom with ST_Difference).
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import random
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import psycopg
from shapely import wkt as shp_wkt
from shapely.geometry import LineString, Point
from shapely.ops import substring, transform

sys.path.insert(0, str(Path(__file__).resolve().parent))
from corridor_common import DIRS, DSN, PLACES, TA_STEP_M, TO_UTM, TO_WGS, make_imei, sid  # noqa: E402

TZ = ZoneInfo("America/Toronto")
START = datetime(2026, 10, 5, tzinfo=TZ)
DAYS = 14
END = START + timedelta(days=DAYS)
ROOT = Path(__file__).resolve().parents[1]
CONFUSABLE = {"0": "O", "O": "0", "8": "B", "B": "8", "1": "I", "I": "1", "5": "S", "S": "5", "2": "Z", "Z": "2"}
AREA = {"WIN": "519", "CHA": "226", "LON": "519", "WDS": "548", "KIT": "226", "GUE": "519",
        "MIL": "905", "MIS": "289", "TOR": "416"}


# ------------------------------------------------------------- network ------
class Network:
    def __init__(self, cur):
        cur.execute("SELECT highway_num, ST_AsText(ST_LineMerge(geom)) FROM gis_infrastructure.road_network")
        self.lines: dict[str, LineString] = {}
        for h, w in cur.fetchall():
            g = transform(TO_UTM.transform, shp_wkt.loads(w))
            self.lines[h] = g if isinstance(g, LineString) else max(g.geoms, key=lambda x: x.length)
        l401 = self.lines["401"]
        self.ch = {c: l401.project(Point(TO_UTM.transform(lon, lat))) for c, (_, lon, lat) in PLACES.items() if c != "GUE"}
        self.j6 = l401.project(Point(self.lines["6"].coords[0])) if "6" in self.lines else None
        if "403" in self.lines:
            self.j403w = l401.project(Point(self.lines["403"].coords[0]))
            self.j403e = l401.project(Point(self.lines["403"].coords[-1]))
        cur.execute("SELECT gantry_id, highway_num, direction, chainage_m FROM gis_infrastructure.alpr_gantries")
        self.gantries = cur.fetchall()

    def route(self, a: str, b: str, rng: random.Random) -> list[tuple[str, float, float]]:
        """Return [(highway, ch_from, ch_to), ...] in travel order."""
        if a == b:
            return []
        if b == "GUE":
            return self.route(a, "_J6", rng) + [("6", 0.0, self.lines["6"].length)]
        if a == "GUE":
            return [("6", self.lines["6"].length, 0.0)] + self.route("_J6", b, rng)
        ca = self.j6 if a == "_J6" else self.ch[a]
        cb = self.j6 if b == "_J6" else self.ch[b]
        lo, hi = min(ca, cb), max(ca, cb)
        if "403" in self.lines and lo < self.j403w and hi > self.j403e and rng.random() < 0.3:
            l403 = self.lines["403"].length
            if ca < cb:
                return [("401", ca, self.j403w), ("403", 0.0, l403), ("401", self.j403e, cb)]
            return [("401", ca, self.j403e), ("403", l403, 0.0), ("401", self.j403w, cb)]
        return [("401", ca, cb)]

    def geometry(self, legs) -> LineString:
        coords = []
        for hwy, c0, c1 in legs:
            seg = substring(self.lines[hwy], c0, c1)
            pts = list(seg.coords)
            coords.extend(pts if not coords else pts[1:])
        return LineString(coords)

    def gantry_passes(self, legs):
        """Yield (gantry_id, distance_along_route) for gantries crossed in direction of travel."""
        offset = 0.0
        for hwy, c0, c1 in legs:
            inc = c1 > c0
            d = DIRS[hwy][0] if inc else DIRS[hwy][1]
            for gid, gh, gd, gch in self.gantries:
                if gh == hwy and gd == d and min(c0, c1) < gch < max(c0, c1):
                    yield gid, offset + abs(gch - c0)
            offset += abs(c1 - c0)


# ------------------------------------------------------------- towers -------
class TowerIndex:
    def __init__(self, cur):
        cur.execute("""SELECT tower_id, ST_X(site_geom), ST_Y(site_geom), azimuth_deg, beamwidth_deg, max_radius_m
                       FROM gis_infrastructure.cell_towers""")
        rows = cur.fetchall()
        self.ids = np.array([r[0] for r in rows])
        lon, lat = np.array([r[1] for r in rows]), np.array([r[2] for r in rows])
        self.x, self.y = TO_UTM.transform(lon, lat)
        conv = np.degrees(np.arctan(np.tan(np.radians(lon + 81.0)) * np.sin(np.radians(lat))))
        self.grid_az = np.array([r[3] for r in rows]) - conv          # same convention as fn_sector_wedge
        self.half_bw = np.array([r[4] for r in rows]) / 2.0
        self.radius = np.array([r[5] for r in rows])

    def serve(self, px: np.ndarray, py: np.ndarray, rng: np.random.Generator, cell: float = 4000.0):
        """Return (tower_idx or -1, distance_m) per point: nearest sector whose wedge covers the
        point (20 % second-nearest). A uniform grid index limits each point to nearby sectors, so
        this scales to tens of thousands of real ISED sectors."""
        best = np.full(len(px), -1)
        dist = np.zeros(len(px))
        k = int(np.ceil(self.radius.max() / cell))
        tcx, tcy = np.floor(self.x / cell).astype(int), np.floor(self.y / cell).astype(int)
        grid: dict[tuple[int, int], list[int]] = {}
        for i, key in enumerate(zip(tcx.tolist(), tcy.tolist())):
            grid.setdefault(key, []).append(i)
        pcx, pcy = np.floor(px / cell).astype(int), np.floor(py / cell).astype(int)
        keys, inv = np.unique(np.stack([pcx, pcy], 1), axis=0, return_inverse=True)
        inv = inv.ravel()
        draws = rng.random(len(px))
        for gi, (cx, cy) in enumerate(keys):
            cand = [t for dx_ in range(-k, k + 1) for dy_ in range(-k, k + 1) for t in grid.get((cx + dx_, cy + dy_), ())]
            pts = np.nonzero(inv == gi)[0]
            if not cand:
                continue
            c = np.array(cand)
            dx = px[pts, None] - self.x[None, c]
            dy = py[pts, None] - self.y[None, c]
            d = np.hypot(dx, dy)
            bearing = np.degrees(np.arctan2(dx, dy))
            diff = np.abs((bearing - self.grid_az[None, c] + 180.0) % 360.0 - 180.0)
            # 0.995 radius margin keeps points inside the segmented arc of the polygon.
            ok = (diff <= self.half_bw[None, c] - 0.25) & (d <= self.radius[None, c] * 0.995)
            dm = np.where(ok, d, np.inf)
            order = np.argsort(dm, axis=1)[:, :2] if dm.shape[1] > 1 else np.zeros((len(pts), 2), dtype=int)
            rows = np.arange(len(pts))
            first, second = order[:, 0], order[:, 1]
            pick = np.where((draws[pts] < 0.2) & np.isfinite(dm[rows, second]), second, first)
            valid = np.isfinite(dm[rows, pick])
            best[pts] = np.where(valid, c[pick], -1)
            dist[pts] = np.where(valid, dm[rows, pick], 0)
        return best, dist


# ------------------------------------------------------------- actors -------
@dataclass
class Device:
    device_id: str
    imei: str
    sims: list[tuple[datetime, str]]        # (active_from, msisdn) sorted
    role: str
    mean_gap_min: float

    def msisdn_at(self, ts: datetime) -> str:
        cur = self.sims[0][1]
        for t, m in self.sims:
            if ts >= t:
                cur = m
        return cur


@dataclass
class Vehicle:
    vehicle_id: str
    plate: str
    home: str
    role: str
    devices: list[Device] = field(default_factory=list)


class Sim:
    def __init__(self, cur, seed: int):
        self.rng = random.Random(seed)
        self.nrng = np.random.default_rng(seed)
        self.net = Network(cur)
        self.towers = TowerIndex(cur)
        self.used_msisdn: set[str] = set()
        self.used_plate: set[str] = set()
        self.events: list[tuple] = []        # (ts, device, x, y, vehicle_id|None)
        self.alpr: list[dict] = []
        self.trips: list[dict] = []
        self.stays: list[dict] = []          # where/when each vehicle stopped (drives scenario CAD calls)

    def msisdn(self, city: str) -> str:
        for ac in [AREA[city], "647", "437", "905", "289", "519", "226", "548"]:
            free = [f"+1{ac}55501{n:02d}" for n in range(100) if f"+1{ac}55501{n:02d}" not in self.used_msisdn]
            if free:
                m = self.rng.choice(free)
                self.used_msisdn.add(m)
                return m
        raise RuntimeError("fictional MSISDN pool exhausted")

    def plate(self) -> str:
        while True:
            p = "".join(self.rng.choices("ABCDEFGHJKLMNPRSTVWXYZ", k=4)) + "".join(self.rng.choices("0123456789", k=3))
            if p not in self.used_plate:
                self.used_plate.add(p)
                return p

    def device(self, did, city, role, gap, swap_at: datetime | None = None) -> Device:
        sims = [(START - timedelta(days=30), self.msisdn(city))]
        if swap_at:
            sims.append((swap_at, self.msisdn(city)))
        return Device(did, make_imei(self.rng), sims, role, gap)

    # -- build actors --------------------------------------------------------
    def build(self):
        r = self.rng
        homes = ["TOR", "MIS", "TOR", "TOR", "LON", "TOR", "MIS", "KIT", "WIN", "TOR"]   # SV03/SV04 convoy from TOR
        self.suspects: list[Vehicle] = []
        d = 0
        for i in range(10):
            v = Vehicle(f"SV{i + 1:02d}", self.plate(), homes[i], "SUSPECT")
            n_dev = 2 if i < 5 else 3
            for k in range(n_dev):
                d += 1
                swap = START + timedelta(days=r.randint(5, 9), hours=r.randint(0, 23)) if d in (2, 6) else None
                role = ("CLEAN" if k == 0 else "BURNER") if n_dev == 2 else "CREW"
                v.devices.append(self.device(f"SD{d:02d}", v.home, role, 3.0, swap))
            self.suspects.append(v)
        assert d == 25
        self.background: list[Vehicle] = []
        kinds = ["COMMUTER"] * 25 + ["LONGHAUL"] * 20 + ["LOCAL"] * 15
        b = 0
        for i, kind in enumerate(kinds):
            home = r.choice(["MIL", "MIS", "KIT", "GUE", "LON"]) if kind == "COMMUTER" else r.choice(list(PLACES))
            v = Vehicle(f"BV{i + 1:02d}", self.plate(), home, kind)
            n_dev = 2 if kind == "LONGHAUL" and i < 28 else 1      # 3 innocent couples
            for _ in range(n_dev):
                b += 1
                v.devices.append(self.device(f"BD{b:02d}", home, kind, 6.0))
            self.background.append(v)

    # -- event emitters --------------------------------------------------------
    def dwell(self, v: Vehicle, place: str, t0: datetime, t1: datetime, devices=None):
        if t1 <= t0:
            return
        _, lon, lat = PLACES[place]
        cx, cy = TO_UTM.transform(lon, lat)
        x, y = cx + self.rng.uniform(-2500, 2500), cy + self.rng.uniform(-2500, 2500)
        slon, slat = TO_WGS.transform(x, y)
        self.stays.append({"vehicle_id": v.vehicle_id, "role": v.role, "place": place, "lon": round(slon, 6), "lat": round(slat, 6),
                           "start_utc": t0.astimezone(timezone.utc).isoformat(), "end_utc": t1.astimezone(timezone.utc).isoformat(),
                           "devices": [d.device_id for d in (devices or v.devices)]})
        for dev in devices or v.devices:
            t = t0 + timedelta(minutes=self.rng.expovariate(1 / 50))
            while t < t1:
                self.events.append((t, dev, x + self.rng.gauss(0, 30), y + self.rng.gauss(0, 30), None))
                night = t.astimezone(TZ).hour < 6
                t += timedelta(minutes=self.rng.expovariate(1 / (180 if night else 55)))

    def drive(self, v: Vehicle, a: str, b: str, t0: datetime, speed_kmh: float, devices=None, legs=None) -> datetime:
        legs = legs or self.net.route(a, b, self.rng)
        if not legs:
            return t0
        line = self.net.geometry(legs)
        mps = speed_kmh / 3.6
        dur = line.length / mps
        t1 = t0 + timedelta(seconds=dur)
        for dev in devices or v.devices:
            t = t0 + timedelta(minutes=self.rng.expovariate(1 / dev.mean_gap_min))
            while t < t1:
                p = line.interpolate((t - t0).total_seconds() * mps)
                self.events.append((t, dev, p.x, p.y, v.vehicle_id))
                t += timedelta(minutes=self.rng.expovariate(1 / dev.mean_gap_min))
        for gid, dist in self.net.gantry_passes(legs):
            if self.rng.random() < 0.08:
                continue                     # missed read
            plate, conf = v.plate, min(99.9, max(70.0, self.rng.gauss(94, 3)))
            if self.rng.random() < 0.03:
                idx = [i for i, c in enumerate(plate) if c in CONFUSABLE]
                if idx:
                    i = self.rng.choice(idx)
                    plate, conf = plate[:i] + CONFUSABLE[plate[i]] + plate[i + 1:], self.rng.uniform(72, 86)
            ts = t0 + timedelta(seconds=dist / mps + self.rng.uniform(-2, 2))
            self.alpr.append({"read_id": sid("alpr", v.vehicle_id, gid, ts.isoformat()), "plate_number": plate,
                              "gantry_id": gid, "read_utc": ts.astimezone(timezone.utc).isoformat(),
                              "confidence_pct": round(conf, 1)})
        self.trips.append({"vehicle_id": v.vehicle_id, "from": a, "to": b, "depart_utc": t0.astimezone(timezone.utc).isoformat(),
                           "arrive_utc": t1.astimezone(timezone.utc).isoformat(),
                           "devices": [d.device_id for d in (devices or v.devices)],
                           "via": "+".join(sorted({h for h, _, _ in legs}))})
        return t1

    # -- schedules -------------------------------------------------------------
    def run_suspects(self):
        r = self.rng
        circuit = ["WIN", "LON", "KIT", "GUE", "MIS", "TOR", "MIL"]
        convoy_days = set(r.sample(range(DAYS), 6))
        convoy_plan: dict[int, tuple] = {}        # day -> (dest, depart, legs, speed), written by SV03
        for v in self.suspects:                   # SV03 is processed before SV04 (same home: TOR)
            t = START
            for day in range(DAYS):
                day0 = START + timedelta(days=day)
                if v.vehicle_id == "SV04" and day in convoy_plan:
                    dest, dep3, legs, spd = convoy_plan[day]
                    depart = max(dep3 + timedelta(minutes=r.uniform(2, 7)), t + timedelta(minutes=5))
                    self.dwell(v, v.home, t, depart)
                    arr = self.drive(v, v.home, dest, depart, spd * r.uniform(0.98, 1.02), None, legs)
                    back = arr + timedelta(hours=r.uniform(1.5, 3))
                    self.dwell(v, dest, arr, back)
                    t = self.drive(v, dest, v.home, back, r.gauss(104, 6))
                    continue
                convoy = v.vehicle_id == "SV03" and day in convoy_days
                if not convoy and r.random() > 0.8:
                    continue
                dest = r.choice([c for c in circuit if c != v.home])
                depart = day0 + timedelta(hours=r.choice([r.uniform(19, 23.5), r.uniform(12, 16)]))
                if depart < t:
                    if not convoy:
                        continue
                    depart = t + timedelta(minutes=30)
                devs = list(v.devices) if convoy else [dv for dv in v.devices if r.random() > 0.08]  # phone left home
                self.dwell(v, v.home, t, depart)
                spd = r.gauss(104, 6)
                legs = self.net.route(v.home, dest, r)
                if convoy:
                    convoy_plan[day] = (dest, depart, legs, spd)
                arr = self.drive(v, v.home, dest, depart, spd, devs, legs)
                stay = timedelta(hours=r.uniform(1, 4))
                self.dwell(v, dest, arr, arr + stay, devs)
                t = self.drive(v, dest, v.home, arr + stay, r.gauss(104, 6), devs)
                left = [dv for dv in v.devices if dv not in devs]
                if left:
                    self.dwell(v, v.home, depart, t, left)
            self.dwell(v, v.home, t, END)
        self.answer_convoy_days = sorted(convoy_plan)

    def run_background(self):
        r = self.rng
        for v in self.background:
            t = START
            for day in range(DAYS):
                day0 = START + timedelta(days=day)
                if v.role == "COMMUTER" and day0.weekday() < 5:
                    work = "TOR" if v.home in ("MIL", "MIS", "GUE") else r.choice(["MIS", "TOR"]) if v.home == "KIT" else "LON" if v.home != "LON" else "WDS"
                    dep = day0 + timedelta(hours=r.uniform(6.5, 8.5))
                    self.dwell(v, v.home, t, dep)
                    arr = self.drive(v, v.home, work, dep, r.gauss(95, 10))
                    back = day0 + timedelta(hours=r.uniform(16.5, 18.5))
                    self.dwell(v, work, arr, back)
                    t = self.drive(v, work, v.home, max(back, arr), r.gauss(95, 10))
                elif v.role == "LONGHAUL" and r.random() < 0.22:
                    dest = r.choice([c for c in PLACES if c != v.home])
                    dep = day0 + timedelta(hours=r.uniform(7, 20))
                    if dep < t:
                        continue
                    self.dwell(v, v.home, t, dep)
                    arr = self.drive(v, v.home, dest, dep, r.gauss(100, 10))
                    back = arr + timedelta(hours=r.uniform(2, 30))
                    self.dwell(v, dest, arr, back)
                    t = self.drive(v, dest, v.home, back, r.gauss(100, 10))
            self.dwell(v, v.home, t, END)

    # -- pings -----------------------------------------------------------------
    def pings(self):
        ev = [e for e in self.events if START <= e[0] < END]
        ev.sort(key=lambda e: (e[0], e[1].device_id))
        px, py = np.array([e[2] for e in ev]), np.array([e[3] for e in ev])
        idx, dist = self.towers.serve(px, py, self.nrng)
        noise = self.nrng.normal(0, 35, len(ev))
        out, truth, dropped = [], [], 0
        lon, lat = TO_WGS.transform(px, py)
        for i, (ts, dev, _, _, veh) in enumerate(ev):
            if idx[i] < 0:
                dropped += 1
                continue
            n = max(0, int((dist[i] + noise[i]) // TA_STEP_M))
            inner, outer = max(0, n - 1) * TA_STEP_M, (n + 2) * TA_STEP_M
            pid = sid("ping", dev.device_id, ts.isoformat(), i)
            etype = self.rng.choices(["DATA", "SMS", "VOICE"], [0.6, 0.25, 0.15])[0]
            out.append({"ping_id": pid, "msisdn": dev.msisdn_at(ts), "imei": dev.imei, "event_type": etype,
                        "ping_utc": ts.astimezone(timezone.utc).isoformat(), "tower_id": self.towers.ids[idx[i]],
                        "ta_inner_m": round(inner, 2), "ta_outer_m": round(outer, 2)})
            truth.append({"ping_id": pid, "device_id": dev.device_id, "vehicle_id": veh or "", "lon": round(lon[i], 6),
                          "lat": round(lat[i], 6), "true_dist_m": round(dist[i], 1)})
        return out, truth, dropped


def write_csv(path: Path, rows: list[dict]) -> tuple[str, int]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]), lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
    return hashlib.sha256(path.read_bytes()).hexdigest(), len(rows)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dsn", default=DSN)
    ap.add_argument("--seed", type=int, default=401)
    ap.add_argument("--no-load", action="store_true")
    args = ap.parse_args()

    with psycopg.connect(args.dsn) as conn, conn.cursor() as cur:
        sim = Sim(cur, args.seed)
    sim.build()
    sim.run_suspects()
    sim.run_background()
    pings, truth, dropped = sim.pings()
    sim.alpr.sort(key=lambda a: a["read_utc"])

    gen, gt = ROOT / "data" / "generated", ROOT / "data" / "ground_truth"
    files = {"investigative_events.cdr_pings": write_csv(gen / "cdr_pings.csv", pings),
             "investigative_events.alpr_reads": write_csv(gen / "alpr_reads.csv", sim.alpr)}
    write_csv(gt / "gps_truth.csv", truth)
    manifest = {"generator": "seed_corridor_movement.py/1.0.0", "seed": args.seed,
                "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "files": [{"table": t, "rows": n, "sha256": h} for t, (h, n) in files.items()]}
    manifest["dataset_sha256"] = hashlib.sha256("".join(f["sha256"] for f in manifest["files"]).encode()).hexdigest()
    (gen / "MANIFEST.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    def vinfo(v: Vehicle):
        return {"vehicle_id": v.vehicle_id, "plate": v.plate, "home": v.home, "role": v.role,
                "devices": [{"device_id": d.device_id, "imei": d.imei, "role": d.role,
                             "msisdns": [m for _, m in d.sims],
                             "sim_swap_utc": d.sims[1][0].astimezone(timezone.utc).isoformat() if len(d.sims) > 1 else None}
                            for d in v.devices]}
    key = {
        "seed": args.seed, "window_utc": [START.astimezone(timezone.utc).isoformat(), END.astimezone(timezone.utc).isoformat()],
        "suspect_vehicles": [vinfo(v) for v in sim.suspects],
        "background_vehicles": [vinfo(v) for v in sim.background],
        "cotraveler_groups": [[m for d in v.devices for _, m in d.sims] for v in sim.suspects],
        "convoy": {"vehicles": ["SV03", "SV04"], "days": sim.answer_convoy_days},
        "innocent_couples": [vinfo(v) for v in sim.background if len(v.devices) == 2],
        "trips": sim.trips, "stays": sim.stays, "pings_dropped_no_coverage": dropped, "dataset_sha256": manifest["dataset_sha256"],
    }
    (gt / "corridor_answer_key.json").write_text(json.dumps(key, indent=2), encoding="utf-8")
    print(f"pings={len(pings)} (dropped {dropped} without coverage)  alpr_reads={len(sim.alpr)}  trips={len(sim.trips)}")
    print(f"dataset_sha256={manifest['dataset_sha256']}")

    if args.no_load:
        return 0
    with psycopg.connect(args.dsn) as conn, conn.cursor() as cur:
        cur.execute("TRUNCATE investigative_events.cdr_pings, investigative_events.alpr_reads")
        for table, fname in (("investigative_events.cdr_pings", "cdr_pings.csv"),
                             ("investigative_events.alpr_reads", "alpr_reads.csv")):
            path = gen / fname
            header = path.open(encoding="utf-8").readline().strip()
            with cur.copy(f"COPY {table} ({header}) FROM STDIN WITH (FORMAT csv, HEADER true)") as cp:
                with path.open("rb") as fh:
                    while chunk := fh.read(1 << 16):
                        cp.write(chunk)
            cur.execute(f"SELECT count(*) FROM {table}")
            print(f"  loaded {cur.fetchone()[0]:>7}  {table}")
        cur.execute("ANALYZE investigative_events.cdr_pings; ANALYZE investigative_events.alpr_reads;")
    return 0


if __name__ == "__main__":
    sys.exit(main())
