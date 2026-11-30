"""Neighbourhood crime vs Census 2021 profiles (City of Toronto 158 neighbourhoods).

Response: 12-month count per neighbourhood of the chosen offence (real TPS MCI, NEIGHBOURHOOD_158).
Models:
  * Pearson and Spearman correlations of the rate per 1,000 residents with each census variable.
  * OLS on log(rate per 1,000 + 0.5): coefficients with HC3 (heteroskedasticity-robust) standard errors, R2,
    adjusted R2, VIF, Breusch-Pagan, Jarque-Bera, condition number, max Cook's distance.
  * Negative-binomial GLM on the count with log(population) offset (count data, overdispersion), reported as
    incidence-rate ratios; McFadden pseudo-R2.
  * Global Moran's I (queen contiguity from the neighbourhood polygons, 999 permutations) of the response and
    of the OLS residuals: residual clustering means a missing spatial process.
"""
from __future__ import annotations

import re
import warnings
from datetime import date
from functools import lru_cache

import numpy as np
from fastapi import HTTPException
from sqlalchemy import text

from ..db import engine
from .stats import morans_i

# key, label, numerator pattern, denominator pattern (None = use value as-is), transform
VARIABLES = [
    ("log_density", "log population density (/km2)", None, None, "density"),   # population / boundary area
    ("median_hh_income_10k", "median household income ($10k, 2020)", r"^median total income of household in 2020", None, "per10k"),
    ("pct_low_income", "% low income (LIM-AT)", r"^prevalence of low income based on the low-income measure, after tax \(lim-at\)", None, None),
    ("pct_single_detached", "% single-detached dwellings", r"^single-detached house$",
     r"^total - occupied private dwellings by structural type of dwelling", "pct"),
    ("pct_renters", "% renter households", r"^renter$", r"^total - private households by tenure", "pct"),
    ("pct_age_15_24", "% aged 15-24", [r"^15 to 19 years$", r"^20 to 24 years$"], r"^total - age groups of the population", "pct"),
    ("pct_movers_1yr", "% moved in the past year", r"^movers$", r"^total - mobility status 1 year ago", "pct"),
    ("unemployment_rate", "unemployment rate (%)", r"^unemployment rate$", None, None),
]
POPULATION = [r"^total - age groups of the population", r"^population, 2021$"]
MODEL_VARS = ["log_density", "median_hh_income_10k", "pct_low_income", "pct_single_detached", "pct_age_15_24",
              "pct_movers_1yr", "unemployment_rate"]


def _first(profile: dict[int, list[tuple[str, float]]], patterns) -> dict[int, float]:
    """First characteristic (file order) matching any pattern, per neighbourhood; patterns in a list are summed."""
    pats = patterns if isinstance(patterns, list) else [patterns]
    out: dict[int, float] = {}
    for hid, rows in profile.items():
        total = 0.0
        ok = True
        for p in pats:
            rx = re.compile(p, re.I)
            v = next((val for lab, val in rows if rx.search(lab.strip())), None)
            if v is None:
                ok = False
                break
            total += v
        if ok:
            out[hid] = total
    return out


def census_table() -> tuple[list[int], dict[str, np.ndarray], np.ndarray, dict[int, str]]:
    with engine().connect() as c:
        rows = c.execute(text("""SELECT hood_id, characteristic, value FROM gis_infrastructure.census_2021_profile
                                 ORDER BY hood_id, characteristic_row""")).all()
        names = dict(c.execute(text("SELECT hood_id, hood_name FROM gis_infrastructure.neighbourhoods")).all())
        area = dict(c.execute(text("SELECT hood_id, area_km2 FROM gis_infrastructure.neighbourhoods")).all())
    if not rows or not names:
        raise HTTPException(409, "census profile / neighbourhoods not loaded (scripts/load_analyst_data.py --census --neighbourhoods)")
    profile: dict[int, list[tuple[str, float]]] = {}
    for hid, lab, v in rows:
        if v is not None:
            profile.setdefault(hid, []).append((lab, v))
    pop = {}
    for p in POPULATION:
        pop = _first(profile, p)
        if pop:
            break
    ids = sorted(h for h in pop if h in names and pop[h] > 0)
    cols: dict[str, np.ndarray] = {}
    for key, _label, num, den, tr in VARIABLES:
        if tr == "density":
            cols[key] = np.array([np.log(pop[h] / area[h]) if area.get(h) else np.nan for h in ids], float)
            continue
        nv = _first(profile, num)
        dv = _first(profile, den) if den else None
        vals = []
        for h in ids:
            v = nv.get(h, np.nan)
            if tr == "pct":
                d = (dv or {}).get(h, np.nan)
                v = 100 * v / d if d else np.nan
            elif tr == "log":
                v = np.log(v) if v and v > 0 else np.nan
            elif tr == "per10k":
                v = v / 1e4
            vals.append(v)
        cols[key] = np.array(vals, float)
    return ids, cols, np.array([pop[h] for h in ids], float), names


def queen_weights(ids: list[int]) -> np.ndarray:
    with engine().connect() as c:
        pairs = c.execute(text("""SELECT a.hood_id, b.hood_id FROM gis_infrastructure.neighbourhoods a
                                  JOIN gis_infrastructure.neighbourhoods b ON a.hood_id < b.hood_id
                                   AND ST_DWithin(ST_Transform(a.geom, 26917), ST_Transform(b.geom, 26917), 5)""")).all()
    pos = {h: k for k, h in enumerate(ids)}
    W = np.zeros((len(ids), len(ids)))
    for a, b in pairs:
        if a in pos and b in pos:
            W[pos[a], pos[b]] = W[pos[b], pos[a]] = 1
    return W


