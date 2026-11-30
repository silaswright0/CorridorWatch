"""Crime-analysis statistics: Getis-Ord Gi*, Knox near-repeat test, Moran's I, FDR, weekly forecasts.

The numerical cores are pure functions over numpy arrays (unit-tested on planted patterns); the
`*_from_db` wrappers pull public TPS open data through the cw_reader connection. Metric work is in
UTM 17N (EPSG:26917), transformed in PostGIS.
"""
from __future__ import annotations

import math
import warnings
from dataclasses import dataclass
from datetime import date, timedelta
from functools import lru_cache

import numpy as np
from scipy import sparse, stats
from scipy.spatial import cKDTree
from sqlalchemy import Connection, text

from ..db import engine


# ------------------------------------------------------------------ FDR -----
def bh_fdr(p: np.ndarray) -> np.ndarray:
    """Benjamini-Hochberg adjusted p-values (q-values), monotone, capped at 1."""
    p = np.asarray(p, float)
    n = p.size
    if n == 0:
        return p
    order = np.argsort(p)
    ranked = p[order] * n / np.arange(1, n + 1)
    q = np.minimum.accumulate(ranked[::-1])[::-1]
    out = np.empty(n)
    out[order] = np.minimum(q, 1.0)
    return out


# ---------------------------------------------------------------- Gi* -------
def gi_star(values: np.ndarray, xy: np.ndarray, band_m: float) -> tuple[np.ndarray, np.ndarray]:
    """Getis-Ord Gi* (Ord & Getis 1995) with binary distance-band weights that include the cell itself.
    Returns (z, two-sided p). Gi* is already a z-score under the normality approximation."""
    x = np.asarray(values, float)
    n = x.size
    tree = cKDTree(xy)
    W = tree.sparse_distance_matrix(tree, band_m, output_type="coo_matrix")
    W = sparse.csr_matrix((np.ones_like(W.data), (W.row, W.col)), shape=(n, n))
    W = W + sparse.identity(n, format="csr")              # sparse_distance_matrix drops the zero self-distance
    W.data[:] = 1.0
    xbar = x.mean()
    s = math.sqrt(max((x ** 2).mean() - xbar ** 2, 1e-12))
    wsum = np.asarray(W.sum(axis=1)).ravel()
    w2sum = np.asarray(W.multiply(W).sum(axis=1)).ravel()
    num = W @ x - xbar * wsum
    den = s * np.sqrt(np.maximum(n * w2sum - wsum ** 2, 1e-12) / (n - 1))
    z = num / den
    p = 2 * stats.norm.sf(np.abs(z))
    return z, p


def gi_class(z: float, q: float) -> str:
    sign = "Hot" if z > 0 else "Cold"
    for lvl, conf in ((0.01, 99), (0.05, 95), (0.10, 90)):
        if q < lvl:
            return f"{sign} spot {conf}%"
    return "Not significant"


def hot_areas(cells: list[dict], prefix: str = "Hot") -> list[dict]:
    """Group significant hot cells that touch (8-neighbourhood) into hot-spot areas, ranked by incidents."""
    hot = {(c["i"], c["j"]): c for c in cells if c["class"].startswith(prefix)}
    seen, areas = set(), []
    for key in hot:
        if key in seen:
            continue
        comp, stack = [], [key]
        seen.add(key)
        while stack:
            k = stack.pop()
            comp.append(hot[k])
            for di in (-1, 0, 1):
                for dj in (-1, 0, 1):
                    nb = (k[0] + di, k[1] + dj)
                    if nb in hot and nb not in seen:
                        seen.add(nb)
                        stack.append(nb)
        n = sum(c["count"] for c in comp)
        peak = max(comp, key=lambda c: c["z"])
        w = max(n, 1)
        areas.append({"cells": len(comp), "incidents": n, "peak_z": peak["z"], "min_q": min(c["q"] for c in comp),
                      "lon": sum(c["lon"] * max(c["count"], 0) for c in comp) / w if n else peak["lon"],
                      "lat": sum(c["lat"] * max(c["count"], 0) for c in comp) / w if n else peak["lat"],
                      "cell_ids": [[c["i"], c["j"]] for c in comp]})
    areas.sort(key=lambda a: (-a["incidents"], -a["peak_z"]))
    for k, a in enumerate(areas, 1):
        a["area_id"] = f"H{k:02d}"
    return areas


