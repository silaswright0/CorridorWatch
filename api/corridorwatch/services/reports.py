"""Weekly crime bulletin (PDF, reportlab + matplotlib) and Excel export (openpyxl) of the analytic tables.

Both include 911 CAD content, so the caller runs them under the analyst's scope and audits them.
Text in the PDF stays within Latin-1 (built-in Helvetica)."""
from __future__ import annotations

import io
import json
from datetime import date, datetime, time, timedelta, timezone

import numpy as np
from sqlalchemy import Connection, text

from ..db import engine
from . import cad_analytics, series, stats

OFFENCES = ("Auto Theft", "Break and Enter")


def bulletin_week(data_end: date, week_end: date | None) -> tuple[date, date]:
    """[Monday, next Monday) of the last complete week ending on or before week_end (default: data end)."""
    last = (week_end or data_end - timedelta(days=1))
    last = min(last, data_end - timedelta(days=1))
    sunday = last - timedelta(days=(last.isoweekday() % 7))
    return sunday - timedelta(days=6), sunday + timedelta(days=1)


def area_names(conn: Connection, areas: list[dict], cell_m: float, offence: str, d0: date, d1: date) -> list[dict]:
    """Most common neighbourhood and premises of the area's incidents."""
    out = []
    for a in areas:
        r = conn.execute(text("""
            SELECT mode() WITHIN GROUP (ORDER BY neighbourhood), mode() WITHIN GROUP (ORDER BY premises_type)
            FROM investigative_events.occurrences o
            WHERE offence_type = :o AND occ_local_date >= :d0 AND occ_local_date < :d1
              AND (floor(ST_X(ST_Transform(geom, 26917)) / :c)::int, floor(ST_Y(ST_Transform(geom, 26917)) / :c)::int)
                  IN (SELECT (x->>0)::int, (x->>1)::int FROM jsonb_array_elements(CAST(:ids AS jsonb)) x)"""),
                         {"o": offence, "d0": d0, "d1": d1, "c": cell_m, "ids": json.dumps(a["cell_ids"])}).one()
        out.append({**a, "neighbourhood": (r[0] or "").replace("’", "'"), "premises": r[1] or ""})
    return out


def collect(cad_conn: Connection, week_end: date | None = None) -> dict:
    """Everything the bulletin and the Excel export need. `cad_conn` is an analyst-scoped connection."""
    with engine().connect() as c:
        lo, hi = c.execute(text("SELECT min(occ_local_date), max(occ_local_date) + 1 FROM investigative_events.occurrences")).one()
    w0, w1 = bulletin_week(hi, week_end)
    trail0 = w1 - timedelta(days=28)
    out = {"week": (w0, w1), "data_window": (lo, hi), "offences": {}}
    with engine().connect() as c:
        for o in OFFENCES:
            wk = c.execute(text("""SELECT count(*) FILTER (WHERE occ_local_date >= :w0),
                                          count(*) FILTER (WHERE occ_local_date < :w0) / 4.0
                                   FROM investigative_events.occurrences
                                   WHERE offence_type = :o AND occ_local_date >= :p0 AND occ_local_date < :w1"""),
                           {"o": o, "w0": w0, "w1": w1, "p0": w0 - timedelta(days=28)}).one()
            gi = stats.hotspots(o, trail0, w1, 500, 750)
            hot = area_names(c, gi["areas"][:8], 500, o, trail0, w1)
            gi_year = stats.hotspots(o, lo, hi, 500, 750)
            out["offences"][o] = {
                "this_week": int(wk[0]), "prev4_mean": float(wk[1]), "gi": gi, "gi_year_summary": gi_year["summary"],
                "hot": hot,
                "profile_week": series.profiles(o, w0, w1), "profile_year": series.profiles(o, lo, hi),
                "forecast": stats.division_forecasts(o, 4, 8),
                "knox": stats.knox_from_db(o, lo, hi, 200, 5, 7, 4, 999),
            }
    ser = series.detect_series(max(lo, w1 - timedelta(days=120)), w1)
    out["series"] = [s for s in ser["series"] if s["likely_series"]]
    out["series_meta"] = {k: v for k, v in ser.items() if k != "series"}
    # CAD (synthetic, its own window): the last 7 days of the CAD data, plus the full window for deployment.
    c0, c1 = cad_conn.execute(text("SELECT min(received_utc), max(received_utc) FROM investigative_events.cad_events")).one()
    if c0:
        e = c1 + timedelta(seconds=1)
        s7 = e - timedelta(days=7)
        hd = cad_analytics.hour_dow(cad_conn, c0, e, None, 5, None)
        out["cad"] = {"window": (c0, e), "hour_dow": hd,
                      "windows": cad_analytics.deployment_windows(np.array(hd["matrix"]), 4, 5),
                      "deployment": cad_analytics.deployment(cad_conn, c0, e, None, 5, 4),
                      "grid": cad_analytics.grid_hotspots(cad_conn, c0, e, None, 5, None, 1000, 10),
                      "power_few": cad_analytics.micro_places(cad_conn, c0, e, None, 5, None, 15, "grid", 500),
                      "notable": cad_analytics.notable_calls(cad_conn, s7, e, 12), "notable_window": (s7, e)}
    try:
        from . import traffic
        out["traffic"] = traffic.summary()
        out["traffic_hot"] = traffic.hotspots("all")
    except Exception:  # noqa: BLE001  (traffic data not loaded)
        out["traffic"] = None
    try:
        from . import regression
        out["regression"] = {o: regression.neighbourhood_regression(o, lo, hi) for o in OFFENCES}
    except Exception:  # noqa: BLE001  (census not loaded)
        out["regression"] = None
    return out


