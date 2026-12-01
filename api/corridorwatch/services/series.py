"""Crime series / MO detection and victim-target profiles over the real TPS occurrences.

Series: a space-time-MO generalisation of ST-DBSCAN (Birant & Kut 2007). Two incidents are
neighbours only if they share offence detail and premises type (the MO keys) AND are within
`eps_m` metres, `eps_days` days and `eps_hours` clock hours (circular) of each other. DBSCAN then
runs on the combined normalised distance max(ds/eps_m, dt/eps_days, dh/eps_hours) with eps = 1.
Each cluster is scored against the background rate: the expected count of the same MO inside the
cluster's space-time cylinder under a homogeneous-in-time Poisson process, giving a p-value. Only
clusters that are unlikely by chance (BH-FDR q < alpha) are reported as likely series.
"""
from __future__ import annotations

from datetime import date
from functools import lru_cache

import numpy as np
from scipy import sparse, stats
from scipy.spatial import cKDTree
from sqlalchemy import text

from ..db import engine
from .stats import bh_fdr

DOW = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def st_mo_dbscan(xy: np.ndarray, t_days: np.ndarray, hour: np.ndarray, mo: np.ndarray, eps_m: float, eps_days: float,
                 eps_hours: float, min_samples: int) -> np.ndarray:
    """Cluster labels (-1 = noise). `mo` is an integer MO key per incident."""
    from sklearn.cluster import DBSCAN
    n = len(xy)
    if n == 0:
        return np.array([], int)
    tree = cKDTree(xy)
    pairs = tree.query_pairs(eps_m, output_type="ndarray")
    if len(pairs):
        i, j = pairs[:, 0], pairs[:, 1]
        keep = mo[i] == mo[j]
        dt = np.abs(t_days[i] - t_days[j])
        dh = np.abs(hour[i] - hour[j])
        dh = np.minimum(dh, 24 - dh)
        keep &= (dt <= eps_days) & (dh <= eps_hours)
        i, j = i[keep], j[keep]
        ds = np.linalg.norm(xy[i] - xy[j], axis=1)
        d = np.maximum.reduce([ds / eps_m, dt[keep] / eps_days, dh[keep] / max(eps_hours, 1e-9)])
        d = np.maximum(d, 1e-6)                           # explicit zeros would vanish from the sparse matrix
    else:
        i = j = np.array([], int)
        d = np.array([], float)
    from sklearn.neighbors import sort_graph_by_row_values
    D = sparse.coo_matrix((np.r_[d, d], (np.r_[i, j], np.r_[j, i])), shape=(n, n)).tocsr()
    D = sort_graph_by_row_values(D, warn_when_not_sorted=False)
    return DBSCAN(eps=1.0, min_samples=min_samples, metric="precomputed").fit_predict(D)


@lru_cache(maxsize=16)
def detect_series(d0: date, d1: date, offence: str | None = None, eps_m: float = 400, eps_days: float = 10,
                  eps_hours: float = 3, min_samples: int = 4, alpha: float = 0.05, emerging_days: int = 21) -> dict:
    with engine().connect() as c:
        rows = c.execute(text("""
            SELECT occ_id, offence_type, coalesce(offence_detail, offence_type) AS detail, coalesce(premises_type, 'Unknown') AS premises,
                   division, neighbourhood, occ_local_date, coalesce(occ_local_hour, 12) AS hr,
                   ST_X(ST_Transform(geom, 26917)) AS x, ST_Y(ST_Transform(geom, 26917)) AS y,
                   ST_X(geom) AS lon, ST_Y(geom) AS lat
            FROM investigative_events.occurrences
            WHERE occ_local_date >= :d0 AND occ_local_date < :d1
              AND (CAST(:o AS text) IS NULL OR offence_type = CAST(:o AS text))"""),
                         {"d0": d0, "d1": d1, "o": offence}).mappings().all()
    if not rows:
        return {"series": [], "params": {}}
    xy = np.array([[r["x"], r["y"]] for r in rows])
    base = min(r["occ_local_date"] for r in rows)
    t = np.array([(r["occ_local_date"] - base).days + r["hr"] / 24 for r in rows])
    hr = np.array([r["hr"] for r in rows], float)
    keys = {}
    mo = np.array([keys.setdefault((r["detail"], r["premises"]), len(keys)) for r in rows])
    labels = st_mo_dbscan(xy, t, hr, mo, eps_m, eps_days, eps_hours, min_samples)
    span_total = max(1.0, float(t.max() - t.min()) + 1)
    trees = {k: cKDTree(xy[mo == k]) for k in np.unique(mo)}
    last_day = max(r["occ_local_date"] for r in rows)
    out = []
    for lab in sorted(set(labels) - {-1}):
        idx = np.where(labels == lab)[0]
        k = mo[idx[0]]
        cx, cy = xy[idx].mean(axis=0)
        radius = max(float(np.linalg.norm(xy[idx] - [cx, cy], axis=1).max()), eps_m / 2)
        span = float(t[idx].max() - t[idx].min()) + 1
        # Background: incidents of this MO within `radius` of the centre over the whole period, spread
        # uniformly in time. Expected count in the cluster's window = local yearly count * span / total.
        local = len(trees[k].query_ball_point([cx, cy], radius))
        expected = max(local * span / span_total, 1e-3)
        # Under H0 (no space-time interaction) each of the `local` incidents falls in the window with
        # probability span / total, so the members are a Binomial(local, span/total) tail event.
        p = float(stats.binom.sf(len(idx) - 1, local, min(1.0, span / span_total)))
        dates = sorted(rows[i]["occ_local_date"] for i in idx)
        hours = [int(hr[i]) for i in idx]
        out.append({
            "series_id": f"S{lab + 1:03d}", "offence": rows[idx[0]]["offence_type"], "detail": rows[idx[0]]["detail"],
            "premises": rows[idx[0]]["premises"], "incidents": int(len(idx)), "first_date": dates[0].isoformat(),
            "last_date": dates[-1].isoformat(), "span_days": int(round(span)), "radius_m": round(radius),
            "centroid": [round(float(np.mean([rows[i]["lon"] for i in idx])), 5),
                         round(float(np.mean([rows[i]["lat"] for i in idx])), 5)],
            "divisions": sorted({rows[i]["division"] for i in idx if rows[i]["division"]}),
            "neighbourhoods": sorted({rows[i]["neighbourhood"] for i in idx if rows[i]["neighbourhood"]}),
            "hour_mode": int(np.bincount(hours, minlength=24).argmax()), "hours": hours,
            "background_in_radius": int(local), "expected_in_window": round(expected, 2), "p": p,
            "emerging": (last_day - dates[-1]).days <= emerging_days,
            "members": [{"occ_id": rows[i]["occ_id"], "date": rows[i]["occ_local_date"].isoformat(), "hour": int(hr[i]),
                         "lon": rows[i]["lon"], "lat": rows[i]["lat"]} for i in idx],
        })
    q = bh_fdr(np.array([s["p"] for s in out])) if out else np.array([])
    for s, qi in zip(out, q):
        s["q"] = float(qi)
        s["likely_series"] = bool(qi < alpha)
    out.sort(key=lambda s: (not s["likely_series"], s["q"], -s["incidents"]))
    return {"params": {"start": d0.isoformat(), "end": d1.isoformat(), "offence": offence, "eps_m": eps_m,
                       "eps_days": eps_days, "eps_hours": eps_hours, "min_samples": min_samples, "alpha": alpha,
                       "mo_keys": ["offence detail", "premises type"], "emerging_days": emerging_days},
            "incidents_scanned": len(rows), "clusters": len(out), "likely_series": sum(s["likely_series"] for s in out),
            "emerging": sum(s["likely_series"] and s["emerging"] for s in out), "data_last_date": last_day.isoformat(),
            "series": out}