@lru_cache(maxsize=8)
def neighbourhood_regression(offence: str, d0: date, d1: date) -> dict:
    import statsmodels.api as sm
    from scipy import stats as st
    from statsmodels.stats.diagnostic import het_breuschpagan
    from statsmodels.stats.outliers_influence import variance_inflation_factor
    from statsmodels.stats.stattools import jarque_bera

    ids, cols, pop, names = census_table()
    with engine().connect() as c:
        counts = dict(c.execute(text("""SELECT hood_158, count(*) FROM investigative_events.occurrences
                                        WHERE offence_type = :o AND occ_local_date >= :d0 AND occ_local_date < :d1
                                          AND hood_158 IS NOT NULL GROUP BY 1"""), {"o": offence, "d0": d0, "d1": d1}).all())
    y_count = np.array([counts.get(h, 0) for h in ids], float)
    rate = y_count / pop * 1000
    X = np.column_stack([cols[k] for k in MODEL_VARS])
    ok = np.isfinite(X).all(axis=1)
    ids_ok = [h for h, k in zip(ids, ok) if k]
    X, y_count, rate, pop_ok = X[ok], y_count[ok], rate[ok], pop[ok]
    labels = {k: lab for k, lab, *_ in VARIABLES}
    corr = []
    for k in [v[0] for v in VARIABLES]:
        x = cols[k][ok]
        m = np.isfinite(x)
        r, rp = st.pearsonr(x[m], rate[m])
        rho, sp = st.spearmanr(x[m], rate[m])
        corr.append({"key": k, "label": labels[k], "pearson_r": round(float(r), 3), "pearson_p": float(rp),
                     "spearman_rho": round(float(rho), 3), "spearman_p": float(sp)})
    ylog = np.log(rate + 0.5)
    Xc = sm.add_constant(X)
    ols = sm.OLS(ylog, Xc).fit()
    rob = ols.get_robustcov_results(cov_type="HC3")
    terms = ["const"] + MODEL_VARS
    vif = [None] + [round(float(variance_inflation_factor(Xc, i)), 2) for i in range(1, Xc.shape[1])]
    bp = het_breuschpagan(ols.resid, Xc)
    jb = jarque_bera(ols.resid)
    cooks = ols.get_influence().cooks_distance[0]
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        nb_alpha_fit = sm.NegativeBinomial(y_count, Xc, offset=np.log(pop_ok)).fit(disp=False, maxiter=300)
        alpha = float(nb_alpha_fit.params[-1])
        nb = sm.GLM(y_count, Xc, family=sm.families.NegativeBinomial(alpha=alpha), offset=np.log(pop_ok)).fit()
        null = sm.GLM(y_count, np.ones((len(y_count), 1)), family=sm.families.NegativeBinomial(alpha=alpha), offset=np.log(pop_ok)).fit()
    W = queen_weights(ids_ok)
    islands = int((W.sum(axis=1) == 0).sum())
    mi_res = morans_i(ols.resid, W)
    mi_y = morans_i(ylog, W)
    fitted = np.exp(ols.fittedvalues) - 0.5
    hoods = sorted([{"hood_id": h, "name": names.get(h, str(h)), "count": int(cnt), "population": int(p),
                     "rate": round(float(r), 2), "fitted": round(float(f), 2), "residual": round(float(e), 3)}
                    for h, cnt, p, r, f, e in zip(ids_ok, y_count, pop_ok, rate, fitted, ols.resid)], key=lambda x: -x["residual"])
    notes = [
        "Rates use residential population; commercial and industrial areas (e.g. airport, malls) have few residents, so their rates are inflated.",
        "Cross-sectional and ecological: associations between neighbourhood averages, not individual risk or causes.",
        "TPS offsets locations to the nearest intersection; neighbourhood attribution is TPS's own field (NEIGHBOURHOOD_158).",
    ]
    if islands:
        notes.append(f"{islands} neighbourhoods have no contiguous neighbour in the weights (row of zeros).")
    return {
        "offence": offence, "start": d0.isoformat(), "end": d1.isoformat(), "n": int(len(ids_ok)),
        "response": "log(rate per 1,000 residents + 0.5)", "variables": [{"key": k, "label": labels[k]} for k in MODEL_VARS],
        "correlations": corr,
        "ols": {"r2": round(float(ols.rsquared), 4), "adj_r2": round(float(ols.rsquared_adj), 4), "f_p": float(ols.f_pvalue),
                "aic": round(float(ols.aic), 1),
                "coefficients": [{"term": labels.get(t, t), "key": t, "coef": round(float(b), 4), "se": round(float(s), 4),
                                  "p": float(p), "vif": v} for t, b, s, p, v in zip(terms, rob.params, rob.bse, rob.pvalues, vif)],
                "diagnostics": {"breusch_pagan_p": round(float(bp[1]), 4), "jarque_bera_p": round(float(jb[1]), 4),
                                "condition_number": round(float(ols.condition_number), 1),
                                "max_cooks_d": round(float(cooks.max()), 3), "se_type": "HC3"}},
        "negbin": {"alpha": round(alpha, 4), "pseudo_r2": round(float(1 - nb.llf / null.llf), 4), "aic": round(float(nb.aic), 1),
                   "coefficients": [{"term": labels.get(t, t), "key": t, "irr": round(float(np.exp(b)), 4), "p": float(p)}
                                    for t, b, p in zip(terms, nb.params, nb.pvalues)]},
        "morans_i_residuals": mi_res, "morans_i_response": mi_y, "weights": "queen contiguity (polygons within 5 m)",
        "neighbourhoods": hoods, "notes": notes,
    }
