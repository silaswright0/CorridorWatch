#!/usr/bin/env python3
"""Re-measure the co-traveler thresholds and the CAD correlation against the synthetic answer key
(data/ground_truth/corridor_answer_key.json) and write docs/calibration.json (cited in METHODOLOGY.md).

  * Co-travel: precision / recall / F1 of GET /spatial/cotravelers over a grid of (min_towers,
    min_municipalities, min_days); truth = handsets in the same vehicle (suspects + innocent couples)
    plus the SV03/SV04 convoy cross-pairs.
  * CAD: precision / recall of GET /spatial/cad-correlate per scenario vehicle over a grid of
    (minutes, metres), and of the caller-plate flag.
Runs the API in-process (FastAPI TestClient) as supervisor_01.
"""
from __future__ import annotations

import itertools
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "api"))

from fastapi.testclient import TestClient  # noqa: E402

from corridorwatch.main import app  # noqa: E402


def truth_pairs(key: dict) -> set[tuple[str, str]]:
    out = set()
    for v in key["suspect_vehicles"] + key["background_vehicles"]:
        out |= {tuple(sorted(p)) for p in itertools.combinations([d["imei"] for d in v["devices"]], 2)}
    sv = {v["vehicle_id"]: v for v in key["suspect_vehicles"]}
    out |= {tuple(sorted((a["imei"], b["imei"]))) for a in sv["SV03"]["devices"] for b in sv["SV04"]["devices"]}
    return out


def prf(tp: int, fp: int, fn: int) -> dict:
    p = tp / (tp + fp) if tp + fp else 0.0
    r = tp / (tp + fn) if tp + fn else 0.0
    return {"tp": tp, "fp": fp, "fn": fn, "precision": round(p, 3), "recall": round(r, 3),
            "f1": round(2 * p * r / (p + r), 3) if p + r else 0.0}


def main() -> int:
    key = json.loads((ROOT / "data/ground_truth/corridor_answer_key.json").read_text(encoding="utf-8"))
    c = TestClient(app, headers={"X-Analyst-Id": "supervisor_01"})
    truth = truth_pairs(key)
    co = []
    t0 = time.time()
    for mt, mm, md in itertools.product((4, 8, 12, 16, 20), (1, 2, 3), (1, 2)):
        r = c.get("/spatial/cotravelers", params={"min_towers": mt, "min_municipalities": mm, "min_days": md, "limit": 2000})
        found = {(x["imei_a"], x["imei_b"]) for x in r.json()["results"]}
        co.append({"min_towers": mt, "min_municipalities": mm, "min_days": md, "pairs": len(found),
                   **prf(len(found & truth), len(found - truth), len(truth - found))})
        print(f"  co-travel {mt:>2}/{mm}/{md}: {co[-1]}")
    dev = {d["device_id"]: d for v in key["suspect_vehicles"] for d in v["devices"]}
    plates = {v["vehicle_id"]: v["plate"] for v in key["suspect_vehicles"]}
    by_v: dict[str, list] = {}
    for e in key["scenario_cad"]:
        by_v.setdefault(e["vehicle_id"], []).append(e)
    cad = []
    for minutes, meters in itertools.product((30, 60, 120, 240), (150, 300, 600)):
        tp = fp = fn = 0
        ptp = pfp = 0
        for vid, evs in by_v.items():
            want = {e["cad_id"] for e in evs}
            res = c.get(f"/spatial/cad-correlate/{dev[evs[0]['devices'][0]]['imei']}",
                        params={"minutes": minutes, "meters": meters, "plate": plates[vid]}).json()["results"]
            got = {x["cad_id"] for x in res}
            tp, fp, fn = tp + len(want & got), fp + len(got - want), fn + len(want - got)
            for x in res:
                if x["plate_match"]:
                    ptp, pfp = ptp + (x["cad_id"] in want), pfp + (x["cad_id"] not in want)
        cad.append({"minutes": minutes, "meters": meters, **prf(tp, fp, fn), "plate_flag_tp": ptp, "plate_flag_fp": pfp})
        print(f"  CAD ±{minutes} min / {meters} m: {cad[-1]}")
    out = {"measured_at": time.strftime("%Y-%m-%d %H:%M:%S"), "seconds": round(time.time() - t0, 1),
           "truth_pairs": len(truth), "scenario_cad_calls": len(key["scenario_cad"]), "cotravel": co, "cad": cad,
           "defaults": {"cotravel": next(x for x in co if (x["min_towers"], x["min_municipalities"], x["min_days"]) == (12, 3, 2)),
                        "cad": next(x for x in cad if (x["minutes"], x["meters"]) == (120, 300))}}
    (ROOT / "docs").mkdir(exist_ok=True)
    (ROOT / "docs/calibration.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
    print("defaults:", json.dumps(out["defaults"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