@lru_cache(maxsize=64)
def profiles(offence: str | None, d0: date, d1: date, division: str | None = None, hood: int | None = None) -> dict:
    """Victim / target profiles: premises and offence-detail frequencies, premises x time-of-day,
    day-of-week x hour, and the top divisions / neighbourhoods."""
    w = """WHERE occ_local_date >= :d0 AND occ_local_date < :d1
             AND (CAST(:o AS text) IS NULL OR offence_type = CAST(:o AS text))
             AND (CAST(:dv AS text) IS NULL OR division = CAST(:dv AS text))
             AND (CAST(:h AS int) IS NULL OR hood_158 = CAST(:h AS int))"""
    p = {"d0": d0, "d1": d1, "o": offence, "dv": division, "h": hood}
    T = "investigative_events.occurrences"
    with engine().connect() as c:
        n = c.execute(text(f"SELECT count(*) FROM {T} {w}"), p).scalar_one()
        prem = c.execute(text(f"SELECT coalesce(premises_type,'Unknown') k, count(*) n FROM {T} {w} GROUP BY 1 ORDER BY 2 DESC"), p).all()
        det = c.execute(text(f"SELECT coalesce(offence_detail,offence_type) k, count(*) n FROM {T} {w} GROUP BY 1 ORDER BY 2 DESC LIMIT 12"), p).all()
        band = c.execute(text(f"""SELECT coalesce(premises_type,'Unknown') k,
                 CASE WHEN occ_local_hour < 6 THEN '00-06' WHEN occ_local_hour < 12 THEN '06-12'
                      WHEN occ_local_hour < 18 THEN '12-18' ELSE '18-24' END b, count(*) n
                 FROM {T} {w} GROUP BY 1, 2"""), p).all()
        dh = c.execute(text(f"SELECT extract(isodow FROM occ_local_date)::int d, occ_local_hour h, count(*) n FROM {T} {w} "
                            "AND occ_local_hour IS NOT NULL GROUP BY 1, 2"), p).all()
        divs = c.execute(text(f"SELECT division k, count(*) n FROM {T} {w} GROUP BY 1 ORDER BY 2 DESC"), p).all()
        hoods = c.execute(text(f"SELECT neighbourhood k, count(*) n FROM {T} {w} GROUP BY 1 ORDER BY 2 DESC LIMIT 15"), p).all()
        monthly = c.execute(text(f"SELECT to_char(occ_local_date, 'YYYY-MM') k, count(*) n FROM {T} {w} GROUP BY 1 ORDER BY 1"), p).all()
    bands = ["00-06", "06-12", "12-18", "18-24"]
    pb = {}
    for k, b, cnt in band:
        pb.setdefault(k, dict.fromkeys(bands, 0))[b] = cnt
    mat = [[0] * 24 for _ in range(7)]
    for d, h, cnt in dh:
        mat[d - 1][h] = cnt
    f = lambda rs: [{"key": k, "count": v, "share": round(v / n, 4) if n else 0} for k, v in rs]   # noqa: E731
    return {"filters": {"offence": offence, "start": d0.isoformat(), "end": d1.isoformat(), "division": division, "hood": hood},
            "incidents": n, "premises": f(prem), "offence_detail": f(det),
            "premises_by_time": [{"premises": k, **v} for k, v in sorted(pb.items(), key=lambda kv: -sum(kv[1].values()))],
            "time_bands": bands, "dow_hour": mat, "dow_labels": DOW, "divisions": f(divs), "neighbourhoods": f(hoods),
            "monthly": f(monthly)}
