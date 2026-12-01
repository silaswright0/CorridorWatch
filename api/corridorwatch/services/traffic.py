"""Toronto Police traffic collisions (open data): Gi* collision hot spots, hour x day patterns, and the
killed-or-seriously-injured (KSI) breakdown from the TPS KSI person-level file."""
from __future__ import annotations

from functools import lru_cache

import numpy as np
from fastapi import HTTPException
from sqlalchemy import text

from ..db import engine
from .stats import bh_fdr, gi_class, gi_star, hot_areas, study_area_sql

KINDS = {"all": "true", "injury": "injury", "pedestrian": "pedestrian", "bicycle": "bicycle", "ftr": "fail_to_remain",
         "fatal": "fatalities > 0", "motorcycle": "motorcycle"}
DOW = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def _loaded(c) -> None:
    if not c.execute(text("SELECT EXISTS (SELECT 1 FROM investigative_events.traffic_collisions)")).scalar_one():
        raise HTTPException(409, "traffic collisions not loaded (scripts/load_analyst_data.py --collisions ... --ksi ...)")


@lru_cache(maxsize=16)
def hotspots(kind: str = "all", cell_m: float = 500, band_m: float = 750) -> dict:
    if kind not in KINDS:
        raise HTTPException(422, f"kind must be one of {sorted(KINDS)}")
    with engine().connect() as c:
        _loaded(c)
        area, label = study_area_sql(c)
        if label.startswith("convex"):
            area = ("SELECT ST_ConvexHull(ST_Collect(ST_Transform(geom, 26917))) AS g FROM investigative_events.traffic_collisions "
                    "WHERE geom IS NOT NULL")
        lo, hi = c.execute(text("SELECT min(occ_local_date), max(occ_local_date) FROM investigative_events.traffic_collisions")).one()
        rows = c.execute(text(f"""
            WITH area AS ({area}),
            pts AS (SELECT ST_Transform(geom, 26917) g, injury, fatalities, pedestrian, bicycle
                    FROM investigative_events.traffic_collisions WHERE geom IS NOT NULL AND {KINDS[kind]}),
            cnt AS MATERIALIZED (SELECT floor(ST_X(g) / :c)::int i, floor(ST_Y(g) / :c)::int j, count(*) n,
                           count(*) FILTER (WHERE injury) inj, count(*) FILTER (WHERE fatalities > 0) fat,
                           count(*) FILTER (WHERE pedestrian) ped, count(*) FILTER (WHERE bicycle) bike FROM pts GROUP BY 1, 2),
            grid AS MATERIALIZED (SELECT s.i, s.j, s.geom FROM area, ST_SquareGrid(:c, area.g) s WHERE ST_Intersects(s.geom, area.g))
            SELECT grid.i, grid.j, coalesce(n, 0) n, coalesce(inj, 0) inj, coalesce(fat, 0) fat, coalesce(ped, 0) ped,
                   coalesce(bike, 0) bike, ST_X(ST_Centroid(grid.geom)) x, ST_Y(ST_Centroid(grid.geom)) y,
                   ST_X(ST_Transform(ST_Centroid(grid.geom), 4326)) lon, ST_Y(ST_Transform(ST_Centroid(grid.geom), 4326)) lat,
                   ST_AsGeoJSON(ST_Transform(grid.geom, 4326), 5)::json geometry
            FROM grid LEFT JOIN cnt USING (i, j)"""), {"c": cell_m}).mappings().all()
    xy = np.array([[r["x"], r["y"]] for r in rows])
    v = np.array([r["n"] for r in rows], float)
    z, p = gi_star(v, xy, band_m)
    q = bh_fdr(p)
    cells = [{"i": r["i"], "j": r["j"], "count": int(r["n"]), "injury": int(r["inj"]), "fatal": int(r["fat"]),
              "ped": int(r["ped"]), "bike": int(r["bike"]), "lon": r["lon"], "lat": r["lat"], "z": round(float(zi), 3),
              "p": float(pi), "q": float(qi), "class": gi_class(zi, qi), "geometry": r["geometry"]}
             for r, zi, pi, qi in zip(rows, z, p, q)]
    hot = [x for x in cells if x["class"].startswith("Hot")]
    return {"kind": kind, "window": [str(lo), str(hi)], "cells": cells, "areas": hot_areas(cells),
            "summary": {"cells": len(cells), "incidents": int(v.sum()), "fdr_q_lt_05": int((q < 0.05).sum()),
                        "raw_p_lt_05": int((p < 0.05).sum()), "hot_cells": len(hot),
                        "hot_cells_share_of_incidents": round(float(sum(x["count"] for x in hot)) / max(float(v.sum()), 1), 3),
                        "hot_cells_share_of_area": round(len(hot) / max(len(cells), 1), 3),
                        "cell_m": cell_m, "band_m": band_m, "study_area": label}}


