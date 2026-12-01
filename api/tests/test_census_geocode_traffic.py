"""Census regression, ORN interpolation geocoder and TPS traffic collisions (real open data)."""
import math

import pytest

from corridorwatch.services.geocode import parse

ANON = {"X-Analyst-Id": ""}


# -------------------------------------------------------------- regression --
def test_regression_auto_theft(client):
    d = client.get("/stats/regression", params={"offence": "Auto Theft"}, headers=ANON).json()
    assert d["n"] >= 150                                     # 158 neighbourhoods, minus any with missing census values
    ols = d["ols"]
    assert 0.3 < ols["r2"] < 0.95 and ols["adj_r2"] < ols["r2"]
    terms = {c["key"]: c for c in ols["coefficients"]}
    assert terms["log_density"]["coef"] < 0 and terms["log_density"]["p"] < 0.01   # dense core: lower rates
    assert all(c["vif"] is None or c["vif"] < 10 for c in ols["coefficients"])     # no severe collinearity
    nb = {c["key"]: c for c in d["negbin"]["coefficients"]}
    assert nb["log_density"]["irr"] < 1 and 0 < d["negbin"]["pseudo_r2"] < 1
    assert d["morans_i_response"]["I"] > 0.2 and d["morans_i_response"]["p_perm"] <= 0.01   # raw rates cluster
    assert -1 < d["morans_i_residuals"]["I"] < d["morans_i_response"]["I"]                 # model absorbs most of it
    assert {"breusch_pagan_p", "jarque_bera_p", "max_cooks_d"} <= set(ols["diagnostics"])
    assert len(d["correlations"]) == 8 and all(-1 <= c["spearman_rho"] <= 1 for c in d["correlations"])
    res = [h["residual"] for h in d["neighbourhoods"]]
    assert res == sorted(res, reverse=True) and abs(sum(res) / len(res)) < 1e-6        # OLS residuals sum to 0


def test_regression_break_and_enter_residuals_flagged(client):
    d = client.get("/stats/regression", params={"offence": "Break and Enter"}).json()
    assert d["ols"]["r2"] < 0.6
    # B&E concentrates downtown in ways the census does not explain: residual clustering is reported.
    assert d["morans_i_residuals"]["p_perm"] < 0.05


# ---------------------------------------------------------------- geocoder --
@pytest.mark.parametrize("q,exp", [
    ("100 Queen St W, Toronto", {"number": 100, "body": "QUEEN", "type": "STREET", "dir": "WEST", "municipality": "TORONTO"}),
    ("Unit 5 - 100 Queen St. W, Toronto ON", {"number": 100, "body": "QUEEN", "type": "STREET", "dir": "WEST"}),
    ("5-290 Bremner Blvd, Toronto", {"number": 290, "body": "BREMNER", "type": "BOULEVARD", "dir": None}),
    ("12 St Clair Ave E, Toronto", {"number": 12, "body": "ST CLAIR", "type": "AVENUE", "dir": "EAST"}),
    ("40 College Street, Toronto, ON M5G 2J3", {"number": 40, "body": "COLLEGE", "municipality": "TORONTO"}),
])
def test_address_parser(q, exp):
    p = parse(q)
    for k, v in exp.items():
        assert p[k] == v, (k, p)


# Civic landmarks: (address, building-centroid lat, lon). Interpolation places the point on the street frontage,
# so the tolerance covers set-back buildings (city halls, the CN Tower).
LANDMARKS = [
    ("100 Queen St W, Toronto", 43.6534, -79.3841), ("40 College St, Toronto", 43.6614, -79.3838),
    ("290 Bremner Blvd, Toronto", 43.6426, -79.3871), ("1 Blue Jays Way, Toronto", 43.6414, -79.3894),
    ("71 Main St W, Hamilton", 43.2563, -79.8711), ("300 Dufferin Ave, London", 42.9849, -81.2453),
    ("200 King St W, Kitchener", 43.4516, -80.4925), ("300 City Centre Dr, Mississauga", 43.5890, -79.6441),
    ("1 Carden St, Guelph", 43.5437, -80.2483), ("2 St Clair Ave W, Toronto", 43.6878, -79.3945),
]