# ------------------------------------------------------------------ charts --
def _png(fig) -> io.BytesIO:
    b = io.BytesIO()
    fig.savefig(b, format="png", dpi=160, bbox_inches="tight")
    import matplotlib.pyplot as plt
    plt.close(fig)
    b.seek(0)
    return b


def _mpl():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    plt.rcParams.update({"font.size": 7, "axes.spines.top": False, "axes.spines.right": False, "axes.titlesize": 8})
    return plt


GI_HEX = {"Hot spot 99%": "#d73027", "Hot spot 95%": "#fc8d59", "Hot spot 90%": "#fee090",
          "Cold spot 90%": "#e0f3f8", "Cold spot 95%": "#91bfdb", "Cold spot 99%": "#4575b4", "Not significant": "#eeeeee"}


def chart_gi(gi: dict, title: str, hoods=None):
    plt = _mpl()
    from matplotlib.patches import Polygon as MPoly
    fig, ax = plt.subplots(figsize=(3.6, 3.0))
    if hoods:
        for g in hoods:
            for poly in g:
                ax.plot([p[0] for p in poly[0]], [p[1] for p in poly[0]], color="#bbbbbb", lw=0.3)
    for cell in gi["cells"]:
        if cell["class"] == "Not significant":
            continue
        ring = cell["geometry"]["coordinates"][0]
        ax.add_patch(MPoly(ring, closed=True, fc=GI_HEX[cell["class"]], ec="none"))
    xs = [c["lon"] for c in gi["cells"]]
    ys = [c["lat"] for c in gi["cells"]]
    if xs:
        ax.set_xlim(min(xs) - 0.01, max(xs) + 0.01)
        ax.set_ylim(min(ys) - 0.01, max(ys) + 0.01)
    ax.set_aspect(1 / np.cos(np.radians(43.7)))
    ax.set_xticks([])
    ax.set_yticks([])
    ax.set_title(title)
    for k in ("Hot spot 99%", "Hot spot 95%", "Hot spot 90%", "Cold spot 95%"):
        ax.plot([], [], "s", color=GI_HEX[k], label=k)
    ax.legend(loc="lower right", fontsize=5, frameon=False)
    return _png(fig)


def chart_bars(rows: list[dict], title: str, color: str, compare: list[dict] | None = None):
    plt = _mpl()
    fig, ax = plt.subplots(figsize=(3.6, 1.9))
    keys = [r["key"] for r in rows[:7]][::-1]
    ax.barh(keys, [r["share"] * 100 for r in rows[:7]][::-1], color=color, label="this week")
    if compare:
        cm = {r["key"]: r["share"] * 100 for r in compare}
        ax.plot([cm.get(k, 0) for k in keys], keys, "|", color="#222222", ms=9, mew=1.5, label="12-month share")
        ax.legend(fontsize=5, frameon=False, loc="lower right")
    ax.set_xlabel("% of incidents")
    ax.set_title(title)
    return _png(fig)


def chart_hours(week: list[list[int]], year: list[list[int]], title: str):
    plt = _mpl()
    fig, ax = plt.subplots(figsize=(3.6, 1.7))
    w = np.array(week).sum(axis=0)
    y = np.array(year).sum(axis=0)
    ax.bar(range(24), w / max(w.sum(), 1) * 100, color="#f97316", label="this week")
    ax.plot(range(24), y / max(y.sum(), 1) * 100, color="#222222", lw=1, label="12 months")
    ax.set_xticks([0, 3, 6, 9, 12, 15, 18, 21])
    ax.set_xlabel("hour of occurrence")
    ax.set_ylabel("%")
    ax.legend(fontsize=5, frameon=False)
    ax.set_title(title)
    return _png(fig)


