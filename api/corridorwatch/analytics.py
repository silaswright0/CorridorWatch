"""Crime-analyst endpoints: statistics, series/MO, profiles, CAD deployment, geocoding, traffic,
weekly bulletin and Excel export.

Public open data (TPS occurrences, collisions, ORN, census) needs no identity. Anything that touches
911 CAD runs under the analyst's role and is written to the audit log.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from functools import lru_cache

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import text

from .db import Analyst, audit, current_analyst, engine, scoped
from .services import cad_analytics, series, stats

router = APIRouter()
EPOCH = datetime(2000, 1, 1, tzinfo=timezone.utc)
FAR = datetime(2100, 1, 1, tzinfo=timezone.utc)
OFFENCES = ("Auto Theft", "Break and Enter")


@lru_cache(maxsize=1)
def data_window() -> tuple[date, date]:
    """[first, last+1) local occurrence dates of the loaded TPS occurrences."""
    with engine().connect() as c:
        lo, hi = c.execute(text("SELECT min(occ_local_date), max(occ_local_date) FROM investigative_events.occurrences")).one()
    if lo is None:
        raise HTTPException(409, "occurrences have no local dates; run scripts/load_analyst_data.py --tps-csv ...")
    return lo, hi + timedelta(days=1)


def _window(start: date | None, end: date | None) -> tuple[date, date]:
    lo, hi = data_window()
    s, e = start or lo, end or hi
    if e <= s:
        raise HTTPException(422, "end must be after start")
    return s, e


def _offence(o: str | None, required: bool = False) -> str | None:
    if not o:
        if required:
            raise HTTPException(422, f"offence must be one of {OFFENCES}")
        return None
    if o not in OFFENCES:
        raise HTTPException(422, f"offence must be one of {OFFENCES}")
    return o


def _types(types: str | None) -> list[str] | None:
    return [t.strip() for t in types.split(",") if t.strip()] if types else None


# ------------------------------------------------------------ statistics ----
@router.get("/stats/hotspots", tags=["statistics"])
def gi_hotspots(offence: str | None = "Auto Theft", start: date | None = None, end: date | None = None,
                cell_m: float = Query(500, ge=100, le=2000), band_m: float = Query(750, ge=100, le=5000)):
    """Getis-Ord Gi* hot/cold spots on a UTM grid of the real TPS occurrences, with FDR-corrected p-values."""
    if band_m < cell_m:
        raise HTTPException(422, "band_m must be >= cell_m (otherwise each cell is its only neighbour)")
    s, e = _window(start, end)
    res = stats.hotspots(_offence(offence), s, e, cell_m, band_m)
    feats = [{"type": "Feature", "geometry": c["geometry"], "properties": {k: v for k, v in c.items() if k != "geometry"}}
             for c in res["cells"]]
    return {"params": res["params"], "summary": res["summary"], "areas": res["areas"], "type": "FeatureCollection", "features": feats}


@router.get("/stats/knox", tags=["statistics"])
def knox(offence: str = "Break and Enter", start: date | None = None, end: date | None = None,
         s_band: float = Query(200, ge=25, le=2000), n_s: int = Query(5, ge=1, le=10),
         t_band: float = Query(7, ge=1, le=60), n_t: int = Query(4, ge=1, le=12),
         permutations: int = Query(999, ge=99, le=4999)):
    """Knox near-repeat test: observed vs Monte Carlo expected pairs per distance x time band."""
    s, e = _window(start, end)
    return stats.knox_from_db(_offence(offence, True), s, e, s_band, n_s, t_band, n_t, permutations)


@router.get("/stats/forecast", tags=["statistics"])
def forecast(offence: str = "Auto Theft", horizon: int = Query(4, ge=1, le=12), recent: int = Query(8, ge=4, le=26)):
    """Weekly forecasts per TPS division with 80/95 % prediction intervals, plus exceedance / EWMA alerts."""
    return stats.division_forecasts(_offence(offence, True), horizon, recent)


@router.get("/stats/regression", tags=["statistics"])
def regression(offence: str = "Auto Theft", start: date | None = None, end: date | None = None):
    """Neighbourhood crime vs Census 2021 profiles: correlations, OLS and negative-binomial GLM, diagnostics,
    and Moran's I of the residuals."""
    from .services import regression as reg
    s, e = _window(start, end)
    return reg.neighbourhood_regression(_offence(offence, True), s, e)


@router.get("/stats/profiles", tags=["statistics"])
def profiles(offence: str | None = None, start: date | None = None, end: date | None = None,
             division: str | None = None, hood: int | None = None):
    """Victim / target profiles: premises and location types by area and time (frequency tables)."""
    s, e = _window(start, end)
    return series.profiles(_offence(offence), s, e, division, hood)


@router.get("/series", tags=["series"])
def crime_series(start: date | None = None, end: date | None = None, offence: str | None = None,
                 eps_m: float = Query(400, ge=50, le=3000), eps_days: float = Query(10, ge=1, le=90),
                 eps_hours: float = Query(3, ge=0, le=12), min_samples: int = Query(4, ge=3, le=50),
                 alpha: float = Query(0.05, gt=0, le=0.5), likely_only: bool = False):
    """Space-time-MO clustering (ST-DBSCAN generalisation) with a Binomial test of each cluster against the
    local background rate. Members are returned for the map."""
    s, e = _window(start, end)
    res = series.detect_series(s, e, _offence(offence), eps_m, eps_days, eps_hours, min_samples, alpha)
    if likely_only:
        res = {**res, "series": [x for x in res["series"] if x["likely_series"]]}
    return res