GRID_SQL = """
WITH area AS ({area}),
pts AS (SELECT ST_Transform(geom, 26917) AS g FROM investigative_events.occurrences
        WHERE (CAST(:offence AS text) IS NULL OR offence_type = CAST(:offence AS text))
          AND occ_local_date >= :d0 AND occ_local_date < :d1),
cnt AS MATERIALIZED (SELECT floor(ST_X(g) / :c)::int AS i, floor(ST_Y(g) / :c)::int AS j, count(*) AS n FROM pts GROUP BY 1, 2),
grid AS MATERIALIZED (SELECT s.i, s.j, s.geom FROM area, ST_SquareGrid(:c, area.g) s WHERE ST_Intersects(s.geom, area.g))
SELECT grid.i, grid.j, coalesce(cnt.n, 0) AS n,
       ST_X(ST_Centroid(grid.geom)) AS x, ST_Y(ST_Centroid(grid.geom)) AS y,
       ST_X(ST_Transform(ST_Centroid(grid.geom), 4326)) AS lon, ST_Y(ST_Transform(ST_Centroid(grid.geom), 4326)) AS lat,
       ST_AsGeoJSON(ST_Transform(grid.geom, 4326), 5)::json AS geometry
FROM grid LEFT JOIN cnt USING (i, j)
"""
CITY_AREA = "SELECT ST_Transform(ST_Union(geom), 26917) AS g FROM gis_infrastructure.neighbourhoods"
HULL_AREA = ("SELECT ST_Buffer(ST_ConvexHull(ST_Collect(ST_Transform(geom, 26917))), 0) AS g "
             "FROM investigative_events.occurrences")


def study_area_sql(conn: Connection) -> tuple[str, str]:
    n = conn.execute(text("SELECT count(*) FROM gis_infrastructure.neighbourhoods")).scalar_one()
    return (CITY_AREA, "City of Toronto boundary (158 neighbourhoods)") if n else (HULL_AREA, "convex hull of occurrences")


@lru_cache(maxsize=64)
def hotspots(offence: str | None, d0: date, d1: date, cell_m: float = 500, band_m: float = 750) -> dict:
    with engine().connect() as c:
        area, area_label = study_area_sql(c)
        rows = c.execute(text(GRID_SQL.format(area=area)),
                         {"offence": offence, "d0": d0, "d1": d1, "c": cell_m}).mappings().all()
    if not rows:
        return {"cells": [], "summary": {}}
    xy = np.array([[r["x"], r["y"]] for r in rows])
    v = np.array([r["n"] for r in rows], float)
    z, p = gi_star(v, xy, band_m)
    q = bh_fdr(p)
    cells = []
    for r, zi, pi, qi in zip(rows, z, p, q):
        cells.append({"i": r["i"], "j": r["j"], "count": int(r["n"]), "lon": r["lon"], "lat": r["lat"],
                      "z": round(float(zi), 3), "p": float(pi), "q": float(qi), "class": gi_class(zi, qi),
                      "geometry": r["geometry"]})
    cls = {}
    for cell in cells:
        cls[cell["class"]] = cls.get(cell["class"], 0) + 1
    hot = [x for x in cells if x["class"].startswith("Hot")]
    return {
        "areas": hot_areas(cells),
        "params": {"offence": offence, "start": d0.isoformat(), "end": d1.isoformat(), "cell_m": cell_m,
                   "band_m": band_m, "weights": "binary distance band incl. self", "correction": "Benjamini-Hochberg FDR",
                   "study_area": area_label, "crs": "EPSG:26917"},
        "summary": {"cells": len(cells), "incidents": int(v.sum()), "classes": cls,
                    "raw_p_lt_05": int((p < 0.05).sum()), "fdr_q_lt_05": int((q < 0.05).sum()),
                    "hot_cells_share_of_incidents": round(float(sum(x["count"] for x in hot)) / max(float(v.sum()), 1), 3),
                    "hot_cells_share_of_area": round(len(hot) / len(cells), 3)},
        "cells": cells,
    }


