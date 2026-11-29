"""GET /spatial/cotravelers must find every embedded co-travelling handset pair."""


def _pairs(r):
    return {(x["imei_a"], x["imei_b"]) for x in r.json()["results"]}


def test_default_thresholds_full_recall_high_precision(client, truth_pairs):
    r = client.get("/spatial/cotravelers")
    assert r.status_code == 200
    found = _pairs(r)
    assert truth_pairs["all"] <= found, f"missed {truth_pairs['all'] - found}"
    precision = len(found & truth_pairs["all"]) / len(found)
    assert precision >= 0.85, f"precision {precision:.2f}"


def test_spec_thresholds_are_recall_oriented(client, truth_pairs):
    """Spec defaults (>=4 towers, any municipalities, 1 day) catch everything but are noisy —
    the reason the API defaults are stricter (calibrated on synthetic data; re-tune on real returns)."""
    found = _pairs(client.get("/spatial/cotravelers", params={"min_towers": 4, "min_municipalities": 1, "min_days": 1}))
    strict = _pairs(client.get("/spatial/cotravelers"))
    assert truth_pairs["all"] <= found and len(found) > len(strict)


def test_all_suspect_vehicle_pairs_and_convoy(client, truth_pairs):
    found = _pairs(client.get("/spatial/cotravelers"))
    assert truth_pairs["suspects"] <= found                       # 5 clean/dirty pairs + 5 crews x 3 pairs
    assert len(truth_pairs["suspects"]) == 20
    assert truth_pairs["convoy"] <= found                         # cross-vehicle convoy SV03/SV04


def test_innocent_couples_are_flagged_as_expected(client, truth_pairs):
    """Couples genuinely co-travel; the analytic cannot (and should not claim to) tell intent."""
    found = _pairs(client.get("/spatial/cotravelers"))
    assert truth_pairs["couples"] <= found and len(truth_pairs["couples"]) == 3


def test_sim_swap_reported_under_one_handset(client, key):
    swapped = [d for v in key["suspect_vehicles"] for d in v["devices"] if d["sim_swap_utc"]]
    res = client.get("/spatial/cotravelers").json()["results"]
    for d in swapped:
        rows = [x for x in res if d["imei"] in (x["imei_a"], x["imei_b"])]
        side = [x["msisdns_a"] if x["imei_a"] == d["imei"] else x["msisdns_b"] for x in rows]
        assert any(set(s) == set(d["msisdns"]) for s in side), "both SIMs of the swapped handset appear"


def test_results_cross_municipalities_and_days(client):
    for x in client.get("/spatial/cotravelers").json()["results"]:
        assert x["distinct_towers"] >= 12 and x["distinct_municipalities"] >= 3 and x["distinct_days"] >= 2
        assert len(set(x["municipalities"])) == x["distinct_municipalities"]


def test_time_window_filter(client, key, truth_pairs):
    days = sorted(key["convoy"]["days"])
    start = key["window_utc"][0]
    r = client.get("/spatial/cotravelers", params={"start": start, "end": start, "min_towers": 2})
    assert r.json()["results"] == []