# ------------------------------------------------------------------ CAD -----
@router.get("/cad/analytics", tags=["cad"])
def cad_high_call(start: datetime = EPOCH, end: datetime = FAR, types: str | None = None,
                  max_priority: int = Query(5, ge=1, le=5), municipality: str | None = None,
                  unit: str = Query("grid", pattern="^(grid|segment)$"), cell_m: float = Query(500, ge=100, le=2000),
                  window_h: int = Query(4, ge=1, le=12), top: int = Query(25, ge=1, le=200),
                  a: Analyst = Depends(current_analyst)):
    """911 CAD high-call areas: hour x day-of-week, micro-place concentration ("power few"), grid hotspots and
    suggested deployment windows. Agency records: analyst identity required, every call audited."""
    tl = _types(types)
    with scoped(a) as c:
        hd = cad_analytics.hour_dow(c, start, end, tl, max_priority, municipality)
        mp = cad_analytics.micro_places(c, start, end, tl, max_priority, municipality, top, unit, cell_m)
        grid = cad_analytics.grid_hotspots(c, start, end, tl, max_priority, municipality, cell_m, top)
        dep = cad_analytics.deployment(c, start, end, tl, max_priority, window_h)
        if municipality:
            dep = [d for d in dep if d["municipality"] == municipality]
        audit(c, "CAD_ANALYTICS", municipality, {"types": tl, "max_priority": max_priority, "calls": hd["total"]})
    import numpy as np
    return {"filters": {"start": start, "end": end, "types": tl, "max_priority": max_priority, "municipality": municipality},
            "hour_dow": hd, "overall_windows": cad_analytics.deployment_windows(np.array(hd["matrix"]), window_h, 5),
            "micro_places": mp, "grid_hotspots": grid, "deployment": dep, "synthetic": True}


# --------------------------------------------------------------- reports ----
@router.get("/bulletin/weekly.pdf", tags=["reports"])
def weekly_bulletin(week_end: date | None = None, a: Analyst = Depends(current_analyst)):
    """Automated weekly crime bulletin (PDF): hot spots with Gi*, emerging series, frequency charts, forecast
    alerts, CAD high-call areas and notable CAD calls. Contains CAD, so it is scoped and audited."""
    from .services import reports
    with scoped(a) as c:
        data = reports.collect(c, week_end)
        pdf = reports.build_bulletin_pdf(data, a.id)
        audit(c, "BULLETIN_PDF", None, {"week": [str(x) for x in data["week"]], "bytes": len(pdf)})
    name = f"corridorwatch_bulletin_{data['week'][0]}.pdf"
    return Response(pdf, media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.get("/export/analytics.xlsx", tags=["reports"])
def export_xlsx(week_end: date | None = None, a: Analyst = Depends(current_analyst)):
    """Excel workbook of the analytic tables (Gi*, Knox, forecasts and control chart, profiles, series, CAD,
    regression, collisions). Scoped and audited because it includes CAD."""
    from .services import reports
    with scoped(a) as c:
        data = reports.collect(c, week_end)
        xlsx = reports.build_excel(data)
        audit(c, "EXPORT_XLSX", None, {"week": [str(x) for x in data["week"]], "bytes": len(xlsx)})
    return Response(xlsx, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="corridorwatch_analytics.xlsx"'})


# --------------------------------------------------------------- geocode ----
@router.get("/geocode", tags=["geocoding"])
def geocode(q: str = Query(..., min_length=3, max_length=200), limit: int = Query(5, ge=1, le=20)):
    """Address -> point by ORN address-range interpolation, with a confidence score and the match reasons."""
    from .services import geocode as gc
    return gc.geocode(q, limit)


@router.get("/geocode/reverse", tags=["geocoding"])
def reverse_geocode(lon: float = Query(..., ge=-95, le=-74), lat: float = Query(..., ge=41, le=57),
                    radius_m: float = Query(150, gt=0, le=1000), limit: int = Query(3, ge=1, le=10)):
    """Point -> nearest interpolated address (house number on the side of the street the point falls on)."""
    from .services import geocode as gc
    return gc.reverse(lon, lat, radius_m, limit)


# --------------------------------------------------------------- traffic ----
@router.get("/traffic/summary", tags=["traffic"])
def traffic_summary():
    """TPS traffic collisions: counts by type, hour x day of week, by division, and the KSI breakdown."""
    from .services import traffic
    return traffic.summary()


@router.get("/traffic/hotspots", tags=["traffic"])
def traffic_hotspots(kind: str = "all", cell_m: float = Query(500, ge=100, le=2000), band_m: float = Query(750, ge=100, le=5000)):
    """Getis-Ord Gi* collision hot spots (FDR-corrected) for all collisions or a subset (injury, pedestrian, ...)."""
    from .services import traffic
    if band_m < cell_m:
        raise HTTPException(422, "band_m must be >= cell_m")
    res = traffic.hotspots(kind, cell_m, band_m)
    feats = [{"type": "Feature", "geometry": c["geometry"], "properties": {k: v for k, v in c.items() if k != "geometry"}}
             for c in res["cells"] if c["count"] or c["class"] != "Not significant"]
    return {"kind": kind, "window": res["window"], "summary": res["summary"], "areas": res["areas"],
            "type": "FeatureCollection", "features": feats}