# ---------------------------------------------------------------- Knox ------
def knox(xy: np.ndarray, t_days: np.ndarray, s_band: float = 200, n_s: int = 5, t_band: float = 7, n_t: int = 4,
         permutations: int = 999, seed: int = 401) -> dict:
    """Knox space-time interaction test in the near-repeat-calculator layout (Ratcliffe 2009).
    Pairs closer than n_s*s_band are binned by distance band x time band; time labels are permuted
    across events (Monte Carlo), which keeps the spatial and temporal marginals fixed. The last time
    column collects every pair beyond n_t*t_band days."""
    xy = np.asarray(xy, float)
    t = np.asarray(t_days, float)
    tree = cKDTree(xy)
    pairs = tree.query_pairs(n_s * s_band, output_type="ndarray")
    if len(pairs) == 0:
        return {"observed": [], "pairs": 0}
    i, j = pairs[:, 0], pairs[:, 1]
    d = np.linalg.norm(xy[i] - xy[j], axis=1)
    sb = np.minimum((d // s_band).astype(int), n_s - 1)
    n_cols = n_t + 1

    def table(tt):
        tb = np.minimum((np.abs(tt[i] - tt[j]) // t_band).astype(int), n_t)
        return np.bincount(sb * n_cols + tb, minlength=n_s * n_cols).reshape(n_s, n_cols)

    obs = table(t)
    rng = np.random.default_rng(seed)
    ge = np.zeros_like(obs)
    tot = np.zeros(obs.shape, float)
    for _ in range(permutations):
        sim = table(rng.permutation(t))
        ge += sim >= obs
        tot += sim
    exp = tot / permutations
    p = (ge + 1) / (permutations + 1)
    s_labels = [f"{int(k * s_band)}-{int((k + 1) * s_band)} m" for k in range(n_s)]
    t_labels = [f"{int(k * t_band)}-{int((k + 1) * t_band)} d" for k in range(n_t)] + [f">{int(n_t * t_band)} d"]
    return {"spatial_bands": s_labels, "temporal_bands": t_labels, "pairs": int(len(pairs)),
            "observed": obs.tolist(), "expected": np.round(exp, 2).tolist(),
            "knox_ratio": np.round(np.divide(obs, exp, out=np.zeros_like(exp), where=exp > 0), 3).tolist(),
            "p": np.round(p, 4).tolist(), "permutations": permutations, "seed": seed}


@lru_cache(maxsize=16)
def knox_from_db(offence: str, d0: date, d1: date, s_band: float = 200, n_s: int = 5, t_band: float = 7, n_t: int = 4,
                 permutations: int = 999) -> dict:
    with engine().connect() as c:
        rows = c.execute(text("""
            SELECT ST_X(ST_Transform(geom, 26917)) AS x, ST_Y(ST_Transform(geom, 26917)) AS y,
                   (occ_local_date - DATE '2000-01-01') + coalesce(occ_local_hour, 12) / 24.0 AS td
            FROM investigative_events.occurrences
            WHERE offence_type = :o AND occ_local_date >= :d0 AND occ_local_date < :d1"""),
                         {"o": offence, "d0": d0, "d1": d1}).all()
    xy = np.array([[r.x, r.y] for r in rows])
    t = np.array([float(r.td) for r in rows])
    out = knox(xy, t, s_band, n_s, t_band, n_t, permutations)
    sig = [(s, tl, out["knox_ratio"][a][b], out["p"][a][b]) for a, s in enumerate(out["spatial_bands"])
           for b, tl in enumerate(out["temporal_bands"][:-1]) if out["p"][a][b] < 0.05 and out["knox_ratio"][a][b] > 1]
    out.update({"offence": offence, "events": len(rows), "start": d0.isoformat(), "end": d1.isoformat(),
                "significant_cells": [{"distance": s, "time": tl, "ratio": r, "p": p} for s, tl, r, p in sig]})
    return out


# -------------------------------------------------------------- Moran's I ---
def morans_i(y: np.ndarray, W: np.ndarray, permutations: int = 999, seed: int = 401) -> dict:
    """Global Moran's I with a row-standardised weights matrix and a permutation p-value (pseudo p, one-sided
    in the direction of the observed sign), plus the normality-assumption z."""
    y = np.asarray(y, float)
    W = np.asarray(W, float)
    rs = W.sum(axis=1, keepdims=True)
    W = np.divide(W, rs, out=np.zeros_like(W), where=rs > 0)
    n = y.size
    z = y - y.mean()
    s0 = W.sum()

    def stat(v):
        return (n / s0) * (v @ W @ v) / (v @ v)

    I = stat(z)
    rng = np.random.default_rng(seed)
    sims = np.array([stat(rng.permutation(z)) for _ in range(permutations)])
    if I >= sims.mean():
        p = ((sims >= I).sum() + 1) / (permutations + 1)
    else:
        p = ((sims <= I).sum() + 1) / (permutations + 1)
    EI = -1 / (n - 1)
    return {"I": round(float(I), 4), "expected_I": round(EI, 4), "z_perm": round(float((I - sims.mean()) / sims.std()), 3),
            "p_perm": round(float(p), 4), "permutations": permutations}


# ------------------------------------------------------------- forecasts ----
@dataclass
class WeeklySeries:
    weeks: list[date]
    counts: np.ndarray


def weekly_counts(conn: Connection, offence: str, division: str | None) -> WeeklySeries:
    """Complete Monday-start weeks from occurrence_history (falls back to `occurrences`)."""
    tbl = "investigative_events.occurrence_history"
    if conn.execute(text(f"SELECT count(*) FROM {tbl} WHERE offence_type = :o"), {"o": offence}).scalar_one() == 0:
        tbl = "investigative_events.occurrences"
    rows = conn.execute(text(f"""
        WITH b AS (SELECT min(occ_local_date) AS lo, max(occ_local_date) AS hi FROM {tbl} WHERE offence_type = :o),
        wk AS (SELECT generate_series(date_trunc('week', lo + 6)::date, date_trunc('week', hi + 1)::date - 7, interval '7 days')::date AS w
               FROM b)
        SELECT wk.w, count(o.occ_local_date) AS n
        FROM wk LEFT JOIN {tbl} o ON o.offence_type = :o AND (CAST(:d AS text) IS NULL OR o.division = CAST(:d AS text))
             AND o.occ_local_date >= wk.w AND o.occ_local_date < wk.w + 7
        GROUP BY wk.w ORDER BY wk.w"""), {"o": offence, "d": division}).all()
    return WeeklySeries([r[0] for r in rows], np.array([r[1] for r in rows], float))


def _fourier(t: np.ndarray, period: float = 52.1775, k: int = 2) -> np.ndarray:
    cols = []
    for h in range(1, k + 1):
        cols += [np.sin(2 * np.pi * h * t / period), np.cos(2 * np.pi * h * t / period)]
    return np.column_stack(cols)


def fit_forecast(y: np.ndarray, horizon: int = 4, holdout: int = 8, alpha: float = 0.05) -> dict:
    """Dynamic harmonic regression: sqrt(count) ~ 2 Fourier pairs (annual cycle) with ARIMA(1,1,1) errors
    (statsmodels SARIMAX), i.e. a local level that adapts to regime changes plus a fixed annual shape.
    Seasonal terms are used only with >= 2 years of weeks. Callers pass the last FIT_WEEKS weeks.
    The model is fitted on all but the last `holdout` weeks; one-step-ahead predictions for those weeks
    (parameters fixed, state updated) feed the exceedance and EWMA alerts."""
    from statsmodels.tsa.statespace.sarimax import SARIMAX
    n = y.size
    seasonal = n >= 104
    t = np.arange(n + horizon, dtype=float)
    X = _fourier(t) if seasonal else None
    ys = np.sqrt(y)
    fit_n = n - holdout
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        m = SARIMAX(ys[:fit_n], exog=None if X is None else X[:fit_n], order=(1, 1, 1), trend="n")
        r = m.fit(disp=False, maxiter=200)
        full = r.apply(ys, exog=None if X is None else X[:n])
        one = full.get_prediction(start=1, end=n - 1)
        fc = full.get_forecast(horizon, exog=None if X is None else X[n:])
    back = lambda a: np.maximum(np.asarray(a), 0) ** 2   # noqa: E731
    pm = np.asarray(one.predicted_mean)
    ci = np.asarray(one.conf_int(alpha=alpha))
    ci80 = np.asarray(fc.conf_int(alpha=0.2))
    ci95 = np.asarray(fc.conf_int(alpha=0.05))
    # Standardised one-step residuals on the sqrt scale (approximately N(0,1) when the model is right).
    se = np.sqrt(np.asarray(one.var_pred_mean))
    resid = (ys[1:] - pm) / se
    resid[:4] = 0.0                                       # diffuse start of the differenced model
    return {"seasonal": seasonal, "params": {k: round(float(v), 4) for k, v in zip(m.param_names, r.params)},
            "aic": round(float(r.aic), 1),
            "one_step": {"mean": back(pm), "lo": back(ci[:, 0]), "hi": back(ci[:, 1]), "z": resid},
            "forecast": {"mean": back(fc.predicted_mean), "lo80": back(ci80[:, 0]), "hi80": back(ci80[:, 1]),
                         "lo95": back(ci95[:, 0]), "hi95": back(ci95[:, 1])}}


FIT_WEEKS = 156          # last 3 years: long enough for the annual cycle, short enough to track regime changes


def ewma_alerts(z: np.ndarray, lam: float = 0.2, L: float = 3.0) -> tuple[np.ndarray, np.ndarray]:
    """EWMA of standardised residuals with exact time-varying limits (Lucas & Saccucci 1990)."""
    e = np.zeros_like(z)
    prev = 0.0
    for k, v in enumerate(z):
        prev = lam * v + (1 - lam) * prev
        e[k] = prev
    k = np.arange(1, z.size + 1)
    ucl = L * np.sqrt(lam / (2 - lam) * (1 - (1 - lam) ** (2 * k)))
    return e, ucl


def backtest(y: np.ndarray, weeks_out: int = 12) -> dict:
    """Rolling-origin 1-week-ahead check over the last `weeks_out` weeks: model vs two baselines
    (mean of the previous 4 weeks, and same week last year when available)."""
    y = y[-FIT_WEEKS:]
    n = y.size
    res = fit_forecast(y, horizon=1, holdout=weeks_out)
    pred = res["one_step"]["mean"][-weeks_out:]
    lo, hi = res["one_step"]["lo"][-weeks_out:], res["one_step"]["hi"][-weeks_out:]
    act = y[-weeks_out:]
    ma4 = np.array([y[n - weeks_out + k - 4:n - weeks_out + k].mean() for k in range(weeks_out)])
    out = {"weeks": weeks_out, "mae_model": round(float(np.abs(pred - act).mean()), 2),
           "mae_mean4": round(float(np.abs(ma4 - act).mean()), 2),
           "coverage95": round(float(((act >= lo) & (act <= hi)).mean()), 2)}
    if n >= 52 + weeks_out:
        sn = y[n - weeks_out - 52:n - 52]
        out["mae_last_year"] = round(float(np.abs(sn - act).mean()), 2)
    return out


@lru_cache(maxsize=8)
def division_forecasts(offence: str, horizon: int = 4, recent: int = 8) -> dict:
    with engine().connect() as c:
        divisions = [r[0] for r in c.execute(text(
            "SELECT DISTINCT division FROM investigative_events.occurrences WHERE division IS NOT NULL "
            "AND division <> 'NSA' ORDER BY 1")).all()]
        series = {d: weekly_counts(c, offence, d) for d in [None, *divisions]}
    out = []
    for d, s in series.items():
        y = s.counts[-FIT_WEEKS:]
        s = WeeklySeries(s.weeks[-FIT_WEEKS:], y)
        if y.size < 30 or y.sum() < 50:
            continue
        res = fit_forecast(y, horizon=horizon, holdout=recent)
        os_ = res["one_step"]
        ew, ucl = ewma_alerts(os_["z"])
        weeks = s.weeks
        hist = []
        for k in range(max(1, len(weeks) - 26), len(weeks)):
            j = k - 1                                       # one-step arrays start at week index 1
            hist.append({"week": weeks[k].isoformat(), "observed": int(y[k]), "expected": round(float(os_["mean"][j]), 1),
                         "lo95": round(float(os_["lo"][j]), 1), "hi95": round(float(os_["hi"][j]), 1),
                         "ewma": round(float(ew[j]), 3), "ewma_ucl": round(float(ucl[j]), 3),
                         "exceeds_pi": bool(y[k] > os_["hi"][j]), "ewma_alert": bool(ew[j] > ucl[j])})
        last = weeks[-1]
        fc = res["forecast"]
        out.append({
            "division": d or "ALL", "weeks_of_history": int(y.size), "first_week": weeks[0].isoformat(),
            "last_week": last.isoformat(), "seasonal": res["seasonal"], "mean_weekly": round(float(y.mean()), 1),
            "model": "sqrt-count ARIMA(1,1,1)" + (" + 2 annual Fourier pairs" if res["seasonal"] else "") + f", last {y.size} weeks",
            "aic": res["aic"], "history": hist,
            "forecast": [{"week": (last + timedelta(days=7 * (h + 1))).isoformat(), "mean": round(float(fc["mean"][h]), 1),
                          "lo80": round(float(fc["lo80"][h]), 1), "hi80": round(float(fc["hi80"][h]), 1),
                          "lo95": round(float(fc["lo95"][h]), 1), "hi95": round(float(fc["hi95"][h]), 1)}
                         for h in range(horizon)],
            "alerts": [h for h in hist[-recent:] if h["exceeds_pi"] or h["ewma_alert"]],
        })
    total = next((x for x in out if x["division"] == "ALL"), None)
    bt = None
    if total:
        with engine().connect() as c:
            bt = backtest(weekly_counts(c, offence, None).counts, 26)
    return {"offence": offence, "horizon_weeks": horizon, "alert_window_weeks": recent, "backtest_all": bt,
            "divisions": out}
