"""ALPR <-> CDR correlation, aoristic temporal weights, KDE hotspots, layers and tracks."""
import math

import pytest

HOTSPOTS = {"Etobicoke - Hwy 401/427": (-79.585, 43.700), "Yorkdale - Hwy 401/400": (-79.455, 43.725),
            "Mississauga Heartland": (-79.695, 43.610)}


def _km(lon1, lat1, lon2, lat2):
    dx = (lon1 - lon2) * 111.32 * math.cos(math.radians((lat1 + lat2) / 2))
    return math.hypot(dx, (lat1 - lat2) * 110.57)


@pytest.mark.parametrize("idx", range(10))
def test_alpr_correlate_ranks_vehicle_devices_first(client, key, idx):
    v = key["suspect_vehicles"][idx]
    r = client.get(f"/spatial/alpr-correlate/{v['plate']}")
    assert r.status_code == 200
    body = r.json()
    own = {d["imei"] for d in v["devices"]}
    top = [d["imei"] for d in body["devices"][:len(own)]]
    if v["vehicle_id"] in ("SV03", "SV04"):          # convoy partner's devices legitimately score high too
        assert len(own & set(body["devices"][i]["imei"] for i in range(len(own) * 2))) == len(own)
    else:
        assert set(top) == own, f"{v['vehicle_id']}: {top}"
    own_ratios = [d["match_ratio"] for d in body["devices"] if d["imei"] in own]
    others = [float(d["match_ratio"]) for d in body["devices"] if d["imei"] not in own]
    assert min(map(float, own_ratios)) >= 0.35
    if v["vehicle_id"] not in ("SV03", "SV04"):
        assert max(others, default=0) < 0.2


def test_alpr_fuzzy_includes_ocr_misreads(client, key):
    for v in key["suspect_vehicles"]:
        exact = client.get(f"/spatial/alpr-correlate/{v['plate']}").json()["reads"]
        fuzzy = client.get(f"/spatial/alpr-correlate/{v['plate']}", params={"fuzzy": True}).json()["reads"]
        assert len(fuzzy) >= len(exact)
        if len(fuzzy) > len(exact):
            extra = [x for x in fuzzy if x["plate_number"] != v["plate"]]
            assert all(x["confidence_pct"] < 90 for x in extra)
            return
    pytest.fail("no OCR misread found for any suspect plate")


def test_alpr_unknown_plate_404(client):
    assert client.get("/spatial/alpr-correlate/ZZZZ999").status_code == 404


def test_aoristic_weights_conserve_mass(client):
    b = client.get("/spatial/aoristic-hotspots").json()
    assert b["occurrences"] == 1500
    assert abs(b["total_weight"] - b["occurrences"]) < 1e-3
    assert abs(sum(map(sum, b["dow_hour"])) - b["occurrences"]) < 1e-2


def test_aoristic_auto_theft_is_overnight(client):
    b = client.get("/spatial/aoristic-hotspots", params={"offence": "Auto Theft"}).json()
    h = b["hourly"]
    night = sum(h[x] for x in (22, 23, 0, 1, 2, 3, 4, 5))
    assert night / b["total_weight"] > 0.6
    assert max(range(24), key=lambda i: h[i]) in (23, 0, 1, 2)
    assert h[14] < 0.01 * b["total_weight"]


def test_kde_hotspots_find_seeded_clusters(client):
    cells = client.get("/spatial/aoristic-hotspots", params={"offence": "Auto Theft", "top": 200}).json()["kde"]["cells"]
    dens = [c["density_per_km2"] for c in cells]
    assert dens == sorted(dens, reverse=True)
    top = cells[0]
    assert min(_km(top["lon"], top["lat"], *p) for p in HOTSPOTS.values()) < 1.5
    for name, p in HOTSPOTS.items():
        assert any(_km(c["lon"], c["lat"], *p) < 1.5 for c in cells), name


def test_kde_hour_filter_reduces_mass(client):
    allh = client.get("/spatial/aoristic-hotspots", params={"offence": "Auto Theft", "top": 1}).json()["kde"]["cells"][0]
    day = client.get("/spatial/aoristic-hotspots", params={"offence": "Auto Theft", "top": 1,
                                                           "hours": "10,11,12,13"}).json()["kde"]["cells"]
    assert not day or day[0]["density_per_km2"] < 0.1 * allh["density_per_km2"]
    assert client.get("/spatial/aoristic-hotspots", params={"hours": "25"}).status_code == 422


def test_layers_geojson(client):
    for name, geom in (("towers", "Polygon"), ("roads", "MultiLineString"), ("gantries", "Point"), ("places", "Point")):
        fc = client.get(f"/layers/{name}").json()
        assert fc["type"] == "FeatureCollection" and fc["features"]
        assert fc["features"][0]["geometry"]["type"] == geom
    toronto = client.get("/layers/towers", params={"bbox": "-79.5,43.6,-79.3,43.8"}).json()["features"]
    allt = client.get("/layers/towers").json()["features"]
    assert 0 < len(toronto) < len(allt)
    assert client.get("/layers/towers", params={"bbox": "1,2"}).status_code == 422


def test_track_returns_ta_rings(client, key):
    d = key["suspect_vehicles"][0]["devices"][1]
    fc = client.get(f"/tracks/{d['imei']}").json()
    assert len(fc["features"]) > 50
    f = fc["features"][0]
    assert f["geometry"]["type"] == "MultiPolygon" and f["properties"]["ta_outer_m"] > f["properties"]["ta_inner_m"]
    times = [x["properties"]["ping_utc"] for x in fc["features"]]
    assert times == sorted(times)
    assert set(x["properties"]["msisdn"] for x in fc["features"]) == set(d["msisdns"])


def test_meta_and_health(client):
    m = client.get("/meta").json()
    assert m["counts"]["investigative_events.cdr_pings"] > 40000 and m["tower_sources"]
    assert client.get("/health").json()["status"] == "ok"
