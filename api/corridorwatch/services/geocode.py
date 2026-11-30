"""Address-range interpolation geocoder on the Ontario Road Network (ORN Composite segments).

Forward: parse "number street-name type direction, municipality"; find segments whose name body matches
and whose left or right house-number range contains the number with the right parity; place the point at
the proportional distance along the segment (first number at the segment start), offset 10 m to that side.
Reverse: nearest segments with ranges; project the point onto the line, take the side from the cross
product, and interpolate the house number on that side (snapped to the side's parity).
"""
from __future__ import annotations

import json
import re

import numpy as np
from fastapi import HTTPException
from sqlalchemy import text

from ..db import engine

TYPES = {
    "ST": "STREET", "STR": "STREET", "AVE": "AVENUE", "AV": "AVENUE", "RD": "ROAD", "BLVD": "BOULEVARD", "DR": "DRIVE",
    "CRES": "CRESCENT", "CR": "CRESCENT", "CT": "COURT", "CRT": "COURT", "PKWY": "PARKWAY", "HWY": "HIGHWAY", "LN": "LANE",
    "PL": "PLACE", "SQ": "SQUARE", "TER": "TERRACE", "TERR": "TERRACE", "TRL": "TRAIL", "CIR": "CIRCLE", "CIRC": "CIRCLE",
    "GT": "GATE", "GDNS": "GARDENS", "GRV": "GROVE", "HTS": "HEIGHTS", "WAY": "WAY", "EXPY": "EXPRESSWAY", "LINE": "LINE",
    "SDRD": "SIDEROAD", "CONC": "CONCESSION", "MEWS": "MEWS", "PATH": "PATH", "WALK": "WALK", "ROW": "ROW", "PK": "PARK",
}
FULL_TYPES = set(TYPES.values()) | {"AVENUE", "STREET", "ROAD", "BOULEVARD", "DRIVE", "CRESCENT", "COURT", "PARKWAY", "LANE",
                                    "PLACE", "SQUARE", "TERRACE", "TRAIL", "CIRCLE", "GATE", "GARDENS", "GROVE", "HEIGHTS"}
DIRS = {"N": "NORTH", "S": "SOUTH", "E": "EAST", "W": "WEST", "NORTH": "NORTH", "SOUTH": "SOUTH", "EAST": "EAST", "WEST": "WEST",
        "NE": "NORTHEAST", "NW": "NORTHWEST", "SE": "SOUTHEAST", "SW": "SOUTHWEST"}
OFFSET_M = 10.0


def _norm(s: str | None) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^A-Z0-9' ]", " ", (s or "").upper())).strip()


def parse(q: str) -> dict:
    """'Unit 5 - 100 Queen St. W, Toronto ON' -> {number: 100, body: 'QUEEN', type: 'STREET', dir: 'WEST', municipality: 'TORONTO'}"""
    parts = [p.strip() for p in q.split(",")]
    addr, rest = parts[0], [p for p in parts[1:] if p]
    muni = None
    if rest:
        muni = _norm(re.sub(r"\b(ON|ONTARIO|CANADA|[A-Z]\d[A-Z] ?\d[A-Z]\d)\b", "", rest[0].upper())) or None
    raw = addr.upper().strip()
    raw = re.sub(r"^(UNIT|APT|SUITE|STE)\.?\s*\w+[\s,\-]*", "", raw)
    m = re.match(r"^\s*[A-Z0-9]+\s*-\s*(\d+)\s*[A-Z]?\s+(.+)$", raw) or re.match(r"^\s*(\d+)\s*[A-Z]?\s+(.+)$", raw)
    if not m:
        raise HTTPException(422, "address must start with a house number, e.g. '100 Queen St W, Toronto'")
    number, tail = int(m.group(1)), _norm(m.group(2))
    toks = tail.split()
    d = None
    if toks and toks[-1] in DIRS and len(toks) > 1:
        d = DIRS[toks.pop()]
    t = None
    if toks and len(toks) > 1 and (toks[-1] in TYPES or toks[-1] in FULL_TYPES):
        t = TYPES.get(toks[-1], toks[-1])
        toks.pop()
    if d is None and toks and toks[0] in DIRS and len(toks) > 1 and DIRS[toks[0]] in ("NORTH", "SOUTH", "EAST", "WEST"):
        d = DIRS[toks.pop(0)]
    if not toks:
        raise HTTPException(422, "no street name found")
    return {"number": number, "body": " ".join(toks), "type": t, "dir": d, "municipality": muni}


def _norm_type(v: str | None) -> str | None:
    v = _norm(v)
    return TYPES.get(v, v) or None


def _norm_dir(v: str | None) -> str | None:
    v = _norm(v)
    return DIRS.get(v, v) or None


