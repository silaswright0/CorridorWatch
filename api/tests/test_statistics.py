"""Statistics module: Gi*, Knox, forecasts/EWMA, Moran's I and FDR — unit tests on planted patterns
plus integration tests on the real TPS occurrences."""
import numpy as np
import pytest

from corridorwatch.services import stats

from .conftest import A1


# ------------------------------------------------------------- unit ---------
def test_bh_fdr_matches_reference():
    p = np.array([0.01, 0.04, 0.03, 0.005, 0.2])
    # R: p.adjust(c(.01,.04,.03,.005,.2), "BH") -> 0.025 0.05 0.05 0.025 0.2
    assert np.allclose(stats.bh_fdr(p), [0.025, 0.05, 0.05, 0.025, 0.2])


def test_gi_star_finds_planted_hotspot_and_is_null_on_noise():
    rng = np.random.default_rng(1)
    g = np.array([(x * 100.0, y * 100.0) for x in range(30) for y in range(30)])
    v = rng.poisson(2, len(g)).astype(float)
    hot = (np.abs(g[:, 0] - 1500) <= 200) & (np.abs(g[:, 1] - 1500) <= 200)
    v[hot] += 12
    z, p = stats.gi_star(v, g, 150)
    q = stats.bh_fdr(p)
    centre = np.argmin(np.linalg.norm(g - [1500, 1500], axis=1))
    assert z[centre] > 5 and q[centre] < 0.01
    assert (q[~hot] < 0.05).mean() < 0.05                 # few false hot spots away from the plant
    z0, p0 = stats.gi_star(rng.poisson(2, len(g)).astype(float), g, 150)
    assert (stats.bh_fdr(p0) < 0.05).sum() <= 5            # pure noise: FDR keeps (almost) nothing


def test_knox_detects_planted_near_repeats_not_random():
    rng = np.random.default_rng(2)
    xy = rng.uniform(0, 10000, (600, 2))
    t = rng.uniform(0, 365, 600)
    base = rng.choice(600, 60, replace=False)              # each seeds a repeat within 100 m and 5 days
    rep_xy = xy[base] + rng.normal(0, 40, (60, 2))
    rep_t = t[base] + rng.uniform(0, 5, 60)
    k = stats.knox(np.r_[xy, rep_xy], np.r_[t, rep_t], s_band=200, n_s=3, t_band=7, n_t=4, permutations=199)
    assert k["knox_ratio"][0][0] > 2 and k["p"][0][0] <= 0.01
    k0 = stats.knox(xy, t, s_band=200, n_s=3, t_band=7, n_t=4, permutations=199)
    assert k0["p"][0][0] > 0.01


def test_morans_i_positive_for_smooth_field_and_null_for_noise():
    n = 15
    idx = np.arange(n * n).reshape(n, n)
    W = np.zeros((n * n, n * n))
    for r in range(n):
        for c in range(n):
            for dr, dc in ((0, 1), (1, 0), (0, -1), (-1, 0)):
                if 0 <= r + dr < n and 0 <= c + dc < n:
                    W[idx[r, c], idx[r + dr, c + dc]] = 1
    smooth = np.add.outer(np.arange(n), np.arange(n)).ravel().astype(float)
    m = stats.morans_i(smooth, W, 199)
    assert m["I"] > 0.8 and m["p_perm"] <= 0.01
    noise = np.random.default_rng(3).normal(size=n * n)
    assert stats.morans_i(noise, W, 199)["p_perm"] > 0.01


def test_ewma_limits_and_forecast_intervals():
    rng = np.random.default_rng(4)
    t = np.arange(160)
    y = rng.poisson(20 + 5 * np.sin(2 * np.pi * t / 52.18)).astype(float)
    y[-2] = 60                                             # planted spike
    r = stats.fit_forecast(y, horizon=4, holdout=8)
    assert r["seasonal"]
    fc = r["forecast"]
    assert np.all(fc["lo95"] <= fc["lo80"]) and np.all(fc["lo80"] <= fc["mean"]) and np.all(fc["mean"] <= fc["hi80"])
    assert np.all(fc["hi80"] <= fc["hi95"])
    assert y[-2] > r["one_step"]["hi"][-2]                 # spike exceeds its one-step 95 % interval
    e, ucl = stats.ewma_alerts(r["one_step"]["z"])
    assert ucl[0] < ucl[-1] and abs(ucl[-1] - 3 * np.sqrt(0.2 / 1.8)) < 1e-6