def chart_forecast(d: dict, title: str):
    plt = _mpl()
    fig, ax = plt.subplots(figsize=(7.2, 1.9))
    h = d["history"]
    f = d["forecast"]
    xs = list(range(len(h) + len(f)))
    lo = [x["lo95"] for x in h] + [x["lo95"] for x in f]
    hi = [x["hi95"] for x in h] + [x["hi95"] for x in f]
    ax.fill_between(xs, lo, hi, color="#38bdf8", alpha=0.25, lw=0, label="95% interval")
    ax.plot(xs, [x["expected"] for x in h] + [x["mean"] for x in f], "--", color="#0284c7", lw=1, label="expected / forecast")
    ax.plot(range(len(h)), [x["observed"] for x in h], color="#111111", lw=1.2, label="observed")
    al = [k for k, x in enumerate(h) if x["exceeds_pi"] or x["ewma_alert"]]
    ax.plot(al, [h[k]["observed"] for k in al], "o", color="#e11d48", ms=4, label="alert")
    ax.axvline(len(h) - 0.5, color="#888888", lw=0.6, ls=":")
    labels = [x["week"][5:] for x in h] + [x["week"][5:] for x in f]
    ax.set_xticks(xs[::4])
    ax.set_xticklabels(labels[::4])
    ax.set_ylabel("incidents / week")
    ax.set_title(title)
    ax.legend(fontsize=5, frameon=False, ncol=4, loc="upper left")
    return _png(fig)


def chart_matrix(m: list[list[int]], title: str):
    plt = _mpl()
    fig, ax = plt.subplots(figsize=(3.6, 1.6))
    ax.imshow(np.array(m), aspect="auto", cmap="Oranges")
    ax.set_yticks(range(7))
    ax.set_yticklabels(["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"])
    ax.set_xticks([0, 6, 12, 18, 23])
    ax.set_xlabel("hour")
    ax.set_title(title)
    return _png(fig)


# -------------------------------------------------------------------- PDF ---
def _latin1(s) -> str:
    return (str(s).replace("–", "-").replace("—", "-").replace("’", "'").replace("≤", "<=")
            .replace("≥", ">=").replace("×", "x").encode("latin-1", "replace").decode("latin-1"))


