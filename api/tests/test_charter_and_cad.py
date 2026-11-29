"""Charter s. 8 scoping of sensitive data, the audit chain, 911 CAD correlation and vector tiles."""
from datetime import datetime
from urllib.parse import urlencode

import pytest
from sqlalchemy import create_engine, text
from starlette.websockets import WebSocketDisconnect

from .conftest import A1, A2

ADMIN = create_engine("postgresql+psycopg://corridor:corridor_dev_only@localhost:5434/corridorwatch")


def _ids(key, vehicles):
    out = set()
    for v in key["suspect_vehicles"]:
        if v["vehicle_id"] in vehicles:
            for d in v["devices"]:
                out |= {d["imei"], *d["msisdns"]}
    return out


# ---------------------------------------------------------- Charter s. 8 ---
def test_identity_required_for_sensitive_data(client):
    anon = {"X-Analyst-Id": ""}
    for path in ("/meta", "/spatial/cotravelers", "/tracks/x", "/alpr/reads", "/cad", "/spatial/cad-correlate/x"):
        assert client.get(path, headers=anon).status_code == 401, path
    assert client.get("/layers/places", headers=anon).status_code == 200            # public open data
    assert client.get("/spatial/aoristic-hotspots", headers=anon).status_code == 200


def test_analyst_sees_only_warranted_pings(client, key):
    sup = client.get("/meta").json()["counts"]
    a1 = client.get("/meta", headers=A1).json()["counts"]
    a2 = client.get("/meta", headers=A2).json()["counts"]
    assert sup["investigative_events.cdr_pings"] > a1["investigative_events.cdr_pings"] > 0
    assert a2["investigative_events.cdr_pings"] == 0
    assert 0 < a2["investigative_events.alpr_reads"] < a1["investigative_events.alpr_reads"] < sup["investigative_events.alpr_reads"]
    assert a1["investigative_events.cad_events"] == sup["investigative_events.cad_events"]       # agency records, audited


def test_every_in_scope_ping_is_covered_by_a_warrant(key):
    warranted = _ids(key, key["warrants"]["analyst_01"]["vehicles"])
    dump = key["warrants"]["analyst_01"]["tower_dump"]
    with ADMIN.begin() as c:
        c.execute(text("SET LOCAL ROLE cw_analyst"))
        c.execute(text("SELECT set_config('app.analyst_id', 'analyst_01', true)"))
        rows = c.execute(text("SELECT msisdn, imei, tower_id, ping_utc FROM investigative_events.cdr_pings")).all()
    assert rows
    a, b = datetime.fromisoformat(dump["valid_from"]), datetime.fromisoformat(dump["valid_to"])
    for m, i, t, ts in rows:
        assert m in warranted or i in warranted or (t in dump["towers"] and a <= ts < b), (m, i, t, ts)


def test_cotravelers_are_scoped(client, key):
    sup = {(r["imei_a"], r["imei_b"]) for r in client.get("/spatial/cotravelers").json()["results"]}
    a1 = client.get("/spatial/cotravelers", headers=A1).json()["results"]
    assert client.get("/spatial/cotravelers", headers=A2).json()["results"] == []
    warranted = _ids(key, key["warrants"]["analyst_01"]["vehicles"])
    assert a1 and {(r["imei_a"], r["imei_b"]) for r in a1} <= sup
    for r in a1:                                        # every pair involves at least one warranted handset
        assert r["imei_a"] in warranted or r["imei_b"] in warranted


def test_tracks_and_plates_outside_scope_are_404(client, key):
    sv6 = next(v for v in key["suspect_vehicles"] if v["vehicle_id"] == "SV06")
    imei = sv6["devices"][0]["imei"]
    assert client.get(f"/tracks/{imei}").status_code == 200
    assert client.get(f"/tracks/{imei}", headers=A1).status_code == 404       # SV06 not in analyst_01's orders
    assert client.get(f"/spatial/alpr-correlate/{sv6['plate']}", headers=A1).status_code == 404
    reads = client.get("/alpr/reads", params={"plate": sv6["plate"]}, headers=A2).json()["results"]
    w = key["warrants"]["analyst_02"]
    assert reads and all(w["valid_from"] <= r["read_utc"].replace("Z", "+00:00") < w["valid_to"] for r in reads)


def test_ws_replay_scoped_and_requires_identity(client, key):
    s = key["window_utc"][0]
    e = datetime.fromisoformat(s).replace(day=datetime.fromisoformat(s).day + 1).isoformat()
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(f"/ws/replay?{urlencode({'start': s, 'end': e, 'speed': 0})}") as ws:
            ws.receive_json()
    counts = {}
    for who in ("supervisor_01", "analyst_02"):
        with client.websocket_connect(f"/ws/replay?{urlencode({'start': s, 'end': e, 'speed': 0, 'analyst': who})}") as ws:
            counts[who] = ws.receive_json()["events"]
            while ws.receive_json()["type"] != "end":
                pass
    assert counts["analyst_02"] < counts["supervisor_01"]
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws/rtoc?analyst=analyst_01") as ws:
            ws.receive_json()