def _m(a, b):
    return math.hypot((a[0] - b[0]) * 111320, (a[1] - b[1]) * 111320 * math.cos(math.radians(a[0])))


def test_geocoder_landmarks(client):
    errs = []
    for q, lat, lon in LANDMARKS:
        r = client.get("/geocode", params={"q": q}, headers=ANON).json()["results"]
        assert r, q
        h = r[0]
        assert h["confidence"] >= 0.85 and h["range"][0] is not None
        errs.append(_m((h["lat"], h["lon"]), (lat, lon)))
    errs.sort()
    assert errs[len(errs) // 2] < 200 and errs[-1] < 400, errs      # median < 200 m, all < 400 m


def test_geocoder_rejects_bad_input_and_flags_out_of_range(client):
    assert client.get("/geocode", params={"q": "Queen Street"}).status_code == 422
    assert client.get("/geocode", params={"q": "12 Nonexistent Rd, Toronto"}).json()["results"] == []
    far = client.get("/geocode", params={"q": "99999 Queen St W, Toronto"}).json()["results"]
    assert not far or (far[0]["confidence"] < 0.5 and any("outside range" in x for x in far[0]["reasons"]))


@pytest.mark.parametrize("q", ["100 Queen St W, Toronto", "200 King St W, Kitchener", "71 Main St W, Hamilton"])
def test_reverse_geocode_round_trip(client, q):
    h = client.get("/geocode", params={"q": q}).json()["results"][0]
    r = client.get("/geocode/reverse", params={"lon": h["lon"], "lat": h["lat"]}).json()["results"][0]
    assert r["seg_id"] == h["seg_id"] and r["house_number"] == h["house_number"] and r["side"] == h["side"]
    assert r["distance_m"] <= 15


def test_reverse_geocode_far_from_roads_is_empty(client):
    assert client.get("/geocode/reverse", params={"lon": -79.1, "lat": 43.55, "radius_m": 100}).json()["results"] == []  # Lake Ontario


# ----------------------------------------------------------------- traffic --
def test_traffic_summary(client):
    d = client.get("/traffic/summary", headers=ANON).json()
    assert d["collisions"] > 100_000 and d["window"][0] >= "2024-10-01"
    assert sum(map(sum, d["dow_hour"])) <= d["collisions"]
    assert d["by_type"]["Property damage"] > d["by_type"]["Injury"] > d["by_type"]["Pedestrian"] > d["by_type"]["Fatal"] > 0
    k = d["ksi"]
    assert k["persons"] == sum(y["fatal"] + y["major"] for y in k["by_year"]) > 5000
    counts = [r["fatal"] + r["major"] for r in k["by_invtype"]]
    assert counts == sorted(counts, reverse=True) and k["by_invtype"][0]["key"] in ("Pedestrian", "Driver")
    assert k["window"][1] <= "2023-12-31"


def test_traffic_hotspots(client):
    d = client.get("/traffic/hotspots", params={"kind": "pedestrian"}).json()
    s = d["summary"]
    assert s["study_area"].startswith("City of Toronto") and s["fdr_q_lt_05"] <= s["raw_p_lt_05"]
    assert s["hot_cells_share_of_incidents"] > 3 * s["hot_cells_share_of_area"]
    hot = [f["properties"] for f in d["features"] if f["properties"]["class"].startswith("Hot")]
    assert hot and all(h["ped"] == h["count"] for h in hot)     # pedestrian subset counts only pedestrian collisions
    top = d["areas"][0]
    assert 43.63 < top["lat"] < 43.68 and -79.42 < top["lon"] < -79.36   # downtown core
    assert client.get("/traffic/hotspots", params={"kind": "teleport"}).status_code == 422