# ----------------------------------------------------- integration (real) ---
def test_gi_hotspots_real_tps(client):
    r = client.get("/stats/hotspots", params={"offence": "Auto Theft"}, headers={"X-Analyst-Id": ""})
    assert r.status_code == 200                            # public open data: no identity needed
    d = r.json()
    s = d["summary"]
    assert s["incidents"] > 6000 and s["cells"] > 1000
    assert s["fdr_q_lt_05"] <= s["raw_p_lt_05"]            # FDR can only remove discoveries
    hot = [f for f in d["features"] if f["properties"]["class"].startswith("Hot")]
    assert hot and all(f["properties"]["z"] > 0 for f in hot)
    assert s["hot_cells_share_of_incidents"] > 3 * s["hot_cells_share_of_area"]   # concentration
    assert client.get("/stats/hotspots", params={"cell_m": 500, "band_m": 300}).status_code == 422


def test_knox_real_break_and_enter_near_repeat(client):
    d = client.get("/stats/knox", params={"offence": "Break and Enter", "permutations": 199}).json()
    assert d["events"] > 5000 and d["pairs"] > 10000
    assert d["knox_ratio"][0][0] > 1.2 and d["p"][0][0] <= 0.01     # same-week, within-200 m excess
    assert len(d["observed"]) == 5 and len(d["observed"][0]) == 5
    assert client.get("/stats/knox", params={"offence": "Robbery"}).status_code == 422


def test_forecasts_per_division(client):
    d = client.get("/stats/forecast", params={"offence": "Auto Theft"}).json()
    divs = {x["division"] for x in d["divisions"]}
    assert "ALL" in divs and len(divs) >= 15
    tot = next(x for x in d["divisions"] if x["division"] == "ALL")
    for f in tot["forecast"]:
        assert 0 <= f["lo95"] <= f["lo80"] <= f["mean"] <= f["hi80"] <= f["hi95"]
    for h in tot["history"]:
        assert h["exceeds_pi"] == (h["observed"] > h["hi95"])
    bt = d["backtest_all"]
    assert bt["coverage95"] >= 0.75 and bt["mae_model"] < tot["mean_weekly"]


def test_profiles_frequency_tables(client):
    d = client.get("/stats/profiles", params={"offence": "Break and Enter"}).json()
    assert d["incidents"] > 5000
    assert abs(sum(p["share"] for p in d["premises"]) - 1) < 0.01
    assert sum(map(sum, d["dow_hour"])) == d["incidents"]
    sub = client.get("/stats/profiles", params={"offence": "Break and Enter", "division": "D52"}).json()
    assert 0 < sub["incidents"] < d["incidents"] and sub["divisions"][0]["key"] == "D52"


def test_profiles_and_series_bad_offence(client):
    assert client.get("/stats/profiles", params={"offence": "Arson"}).status_code == 422


@pytest.mark.parametrize("who", [A1])
def test_cad_analytics_requires_identity_and_is_audited(client, who):
    from sqlalchemy import create_engine, text
    assert client.get("/cad/analytics", headers={"X-Analyst-Id": ""}).status_code == 401
    admin = create_engine("postgresql+psycopg://corridor:corridor_dev_only@localhost:5434/corridorwatch")
    with admin.connect() as c:
        before = c.execute(text("SELECT count(*) FROM governance.audit_log WHERE action_type = 'CAD_ANALYTICS'")).scalar_one()
    d = client.get("/cad/analytics", headers=who).json()
    with admin.connect() as c:
        after = c.execute(text("SELECT count(*) FROM governance.audit_log WHERE action_type = 'CAD_ANALYTICS'")).scalar_one()
    assert after == before + 1
    hd = d["hour_dow"]
    assert hd["total"] == sum(hd["by_hour"]) == sum(hd["by_dow"]) > 3000
    mp = d["micro_places"]
    assert mp["calls"] == hd["total"] and 0 < mp["top_10pct_share"] <= 1
    assert mp["top_1pct_share"] <= mp["top_5pct_share"] <= mp["top_10pct_share"] <= mp["top_25pct_share"]
    for w in d["overall_windows"]:
        assert w["lift"] == pytest.approx(w["share_of_calls"] / w["share_of_time"], rel=0.05)
    assert d["overall_windows"][0]["calls"] >= d["overall_windows"][-1]["calls"]
    tor = client.get("/cad/analytics", params={"municipality": "Toronto", "unit": "segment"}, headers=who).json()
    assert 0 < tor["hour_dow"]["total"] < hd["total"] and tor["micro_places"]["unit"] == "segment"
    assert [x["municipality"] for x in tor["deployment"]] == ["Toronto"]


def test_deployment_windows_wrap_and_do_not_overlap():
    from corridorwatch.services.cad_analytics import deployment_windows
    m = np.zeros((7, 24))
    m[6, 22:24] = 10                                       # Sunday 22-24
    m[0, 0:2] = 10                                         # Monday 00-02 -> one wrapped 4-h block
    m[2, 12] = 3
    w = deployment_windows(m, 4, 3)
    assert w[0]["start"] == "Sun 22:00" and w[0]["end"] == "Mon 02:00" and w[0]["calls"] == 40
    assert w[1]["calls"] == 3 and len(w) == 2