def _parity_ok(n: int, struct: str | None) -> tuple[bool, bool]:
    """(acceptable, exact parity match)."""
    s = (struct or "").upper()
    if s.startswith("EVEN"):
        return n % 2 == 0, n % 2 == 0
    if s.startswith("ODD"):
        return n % 2 == 1, n % 2 == 1
    return True, False


CANDIDATES = """
SELECT seg_id, street_name, dir_prefix, type_prefix, name_body, type_suffix, dir_suffix,
       l_first_hn, l_last_hn, l_hn_struct, l_municipality, r_first_hn, r_last_hn, r_hn_struct, r_municipality,
       ST_AsGeoJSON(ST_Transform(ST_GeometryN(geom, 1), 26917), 2) AS line_utm
FROM gis_infrastructure.road_segments
WHERE lower(name_body) = lower(:body) AND (l_first_hn IS NOT NULL OR r_first_hn IS NOT NULL)
"""


def _to_wgs(conn, pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    if not pts:
        return []
    rows = conn.execute(text("""SELECT ST_X(g), ST_Y(g) FROM (SELECT ST_Transform(ST_SetSRID(ST_MakePoint(x, y), 26917), 4326) g, o
                                FROM jsonb_to_recordset(CAST(:p AS jsonb)) AS t(x float8, y float8, o int)) s ORDER BY o"""),
                        {"p": json.dumps([{"x": x, "y": y, "o": k} for k, (x, y) in enumerate(pts)])}).all()
    return [(r[0], r[1]) for r in rows]


def _along(line: np.ndarray, frac: float, side: str) -> tuple[float, float]:
    seg = np.diff(line, axis=0)
    ln = np.hypot(seg[:, 0], seg[:, 1])
    cum = np.r_[0, np.cumsum(ln)]
    target = frac * cum[-1]
    k = int(np.clip(np.searchsorted(cum, target) - 1, 0, len(seg) - 1))
    t = (target - cum[k]) / ln[k] if ln[k] else 0
    p = line[k] + t * seg[k]
    ux, uy = seg[k] / (ln[k] or 1)
    nx, ny = (-uy, ux) if side == "left" else (uy, -ux)          # left normal = direction rotated +90 degrees
    return float(p[0] + OFFSET_M * nx), float(p[1] + OFFSET_M * ny)


def _label(r, n: int, side: str) -> str:
    name = r["street_name"] or " ".join(x for x in (r["dir_prefix"], r["type_prefix"], r["name_body"], r["type_suffix"], r["dir_suffix"]) if x)
    muni = r[f"{side[0]}_municipality"] or ""
    return f"{n} {name.title()}{', ' + muni if muni else ''}"


def geocode(q: str, limit: int = 5) -> dict:
    pq = parse(q)
    n = pq["number"]
    with engine().connect() as c:
        if not c.execute(text("SELECT EXISTS (SELECT 1 FROM gis_infrastructure.road_segments WHERE l_first_hn IS NOT NULL)")).scalar_one():
            raise HTTPException(409, "ORN address ranges not loaded (scripts/load_analyst_data.py --orn-addresses ...)")
        rows = c.execute(text(CANDIDATES), {"body": pq["body"]}).mappings().all()
        hits, fallback = [], []
        for r in rows:
            line = np.array(json.loads(r["line_utm"])["coordinates"], float)
            for side in ("left", "right"):
                a, b, st = r[f"{side[0]}_first_hn"], r[f"{side[0]}_last_hn"], r[f"{side[0]}_hn_struct"]
                if a is None or b is None:
                    continue
                score, reasons = 0.5, ["street name"]
                t_seg = _norm_type(r["type_suffix"] or r["type_prefix"])
                d_seg = _norm_dir(r["dir_suffix"] or r["dir_prefix"])
                if pq["type"]:
                    if t_seg == pq["type"]:
                        score, reasons = score + 0.15, reasons + ["type"]
                    elif t_seg:
                        score -= 0.2
                if pq["dir"] or d_seg:
                    if pq["dir"] == d_seg:
                        score, reasons = score + 0.1, reasons + ["direction"]
                    else:
                        score -= 0.25
                muni = r[f"{side[0]}_municipality"] or ""
                if pq["municipality"]:
                    if pq["municipality"] in _norm(muni):
                        score, reasons = score + 0.15, reasons + ["municipality"]
                    else:
                        score -= 0.3
                lo, hi = min(a, b), max(a, b)
                ok, exact = _parity_ok(n, st)
                if lo <= n <= hi and ok:
                    if exact:
                        score, reasons = score + 0.1, reasons + ["parity"]
                    frac = 0.5 if a == b else (n - a) / (b - a)
                    hits.append((score, hi - lo, r, side, frac, reasons))
                elif ok:
                    gap = lo - n if n < lo else n - hi
                    fallback.append((score * 0.5, gap, r, side, 0.0 if (n < lo) == (a <= b) else 1.0, reasons + [f"outside range by {gap}"]))
        best = sorted(hits, key=lambda h: (-h[0], h[1]))[:limit]
        if not best:
            best = sorted(fallback, key=lambda h: (h[1], -h[0]))[:min(limit, 2)]
        pts = [_along(np.array(json.loads(r["line_utm"])["coordinates"], float), frac, side) for _, _, r, side, frac, _ in best]
        wgs = _to_wgs(c, pts)
    res = []
    for (score, _, r, side, frac, reasons), (lon, lat) in zip(best, wgs):
        a, b = r[f"{side[0]}_first_hn"], r[f"{side[0]}_last_hn"]
        res.append({"lon": round(lon, 6), "lat": round(lat, 6), "confidence": round(max(0.0, min(1.0, score)), 2),
                    "matched": _label(r, n, side), "seg_id": r["seg_id"], "side": side, "municipality": r[f"{side[0]}_municipality"],
                    "house_number": n, "range": [a, b], "fraction": round(frac, 3), "reasons": reasons})
    return {"query": q, "parsed": pq, "results": res}


def reverse(lon: float, lat: float, radius_m: float = 150, limit: int = 3) -> dict:
    with engine().connect() as c:
        rows = c.execute(text("""
            WITH p AS (SELECT ST_Transform(ST_SetSRID(ST_MakePoint(:lon, :lat), 4326), 26917) AS g)
            SELECT seg_id, street_name, dir_prefix, type_prefix, name_body, type_suffix, dir_suffix,
                   l_first_hn, l_last_hn, l_hn_struct, l_municipality, r_first_hn, r_last_hn, r_hn_struct, r_municipality,
                   ST_AsGeoJSON(ST_Transform(ST_GeometryN(s.geom, 1), 26917), 2) AS line_utm, ST_X(p.g) px, ST_Y(p.g) py,
                   ST_Distance(ST_Transform(s.geom, 26917), p.g) AS d
            FROM gis_infrastructure.road_segments s, p
            WHERE (l_first_hn IS NOT NULL OR r_first_hn IS NOT NULL)
              AND s.geom && ST_Expand(ST_SetSRID(ST_MakePoint(:lon, :lat), 4326), :deg)
            ORDER BY s.geom <-> ST_SetSRID(ST_MakePoint(:lon, :lat), 4326) LIMIT 12"""),
                         {"lon": lon, "lat": lat, "deg": radius_m / 70000}).mappings().all()
        out, pts = [], []
        for r in rows:
            if r["d"] > radius_m:
                continue
            line = np.array(json.loads(r["line_utm"])["coordinates"], float)
            p = np.array([r["px"], r["py"]])
            seg = np.diff(line, axis=0)
            ln2 = np.maximum((seg ** 2).sum(axis=1), 1e-9)
            t = np.clip(((p - line[:-1]) * seg).sum(axis=1) / ln2, 0, 1)
            proj = line[:-1] + t[:, None] * seg
            k = int(np.argmin(np.hypot(*(proj - p).T)))
            lens = np.sqrt(ln2)
            frac = (lens[:k].sum() + t[k] * lens[k]) / lens.sum()
            cross = seg[k, 0] * (p[1] - line[k, 1]) - seg[k, 1] * (p[0] - line[k, 0])
            side = "left" if cross > 0 else "right"
            a, b, st = r[f"{side[0]}_first_hn"], r[f"{side[0]}_last_hn"], r[f"{side[0]}_hn_struct"]
            if a is None or b is None:
                other = "right" if side == "left" else "left"
                a, b, st = r[f"{other[0]}_first_hn"], r[f"{other[0]}_last_hn"], r[f"{other[0]}_hn_struct"]
                side = other
            n = int(round(a + frac * (b - a)))
            s_up = (st or "").upper()
            if s_up.startswith("EVEN") and n % 2:
                n += 1 if n < max(a, b) else -1
            elif s_up.startswith("ODD") and n % 2 == 0:
                n += 1 if n < max(a, b) else -1
            conf = max(0.2, 1 - r["d"] / radius_m) * (0.9 if s_up.startswith(("EVEN", "ODD")) else 0.7)
            out.append({"address": _label(r, n, side), "house_number": n, "seg_id": r["seg_id"], "side": side, "range": [a, b],
                        "distance_m": round(float(r["d"]), 1), "confidence": round(conf, 2), "municipality": r[f"{side[0]}_municipality"],
                        "fraction": round(float(frac), 3), "reasons": ["nearest addressed segment"], "matched": _label(r, n, side)})
            pts.append(_along(line, float(frac), side))
            if len(out) == limit:
                break
        for o, (lo, la) in zip(out, _to_wgs(c, pts)):
            o["lon"], o["lat"] = round(lo, 6), round(la, 6)
    return {"lon": lon, "lat": lat, "results": out}