def build_bulletin_pdf(data: dict, analyst_id: str) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Image, KeepTogether, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    ss = getSampleStyleSheet()
    H1 = ParagraphStyle("h1", parent=ss["Heading1"], fontSize=15, spaceAfter=2)
    H2 = ParagraphStyle("h2", parent=ss["Heading2"], fontSize=11, spaceBefore=6, spaceAfter=3, textColor=colors.HexColor("#9a3412"))
    B = ParagraphStyle("b", parent=ss["BodyText"], fontSize=8, leading=10)
    S = ParagraphStyle("s", parent=B, fontSize=6.5, leading=8, textColor=colors.HexColor("#555555"))
    P = lambda t, st=B: Paragraph(_latin1(t), st)   # noqa: E731

    def table(rows, widths, head=True):
        t = Table([[_latin1(c) for c in r] for r in rows], colWidths=widths, repeatRows=1 if head else 0)
        t.setStyle(TableStyle([("FONT", (0, 0), (-1, -1), "Helvetica", 7), ("FONT", (0, 0), (-1, 0), "Helvetica-Bold", 7),
                               ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#fde7d6")), ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#cccccc")),
                               ("VALIGN", (0, 0), (-1, -1), "TOP"), ("TOPPADDING", (0, 0), (-1, -1), 1.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5)]))
        return t

    img = lambda b, w: Image(b, width=w, height=w * _ratio(b))   # noqa: E731
    w0, w1 = data["week"]
    lo, hi = data["data_window"]
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=letter, leftMargin=14 * mm, rightMargin=14 * mm, topMargin=12 * mm, bottomMargin=12 * mm,
                            title="CorridorWatch weekly crime bulletin", author="CorridorWatch")
    story = []
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    story += [P("CorridorWatch - Weekly Crime Bulletin", H1),
              P(f"<b>Week of {w0:%a %d %b %Y} to {(w1 - timedelta(days=1)):%a %d %b %Y}</b> &nbsp; | &nbsp; Toronto Police Service open data "
                f"(auto theft, break and enter; {lo} to {hi - timedelta(days=1)}) &nbsp; | &nbsp; generated {generated} for {analyst_id}"),
              P("Occurrence data are real TPS Major Crime Indicators (locations offset to the nearest intersection by TPS). "
                "911 CAD content is SYNTHETIC demonstration data. Restricted: analytical product, not evidence.", S), Spacer(1, 4)]

    # Key figures
    rows = [["Offence", "This week", "Prev. 4-wk mean", "Change", "Next-week forecast (95% PI)", "Division alerts (8 wks)"]]
    for o, d in data["offences"].items():
        tot = next((x for x in d["forecast"]["divisions"] if x["division"] == "ALL"), None)
        fc = tot["forecast"][0] if tot else None
        ch = (d["this_week"] - d["prev4_mean"]) / d["prev4_mean"] * 100 if d["prev4_mean"] else 0
        n_alert = sum(1 for x in d["forecast"]["divisions"] if x["alerts"] and x["division"] != "ALL")
        rows.append([o, d["this_week"], f"{d['prev4_mean']:.1f}", f"{ch:+.0f}%",
                     f"{fc['mean']:.0f} ({fc['lo95']:.0f}-{fc['hi95']:.0f}) wk of {fc['week']}" if fc else "-", n_alert])
    story += [P("Key figures", H2), table(rows, [28 * mm, 18 * mm, 24 * mm, 15 * mm, 55 * mm, 30 * mm])]

    # Hotspots
    story.append(P("Top hot-spot areas, last 28 days (Getis-Ord Gi*, 500 m cells, 750 m band, FDR-corrected; adjacent hot cells merged)", H2))
    hoods = _hood_polys()
    imgs, tabs = [], []
    for o, d in data["offences"].items():
        imgs.append(img(chart_gi(d["gi"], f"{o}: Gi* hot / cold spots", hoods), 88 * mm))
        r = [["Area", "Incid.", "Cells", "Peak z", "Main neighbourhood / premises"]] + [
            [h["area_id"], h["incidents"], h["cells"], f"{h['peak_z']:.1f}", f"{h['neighbourhood'][:26]} / {h['premises']}"] for h in d["hot"][:6]]
        tabs.append(table(r, [10 * mm, 11 * mm, 10 * mm, 11 * mm, 46 * mm]))
    story += [Table([imgs, tabs], colWidths=[92 * mm, 92 * mm]), Spacer(1, 2)]
    ysum = {o: d["gi_year_summary"] for o, d in data["offences"].items()}
    story.append(P(" ".join(f"12 months, {o}: hot cells hold {s['hot_cells_share_of_incidents'] * 100:.1f}% of incidents on "
                            f"{s['hot_cells_share_of_area'] * 100:.1f}% of the city ({s['fdr_q_lt_05']} cells significant after FDR, "
                            f"{s['raw_p_lt_05']} before)." for o, s in ysum.items()), S))

    # Frequencies
    story.append(P("Frequency profile of the week vs the 12-month pattern", H2))
    cells = []
    for o, d in data["offences"].items():
        cells.append([img(chart_bars(d["profile_week"]["premises"], f"{o}: premises type", "#f97316", d["profile_year"]["premises"]), 88 * mm),
                      img(chart_hours(d["profile_week"]["dow_hour"], d["profile_year"]["dow_hour"], f"{o}: hour of day"), 88 * mm)])
    story.append(Table(cells, colWidths=[92 * mm, 92 * mm]))

    # Near repeat
    story.append(P("Near-repeat risk (Knox test, 12 months, 999 permutations)", H2))
    for o, d in data["offences"].items():
        k = d["knox"]
        sig = "; ".join(f"{c['distance']} / {c['time']}: x{c['ratio']:.2f} (p={c['p']:.3f})" for c in k["significant_cells"][:4]) or "none significant"
        story.append(P(f"<b>{o}</b>: within 200 m and 7 days, Knox ratio {k['knox_ratio'][0][0]:.2f} (p={k['p'][0][0]:.3f}). Elevated cells: {sig}.", B))

    # Series
    story.append(P(f"Emerging and recent crime series (space-time-MO clustering, last 120 days)", H2))
    sm = data["series_meta"]
    story.append(P(f"{sm['incidents_scanned']} incidents scanned; {sm['clusters']} clusters; {sm['likely_series']} likely series "
                   f"(Binomial test vs local MO background, BH-FDR q < {sm['params']['alpha']}); {sm['emerging']} emerging "
                   f"(active in the last {sm['params']['emerging_days']} days).", S))
    rows = [["ID", "Offence / MO", "Premises", "n", "Dates", "Radius", "Hour", "Neighbourhood", "Exp.", "q"]]
    for s in sorted(data["series"], key=lambda s: (not s["emerging"], s["q"]))[:14]:
        rows.append([s["series_id"] + (" *" if s["emerging"] else ""), s["detail"][:22], s["premises"], s["incidents"],
                     f"{s['first_date'][5:]}-{s['last_date'][5:]}", f"{s['radius_m']} m", f"{s['hour_mode']:02d}h",
                     (s["neighbourhoods"][0] if s["neighbourhoods"] else "")[:26], f"{s['expected_in_window']:.1f}", f"{s['q']:.0e}"])
    story += [table(rows, [13 * mm, 32 * mm, 19 * mm, 7 * mm, 19 * mm, 12 * mm, 9 * mm, 44 * mm, 10 * mm, 13 * mm]),
              P("* emerging. Exp. = incidents of the same MO expected in that radius and time span from the 120-day background.", S)]

    # Forecasts
    story.append(P("Forecast alerts by division (weekly counts; one-step-ahead 95% interval and EWMA control chart)", H2))
    for o, d in data["offences"].items():
        tot = next((x for x in d["forecast"]["divisions"] if x["division"] == "ALL"), None)
        if tot:
            story.append(img(chart_forecast(tot, f"{o}: city-wide weekly counts, last 26 weeks and 4-week forecast"), 180 * mm))
        rows = [["Division", "Week", "Observed", "Expected", "95% upper", "Signal"]]
        for x in d["forecast"]["divisions"]:
            for a in x["alerts"][-2:]:
                rows.append([x["division"], a["week"], a["observed"], a["expected"], a["hi95"],
                             "+".join(s for s, f in (("above PI", a["exceeds_pi"]), ("EWMA", a["ewma_alert"])) if f)])
        if len(rows) > 1:
            story.append(table(rows[:13], [22 * mm, 24 * mm, 18 * mm, 18 * mm, 18 * mm, 30 * mm]))
        else:
            story.append(P(f"{o}: no division above expectation in the last 8 weeks.", B))
        bt = d["forecast"]["backtest_all"]
        if bt:
            story.append(P(f"Back-test ({bt['weeks']} weeks, 1 week ahead, city-wide): MAE {bt['mae_model']} vs 4-week mean {bt['mae_mean4']}"
                           + (f" vs same week last year {bt['mae_last_year']}" if "mae_last_year" in bt else "")
                           + f"; 95% interval coverage {bt['coverage95'] * 100:.0f}%. Model: {tot['model'] if tot else ''}; {tot['weeks_of_history'] if tot else ''} weeks of history.", S))

    # CAD
    cad = data.get("cad")
    if cad:
        story.append(PageBreak())
        a, b = cad["window"]
        story.append(P(f"911 CAD high-call areas and deployment (SYNTHETIC CAD, {a:%d %b} - {b:%d %b %Y})", H2))
        rows = [["Window", "Calls", "% calls", "% of week", "Lift"]] + [
            [f"{w['start']} - {w['end']}", w["calls"], f"{w['share_of_calls'] * 100:.1f}%", f"{w['share_of_time'] * 100:.1f}%", f"{w['lift']:.2f}"]
            for w in cad["windows"]]
        mrows = [["Municipality", "Calls", "Best 4-hour windows"]] + [
            [d["municipality"], d["calls"], "; ".join(f"{w['start']}-{w['end'].split(' ')[1]} x{w['lift']}" for w in d["windows"][:2])]
            for d in cad["deployment"][:6]]
        story.append(Table([[img(chart_matrix(cad["hour_dow"]["matrix"], f"CAD calls by day and hour (n={cad['hour_dow']['total']})"), 88 * mm),
                             [table(rows, [34 * mm, 11 * mm, 17 * mm, 16 * mm, 9 * mm]), Spacer(1, 4),
                              table(mrows, [22 * mm, 10 * mm, 55 * mm])]]], colWidths=[92 * mm, 92 * mm]))
        pf = cad["power_few"]
        story.append(P(f"Power few (500 m cells): top 5% of cells with calls hold {pf['top_5pct_share'] * 100:.1f}% of calls, top 10% hold "
                       f"{pf['top_10pct_share'] * 100:.1f}%; Gini {pf['gini']}. The synthetic generator spreads background calls evenly, so "
                       "concentration is weaker than in real CAD.", S))
        rows = [["1 km cell (centre)", "Municipality", "Calls", "Urgent (P1-2)"]] + [
            [f"{g['lat']:.4f}, {g['lon']:.4f}", g["municipality"], g["calls"], g["urgent"]] for g in cad["grid"][:8]]
        story.append(table(rows, [40 * mm, 30 * mm, 15 * mm, 22 * mm]))
        na, nb = cad["notable_window"]
        story.append(P(f"Notable CAD calls ({na:%d %b} - {nb:%d %b}): priority 1, human-trafficking indicators, or a caller-reported plate", H2))
        rows = [["CAD #", "Received (UTC)", "Type", "P", "Municipality", "Location", "Plate"]] + [
            [n["cad_id"], f"{n['received_utc']:%m-%d %H:%M}", n["event_type"][:26], n["priority"], n["municipality"],
             (n["location_text"] or "")[:26], n["reported_plate"] or ""] for n in cad["notable"]]
        story.append(table(rows, [26 * mm, 20 * mm, 38 * mm, 6 * mm, 22 * mm, 42 * mm, 18 * mm]))

    tr = data.get("traffic")
    if tr:
        story.append(P(f"Traffic collisions ({tr['window'][0]} to {tr['window'][1]})", H2))
        th = data["traffic_hot"]
        hot = sorted([f for f in th["cells"] if f["class"].startswith("Hot")], key=lambda f: -f["z"])[:6]
        rows = [["Cell centre", "Collisions", "Injury", "Ped.", "Cyclist", "z"]] + [
            [f"{h['lat']:.4f}, {h['lon']:.4f}", h["count"], h["injury"], h["ped"], h["bike"], f"{h['z']:.1f}"] for h in hot]
        story.append(KeepTogether([P(f"{tr['collisions']:,} collisions; " + ", ".join(f"{k} {v:,}" for k, v in tr["by_type"].items()) + ".", B),
                                   table(rows, [40 * mm, 18 * mm, 15 * mm, 12 * mm, 15 * mm, 12 * mm]),
                                   P(f"KSI ({tr['ksi']['window'][0]} to {tr['ksi']['window'][1]}): {tr['ksi']['persons']:,} persons killed or seriously injured.", S)]))
    story += [Spacer(1, 6), P("Methods: see METHODOLOGY.md. Gi*: binary distance band incl. self, z ~ N(0,1), Benjamini-Hochberg FDR. "
                              "Knox: Monte Carlo permutation of times. Forecasts: SARIMAX on sqrt weekly counts with trend and annual Fourier terms; "
                              "alerts when a week exceeds its one-step 95% interval or the EWMA (lambda 0.2, L 3) of standardised residuals crosses "
                              "its control limit. Series: ST-DBSCAN with MO keys, Binomial test against the local background.", S)]
    doc.build(story, onFirstPage=_footer, onLaterPages=_footer)
    return buf.getvalue()


