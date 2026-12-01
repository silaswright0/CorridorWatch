"""Crime series / MO detection: planted-series recovery (unit) and the real TPS occurrences (integration)."""
import numpy as np

from corridorwatch.services.series import st_mo_dbscan


def test_st_mo_dbscan_recovers_planted_series():
    rng = np.random.default_rng(7)
    n = 3000
    xy = rng.uniform(0, 20000, (n, 2))
    t = rng.uniform(0, 365, n)
    hr = rng.integers(0, 24, n).astype(float)
    mo = rng.integers(0, 6, n)
    # Planted series: 8 commercial B&Es (MO key 9) within 250 m, 9 days, 02:00 +/- 1 h.
    sxy = np.array([5000, 5000]) + rng.normal(0, 80, (8, 2))
    st = 100 + np.sort(rng.uniform(0, 9, 8))
    sh = np.array([1, 2, 2, 3, 1, 2, 3, 2], float)
    # Decoy: same place/time but mixed MO keys -> must not form a series.
    dxy = np.array([12000, 12000]) + rng.normal(0, 80, (8, 2))
    lab = st_mo_dbscan(np.r_[xy, sxy, dxy], np.r_[t, st, st], np.r_[hr, sh, sh],
                       np.r_[mo, np.full(8, 9), np.arange(10, 18)], 400, 10, 3, 4)
    planted = lab[n:n + 8]
    assert (planted >= 0).all() and len(set(planted)) == 1
    assert (lab == planted[0]).sum() == 8                  # no background incident absorbed
    assert (lab[n + 8:] == -1).all()


def test_series_real_tps(client):
    d = client.get("/series").json()
    assert d["incidents_scanned"] > 12000 and d["clusters"] >= d["likely_series"] > 0
    s = d["series"][0]
    assert s["likely_series"] and s["q"] < 0.05 and s["incidents"] >= 4
    assert len(s["members"]) == s["incidents"]
    for x in d["series"]:
        assert x["incidents"] > x["expected_in_window"]
        assert x["first_date"] <= x["last_date"]
    only = client.get("/series", params={"likely_only": True}).json()["series"]
    assert all(x["likely_series"] for x in only)
    tight = client.get("/series", params={"eps_m": 150, "eps_days": 3}).json()
    assert tight["clusters"] <= d["clusters"]