def test_sensitive_access_is_audited_and_chain_verifies(client):
    with ADMIN.connect() as c:
        before = c.execute(text("SELECT count(*) FROM governance.audit_log WHERE analyst_id = 'analyst_01'")).scalar_one()
    client.get("/spatial/cotravelers", headers=A1)
    client.get("/cad", params={"types": "Domestic"}, headers=A1)
    with ADMIN.connect() as c:
        rows = c.execute(text("""SELECT action_type FROM governance.audit_log WHERE analyst_id = 'analyst_01'
                                 ORDER BY seq DESC LIMIT 2""")).scalars().all()
        after = c.execute(text("SELECT count(*) FROM governance.audit_log WHERE analyst_id = 'analyst_01'")).scalar_one()
        assert c.execute(text("SELECT count(*) FROM governance.verify_audit_chain()")).scalar_one() == 0
    assert after == before + 2 and set(rows) == {"COTRAVELERS", "CAD_VIEW"}
    with pytest.raises(Exception):
        with ADMIN.begin() as c:
            c.execute(text("DELETE FROM governance.audit_log"))


def test_public_reader_cannot_read_sensitive_tables():
    eng = create_engine("postgresql+psycopg://cw_reader:cw_reader_dev_only@localhost:5434/corridorwatch")
    with eng.connect() as c:
        assert c.execute(text("SELECT count(*) FROM gis_infrastructure.road_segments")).scalar_one() > 0
        with pytest.raises(Exception):
            c.execute(text("SELECT count(*) FROM investigative_events.cdr_pings"))


# ------------------------------------------------------------------ CAD -----
def test_cad_volume_and_types(client):
    fc = client.get("/cad", params={"limit": 50000}).json()
    assert len(fc["features"]) > 3000
    types = {f["properties"]["event_type"] for f in fc["features"]}
    assert {"MVC - Property Damage", "Domestic", "Hotel Complaint - HT Indicators"} <= types
    p = fc["features"][0]["properties"]
    assert p["priority"] in range(1, 6) and fc["features"][0]["geometry"]["type"] == "Point"


def test_background_cad_lies_on_real_roads():
    with ADMIN.connect() as c:
        share = c.execute(text("""
            SELECT avg((EXISTS (SELECT 1 FROM gis_infrastructure.road_segments r
                               WHERE ST_DWithin(r.geom_3857, ST_Transform(c.geom, 3857), 2)))::int)
            FROM (SELECT geom FROM investigative_events.cad_events WHERE location_text <> 'Hotel / motel lot' LIMIT 300) c""")).scalar_one()
    assert share > 0.95


def test_cad_correlate_recovers_scenario_calls(client, key):
    dev = {d["device_id"]: d for v in key["suspect_vehicles"] for d in v["devices"]}
    by_v: dict[str, list] = {}
    for e in key["scenario_cad"]:
        by_v.setdefault(e["vehicle_id"], []).append(e)
    tp = fp = fn = 0
    for vid, evs in by_v.items():
        truth = {e["cad_id"] for e in evs}
        got = {r["cad_id"] for r in client.get(f"/spatial/cad-correlate/{dev[evs[0]['devices'][0]]['imei']}").json()["results"]}
        tp, fp, fn = tp + len(truth & got), fp + len(got - truth), fn + len(truth - got)
    assert tp / (tp + fn) >= 0.75 and tp / (tp + fp) >= 0.65


def test_cad_plate_match_ranks_first_and_is_precise(client, key):
    plates = {v["vehicle_id"]: v["plate"] for v in key["suspect_vehicles"]}
    dev = {d["device_id"]: d for v in key["suspect_vehicles"] for d in v["devices"]}
    truth = {e["cad_id"] for e in key["scenario_cad"]}
    matched = 0
    for vid in {e["vehicle_id"] for e in key["scenario_cad"]}:
        e = next(x for x in key["scenario_cad"] if x["vehicle_id"] == vid)
        res = client.get(f"/spatial/cad-correlate/{dev[e['devices'][0]]['imei']}", params={"plate": plates[vid]}).json()["results"]
        flags = [r["plate_match"] for r in res]
        assert flags == sorted(flags, reverse=True)                  # plate matches first
        for r in res:
            if r["plate_match"]:
                matched += 1
                assert r["cad_id"] in truth
    assert matched >= 10


# ---------------------------------------------------------- vector tiles ---
def test_road_vector_tiles(client):
    t = client.get("/tiles/roads/12/1142/1494.pbf", headers={"X-Analyst-Id": ""})   # downtown Toronto
    assert t.status_code == 200 and t.headers["content-type"] == "application/vnd.mapbox-vector-tile" and len(t.content) > 10000
    low = client.get("/tiles/roads/7/35/46.pbf")                                       # whole corridor, majors only
    assert low.status_code == 200 and 0 < len(low.content) < len(t.content) * 4
    assert client.get("/tiles/roads/3/99/0.pbf").status_code == 404