def _ratio(b: io.BytesIO) -> float:
    from PIL import Image as PILImage
    b.seek(0)
    with PILImage.open(b) as im:
        w, h = im.size
    b.seek(0)
    return h / w


def _footer(canvas, doc):
    canvas.saveState()
    canvas.setFont("Helvetica", 6.5)
    canvas.setFillGray(0.4)
    canvas.drawString(14 * 2.835, 8 * 2.835, "CorridorWatch | TPS open data (real) + synthetic CAD | analytical product, not evidence")
    canvas.drawRightString(doc.pagesize[0] - 14 * 2.835, 8 * 2.835, f"page {doc.page}")
    canvas.restoreState()


def _hood_polys():
    import json
    with engine().connect() as c:
        rows = c.execute(text("SELECT ST_AsGeoJSON(ST_Simplify(geom, 0.0005), 5) FROM gis_infrastructure.neighbourhoods")).all()
    return [json.loads(r[0])["coordinates"] for r in rows] or None


# ------------------------------------------------------------------ Excel ---
def build_excel(data: dict) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    head = Font(bold=True, color="FFFFFF")
    fill = PatternFill("solid", fgColor="9A3412")

    def sheet(name, header, rows, note=None):
        ws = wb.create_sheet(name[:31])
        r0 = 1
        if note:
            ws.cell(1, 1, note).font = Font(italic=True, color="555555")
            r0 = 3
        for j, h in enumerate(header, 1):
            c = ws.cell(r0, j, h)
            c.font, c.fill = head, fill
            c.alignment = Alignment(wrap_text=True)
        for i, row in enumerate(rows, r0 + 1):
            for j, v in enumerate(row, 1):
                if isinstance(v, datetime):
                    v = v.replace(tzinfo=None)
                ws.cell(i, j, v)
        ws.freeze_panes = ws.cell(r0 + 1, 1)
        for j, h in enumerate(header, 1):
            width = max([len(str(h))] + [len(str(r[j - 1])) for r in rows[:200]]) + 2
            ws.column_dimensions[get_column_letter(j)].width = min(48, width)
        ws.auto_filter.ref = f"A{r0}:{get_column_letter(len(header))}{r0 + len(rows)}"
        return ws

    lo, hi = data["data_window"]
    w0, w1 = data["week"]
    ws = wb.active
    ws.title = "README"
    for i, line in enumerate([
        "CorridorWatch analytic tables",
        f"TPS occurrences (real open data): {lo} to {hi - timedelta(days=1)}; bulletin week {w0} to {w1 - timedelta(days=1)}",
        "911 CAD sheets are SYNTHETIC demonstration data (analyst-scoped and audited export).",
        "Gi*: 500 m UTM cells, 750 m binary distance band incl. self, Benjamini-Hochberg FDR (q).",
        "Knox: 200 m x 7 day bands, 999 Monte Carlo permutations of event times.",
        "Forecasts: SARIMAX(1,0,0)+c on sqrt weekly counts, linear trend (+ annual Fourier terms with >= 2 years of data).",
        "Series: ST-DBSCAN over location, time, clock hour with MO keys (offence detail, premises type); Binomial test vs local background.",
        f"Generated {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC. See METHODOLOGY.md.",
    ], 1):
        ws.cell(i, 1, line).font = Font(bold=(i == 1), size=12 if i == 1 else 10)
    ws.column_dimensions["A"].width = 120

    for o, d in data["offences"].items():
        tag = "AT" if o == "Auto Theft" else "BE"
        g = stats.hotspots(o, lo, hi, 500, 750)
        sheet(f"GiStar_{tag}_12mo", ["cell_i", "cell_j", "centre_lat", "centre_lon", "count", "z", "p", "q_fdr", "class"],
              [[c["i"], c["j"], round(c["lat"], 6), round(c["lon"], 6), c["count"], c["z"], c["p"], c["q"], c["class"]]
               for c in sorted(g["cells"], key=lambda c: -c["z"]) if c["count"] or c["class"] != "Not significant"],
              f"{o}: Getis-Ord Gi* over {lo} to {hi - timedelta(days=1)} ({g['summary']['cells']} cells in study area; empty non-significant cells omitted)")
        k = d["knox"]
        rows = [[s, t, k["observed"][a][b], k["expected"][a][b], k["knox_ratio"][a][b], k["p"][a][b]]
                for a, s in enumerate(k["spatial_bands"]) for b, t in enumerate(k["temporal_bands"])]
        sheet(f"Knox_{tag}", ["distance_band", "time_band", "observed_pairs", "expected_pairs", "knox_ratio", "p_value"], rows,
              f"{o}: {k['events']} events, {k['pairs']} pairs, {k['permutations']} permutations")
        rows = []
        for x in d["forecast"]["divisions"]:
            for f in x["forecast"]:
                rows.append([x["division"], f["week"], f["mean"], f["lo80"], f["hi80"], f["lo95"], f["hi95"], x["model"], x["weeks_of_history"]])
        sheet(f"Forecast_{tag}", ["division", "week_start", "mean", "lo80", "hi80", "lo95", "hi95", "model", "weeks_history"], rows)
        rows = [[x["division"], h["week"], h["observed"], h["expected"], h["lo95"], h["hi95"], h["ewma"], h["ewma_ucl"],
                 h["exceeds_pi"], h["ewma_alert"]] for x in d["forecast"]["divisions"] for h in x["history"]]
        sheet(f"WeeklyControl_{tag}", ["division", "week_start", "observed", "expected", "lo95", "hi95", "ewma", "ewma_ucl",
                                       "exceeds_pi", "ewma_alert"], rows, "Last 26 weeks per division; one-step-ahead predictions")
        p = d["profile_year"]
        rows = [["premises", r["key"], r["count"], r["share"]] for r in p["premises"]] + \
               [["offence_detail", r["key"], r["count"], r["share"]] for r in p["offence_detail"]] + \
               [["division", r["key"], r["count"], r["share"]] for r in p["divisions"]] + \
               [["neighbourhood", r["key"], r["count"], r["share"]] for r in p["neighbourhoods"]]
        sheet(f"Profile_{tag}", ["dimension", "value", "count", "share"], rows, f"{o}: 12-month victim / target profile")
    ser = series.detect_series(lo, hi)
    sheet("Series_12mo", ["series_id", "offence", "detail", "premises", "incidents", "first_date", "last_date", "span_days",
                          "radius_m", "centroid_lon", "centroid_lat", "hour_mode", "neighbourhoods", "divisions",
                          "background_in_radius", "expected_in_window", "p", "q", "likely_series", "emerging", "member_ids"],
          [[s["series_id"], s["offence"], s["detail"], s["premises"], s["incidents"], s["first_date"], s["last_date"], s["span_days"],
            s["radius_m"], s["centroid"][0], s["centroid"][1], s["hour_mode"], "; ".join(s["neighbourhoods"]), "; ".join(s["divisions"]),
            s["background_in_radius"], s["expected_in_window"], s["p"], s["q"], s["likely_series"], s["emerging"],
            "; ".join(m["occ_id"] for m in s["members"])] for s in ser["series"]])
    cad = data.get("cad")
    if cad:
        m = cad["hour_dow"]["matrix"]
        sheet("CAD_HourDow", ["dow"] + [f"{h:02d}" for h in range(24)], [[d] + m[i] for i, d in enumerate(cad["hour_dow"]["dow_labels"])],
              "SYNTHETIC 911 CAD: calls by local day of week x hour")
        sheet("CAD_Windows", ["scope", "start", "end", "calls", "share_of_calls", "share_of_time", "lift"],
              [["all", w["start"], w["end"], w["calls"], w["share_of_calls"], w["share_of_time"], w["lift"]] for w in cad["windows"]] +
              [[d["municipality"], w["start"], w["end"], w["calls"], w["share_of_calls"], w["share_of_time"], w["lift"]]
               for d in cad["deployment"] for w in d["windows"]])
        pf = cad["power_few"]
        sheet("CAD_PowerFew", ["cell", "municipality", "calls", "urgent", "top_type", "lat", "lon"],
              [[p["seg_id"], p["municipality"], p["calls"], p["urgent"], p["top_type"], p["lat"], p["lon"]] for p in pf["places"]],
              f"500 m cells: top 5% hold {pf['top_5pct_share']}, top 10% hold {pf['top_10pct_share']}, Gini {pf['gini']}")
        sheet("CAD_Notable", ["cad_id", "received_utc", "event_type", "priority", "municipality", "location", "reported_plate", "disposition"],
              [[n["cad_id"], n["received_utc"], n["event_type"], n["priority"], n["municipality"], n["location_text"],
                n["reported_plate"], n["disposition"]] for n in cad["notable"]])
    reg = data.get("regression")
    if reg:
        for o, r in reg.items():
            tag = "AT" if o == "Auto Theft" else "BE"
            sheet(f"Regression_{tag}", ["term", "ols_coef", "ols_se", "ols_p", "vif", "nb_irr", "nb_p"],
                  [[c["term"], c["coef"], c["se"], c["p"], c["vif"],
                    next((x["irr"] for x in r["negbin"]["coefficients"] if x["term"] == c["term"]), None),
                    next((x["p"] for x in r["negbin"]["coefficients"] if x["term"] == c["term"]), None)] for c in r["ols"]["coefficients"]],
                  f"{o}: n={r['n']}, OLS R2={r['ols']['r2']:.3f}, adj R2={r['ols']['adj_r2']:.3f}; Moran's I residuals "
                  f"{r['morans_i_residuals']['I']} (p={r['morans_i_residuals']['p_perm']})")
            sheet(f"Neighbourhoods_{tag}", ["hood_id", "name", "count", "rate_per_1000", "fitted", "residual"],
                  [[n["hood_id"], n["name"], n["count"], n["rate"], n["fitted"], n["residual"]] for n in r["neighbourhoods"]])
    if data.get("traffic"):
        th = data["traffic_hot"]
        sheet("Collision_GiStar", ["cell_i", "cell_j", "lat", "lon", "collisions", "injury", "fatal", "pedestrian", "cyclist", "z", "q", "class"],
              [[c["i"], c["j"], c["lat"], c["lon"], c["count"], c["injury"], c["fatal"], c["ped"], c["bike"], c["z"], c["q"], c["class"]]
               for c in sorted(th["cells"], key=lambda c: -c["z"]) if c["class"] != "Not significant"])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