@lru_cache(maxsize=2)
def summary() -> dict:
    with engine().connect() as c:
        _loaded(c)
        lo, hi, n = c.execute(text("SELECT min(occ_local_date), max(occ_local_date), count(*) FROM investigative_events.traffic_collisions")).one()
        t = c.execute(text("""SELECT count(*) FILTER (WHERE fatalities > 0) fatal, count(*) FILTER (WHERE injury) injury,
                                     count(*) FILTER (WHERE property_damage) pd, count(*) FILTER (WHERE fail_to_remain) ftr,
                                     count(*) FILTER (WHERE pedestrian) ped, count(*) FILTER (WHERE bicycle) bike,
                                     count(*) FILTER (WHERE motorcycle) moto, count(*) FILTER (WHERE geom IS NULL) no_location
                              FROM investigative_events.traffic_collisions""")).mappings().one()
        dh = c.execute(text("""SELECT occ_dow, occ_local_hour, count(*) FROM investigative_events.traffic_collisions
                               WHERE occ_dow IS NOT NULL AND occ_local_hour IS NOT NULL GROUP BY 1, 2""")).all()
        div = c.execute(text("""SELECT division, count(*) FROM investigative_events.traffic_collisions
                                WHERE division IS NOT NULL GROUP BY 1 ORDER BY 2 DESC""")).all()
        k_lo, k_hi, k_n = c.execute(text("""SELECT min(occ_local_date), max(occ_local_date), count(*) FROM investigative_events.ksi_persons
                                            WHERE injury IN ('Fatal', 'Major')""")).one()
        years = c.execute(text("""SELECT extract(year FROM occ_local_date)::int y, count(*) FILTER (WHERE injury = 'Fatal'),
                                         count(*) FILTER (WHERE injury = 'Major') FROM investigative_events.ksi_persons
                                  WHERE injury IN ('Fatal', 'Major') GROUP BY 1 ORDER BY 1""")).all()
        inv = c.execute(text("""SELECT coalesce(invtype, 'Unknown'), count(*) FILTER (WHERE injury = 'Fatal'),
                                       count(*) FILTER (WHERE injury = 'Major') FROM investigative_events.ksi_persons
                                WHERE injury IN ('Fatal', 'Major') GROUP BY 1 ORDER BY count(*) DESC""")).all()
        fac = c.execute(text("""SELECT count(*) FILTER (WHERE speeding), count(*) FILTER (WHERE ag_driv),
                                       count(*) FILTER (WHERE redlight), count(*) FILTER (WHERE alcohol)
                                FROM investigative_events.ksi_persons WHERE injury IN ('Fatal', 'Major')""")).one()
        light = c.execute(text("""SELECT coalesce(light, 'Unknown'), count(*) FROM investigative_events.ksi_persons
                                  WHERE injury IN ('Fatal', 'Major') GROUP BY 1 ORDER BY 2 DESC""")).all()
    m = [[0] * 24 for _ in range(7)]
    for d, h, cnt in dh:
        m[d - 1][h] = cnt
    k = max(k_n, 1)
    return {"window": [str(lo), str(hi)], "collisions": n,
            "by_type": {"Property damage": t["pd"], "Injury": t["injury"], "Fail to remain": t["ftr"], "Pedestrian": t["ped"],
                        "Cyclist": t["bike"], "Motorcycle": t["moto"], "Fatal": t["fatal"]},
            "no_location": t["no_location"], "dow_hour": m, "dow_labels": DOW,
            "by_division": [{"key": a, "count": b, "share": round(b / n, 4)} for a, b in div],
            "ksi": {"window": [str(k_lo), str(k_hi)], "persons": k_n,
                    "by_year": [{"year": y, "fatal": f, "major": mj} for y, f, mj in years],
                    "by_invtype": [{"key": a, "fatal": f, "major": mj} for a, f, mj in inv],
                    "by_factor": [{"key": lab, "count": v, "share": round(v / k, 4)} for lab, v in
                                  zip(["Speeding", "Aggressive / distracted", "Red light", "Alcohol"], fac)],
                    "by_light": [{"key": a, "count": b, "share": round(b / k, 4)} for a, b in light]}}
