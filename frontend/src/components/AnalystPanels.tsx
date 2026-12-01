// Crime-analyst panels: statistics (Gi*, Knox, forecasts, regression), series/MO + target profiles,
// CAD deployment, traffic collisions, geocoding, and the weekly bulletin / Excel export.
import { useEffect, useState } from "react";
import {
  api, CadAnalytics, download, ForecastResult, FreqRow, GeocodeHit, GiResult, KnoxResult, Profiles, RegressionResult,
  Series, SeriesResult, TrafficHotspots, TrafficSummary,
} from "../api";

type Err = (e: unknown) => void;
type Fly = (lon: number, lat: number, zoom?: number) => void;
const OFFENCES = ["Auto Theft", "Break and Enter"];
const DIVISIONS = ["ALL", "D11", "D12", "D13", "D14", "D22", "D23", "D31", "D32", "D33", "D41", "D42", "D43", "D51", "D52", "D53", "D55"];

// ------------------------------------------------------------------ charts --
export function Bars({ rows, color = "#38bdf8", max = 10, fmt = (r: FreqRow) => `${r.count} · ${(r.share * 100).toFixed(1)}%` }: {
  rows: FreqRow[]; color?: string; max?: number; fmt?: (r: FreqRow) => string;
}) {
  const top = rows.slice(0, max);
  const m = Math.max(1, ...top.map((r) => r.count));
  return (
    <div className="space-y-0.5">
      {top.map((r) => (
        <div key={r.key} className="flex items-center gap-2 text-[10px]">
          <span className="w-28 truncate text-slate-300" title={r.key}>{r.key}</span>
          <div className="flex-1 h-2.5 bg-slate-800 rounded overflow-hidden">
            <div className="h-full" style={{ width: `${(r.count / m) * 100}%`, background: color }} />
          </div>
          <span className="w-20 text-right font-mono text-slate-400">{fmt(r)}</span>
        </div>
      ))}
    </div>
  );
}

/** Day-of-week x hour frequency matrix (7 x 24), sequential single-hue scale. */
export function Matrix({ m, rows, label }: { m: number[][]; rows: string[]; label: string }) {
  const mx = Math.max(1, ...m.flat());
  return (
    <svg viewBox="0 0 250 86" className="w-full" role="img" aria-label={label}>
      {m.map((r, d) => r.map((v, h) => (
        <rect key={`${d}-${h}`} x={22 + h * 9.4} y={d * 10} width={9} height={9.4} rx={1}
          fill={v ? `rgba(249,115,22,${0.12 + 0.88 * (v / mx)})` : "#0f172a"}>
          <title>{`${rows[d]} ${String(h).padStart(2, "0")}:00 — ${v}`}</title>
        </rect>
      )))}
      {rows.map((r, d) => <text key={r} x={0} y={d * 10 + 8} fontSize={7} fill="#94a3b8">{r}</text>)}
      {[0, 6, 12, 18, 23].map((h) => <text key={h} x={22 + h * 9.4 + 4.5} y={83} fontSize={7} fill="#94a3b8" textAnchor="middle">{h}</text>)}
    </svg>
  );
}

function Select({ value, onChange, options, className = "" }: { value: string; onChange: (v: string) => void; options: (string | [string, string])[]; className?: string }) {
  return (
    <select className={`input text-xs ${className}`} value={value} onChange={(e) => onChange(e.target.value)}>
      {options.map((o) => (Array.isArray(o) ? <option key={o[0]} value={o[0]}>{o[1]}</option> : <option key={o} value={o}>{o}</option>))}
    </select>
  );
}

const pct = (x: number) => `${(x * 100).toFixed(1)}%`;
const sig = (p: number) => (p < 0.001 ? "***" : p < 0.01 ? "**" : p < 0.05 ? "*" : "");

// ------------------------------------------------------------- statistics --
export function StatsPanel({ onGi, onFly, onError }: { onGi: (g: GiResult | null) => void; onFly: Fly; onError: Err }) {
  const [sub, setSub] = useState<"gi" | "knox" | "forecast" | "regression">("gi");
  return (
    <div className="p-3 space-y-3">
      <div className="flex gap-1">
        {([["gi", "Gi* hotspots"], ["knox", "Near repeat"], ["forecast", "Forecast"], ["regression", "Census"]] as const).map(([k, l]) => (
          <button key={k} className={sub === k ? "btn-primary" : "btn"} onClick={() => setSub(k)}>{l}</button>
        ))}
      </div>
      {sub === "gi" && <GiSection onGi={onGi} onFly={onFly} onError={onError} />}
      {sub === "knox" && <KnoxSection onError={onError} />}
      {sub === "forecast" && <ForecastSection onError={onError} />}
      {sub === "regression" && <RegressionSection onError={onError} />}
    </div>
  );
}

export const GI_COLORS: Record<string, [number, number, number]> = {
  "Hot spot 99%": [215, 48, 39], "Hot spot 95%": [252, 141, 89], "Hot spot 90%": [254, 224, 144],
  "Cold spot 90%": [224, 243, 248], "Cold spot 95%": [145, 191, 219], "Cold spot 99%": [69, 117, 180],
};

function GiSection({ onGi, onFly, onError }: { onGi: (g: GiResult | null) => void; onFly: Fly; onError: Err }) {
  const [offence, setOffence] = useState("Auto Theft");
  const [cell, setCell] = useState(500);
  const [band, setBand] = useState(750);
  const [res, setRes] = useState<GiResult | null>(null);
  const [busy, setBusy] = useState(false);
  const run = async () => {
    setBusy(true);
    try {
      const r = await api.giHotspots(offence, cell, band);
      setRes(r);
      onGi(r);
    } catch (e) { onError(e); } finally { setBusy(false); }
  };
  return (
    <div className="space-y-2">
      <p className="text-[11px] text-slate-400">
        Getis-Ord Gi* on a UTM grid of real TPS occurrences. Neighbours: every cell within the distance band (incl. itself).
        p-values are Benjamini-Hochberg FDR-corrected, so the map controls the share of false hot spots.
      </p>
      <div className="flex gap-2">
        <Select value={offence} onChange={setOffence} options={OFFENCES} className="flex-1" />
        <Select value={String(cell)} onChange={(v) => setCell(Number(v))} options={[["250", "250 m"], ["500", "500 m"], ["1000", "1 km"]]} />
        <Select value={String(band)} onChange={(v) => setBand(Number(v))} options={[["500", "band 500 m"], ["750", "band 750 m"], ["1500", "band 1.5 km"]]} />
      </div>
      <div className="flex gap-2">
        <button className="btn-primary" disabled={busy || band < cell} onClick={run}>{busy ? "Computing…" : "Run Gi*"}</button>
        {res && <button className="btn" onClick={() => { setRes(null); onGi(null); }}>Clear map</button>}
      </div>
      {band < cell && <div className="text-[10px] text-amber-300">The band must be at least the cell size.</div>}
      {res && (
        <>
          <div className="text-[11px] text-slate-300">
            {res.summary.cells.toLocaleString()} cells · {res.summary.incidents.toLocaleString()} incidents · significant before FDR {res.summary.raw_p_lt_05}, after {res.summary.fdr_q_lt_05}
          </div>
          <div className="text-[11px] text-slate-300">
            Hot cells hold <b>{pct(res.summary.hot_cells_share_of_incidents)}</b> of incidents on <b>{pct(res.summary.hot_cells_share_of_area)}</b> of the area.
          </div>
          <div className="flex flex-wrap gap-x-3 gap-y-1 text-[10px]">
            {Object.entries(GI_COLORS).map(([k, c]) => (
              <span key={k} className="flex items-center gap-1"><span className="w-2.5 h-2.5 rounded-sm" style={{ background: `rgb(${c.join(",")})` }} />{k} ({res.summary.classes[k] ?? 0})</span>
            ))}
          </div>
          <div className="label">Hot-spot areas (adjacent hot cells merged)</div>
          {res.areas.slice(0, 10).map((a) => (
            <button key={a.area_id} className="row flex gap-2" onClick={() => onFly(a.lon, a.lat, a.cells > 20 ? 12.5 : 14)}>
              <span className="font-mono text-slate-400">{a.area_id}</span>
              <span>{a.incidents.toLocaleString()} incidents · {a.cells} cells</span>
              <span className="ml-auto font-mono text-slate-500">peak z {a.peak_z.toFixed(1)}</span>
            </button>
          ))}
        </>
      )}
    </div>
  );
}

function KnoxSection({ onError }: { onError: Err }) {
  const [offence, setOffence] = useState("Break and Enter");
  const [res, setRes] = useState<KnoxResult | null>(null);
  const [busy, setBusy] = useState(false);
  const run = async () => {
    setBusy(true);
    try { setRes(await api.knox(offence)); } catch (e) { onError(e); } finally { setBusy(false); }
  };
  return (
    <div className="space-y-2">
      <p className="text-[11px] text-slate-400">
        Knox test in the near-repeat-calculator layout: pairs of incidents binned by distance × time apart; observed vs the
        mean of 999 time-shuffled permutations (Knox ratio) with a Monte Carlo p-value.
      </p>
      <div className="flex gap-2">
        <Select value={offence} onChange={setOffence} options={OFFENCES} className="flex-1" />
        <button className="btn-primary" disabled={busy} onClick={run}>{busy ? "Permuting…" : "Run Knox"}</button>
      </div>
      {res && (
        <>
          <div className="text-[11px] text-slate-400">{res.events.toLocaleString()} incidents · {res.pairs.toLocaleString()} pairs within {res.spatial_bands.at(-1)?.split("-")[1]} · {res.permutations} permutations</div>
          <table className="w-full text-[10px] font-mono">
            <thead><tr><th className="text-left text-slate-500">dist \ time</th>{res.temporal_bands.map((t) => <th key={t} className="text-slate-500">{t}</th>)}</tr></thead>
            <tbody>
              {res.spatial_bands.map((s, a) => (
                <tr key={s}>
                  <td className="text-slate-400">{s}</td>
                  {res.knox_ratio[a].map((r, b) => {
                    const p = res.p[a][b];
                    const on = p < 0.05 && r > 1;
                    return (
                      <td key={b} className="text-center" title={`observed ${res.observed[a][b]} · expected ${res.expected[a][b]} · p ${p}`}
                        style={{ background: on ? `rgba(244,63,94,${Math.min(0.85, (r - 1) * 1.2)})` : undefined }}>
                        {r.toFixed(2)}{sig(p)}
                      </td>
                    );
                  })}
                </tr>
              ))}
            </tbody>
          </table>
          <div className="text-[10px] text-slate-500">Cell = Knox ratio (observed / expected). * p&lt;.05 ** p&lt;.01 *** p&lt;.001. Shaded = significant excess.</div>
          {res.significant_cells.length > 0 && (
            <div className="text-[11px] text-slate-300">
              Elevated risk: {res.significant_cells.slice(0, 4).map((c) => `${c.distance}/${c.time} ×${c.ratio}`).join(" · ")}
            </div>
          )}
        </>
      )}
    </div>
  );
}

function ForecastChart({ d }: { d: ForecastResult["divisions"][number] }) {
  const pts = [...d.history.map((h) => ({ w: h.week, o: h.observed, e: h.expected, lo: h.lo95, hi: h.hi95, alert: h.exceeds_pi || h.ewma_alert })),
    ...d.forecast.map((f) => ({ w: f.week, o: NaN, e: f.mean, lo: f.lo95, hi: f.hi95, alert: false }))];
  const W = 250, H = 110, pad = 18;
  const mx = Math.max(1, ...pts.map((p) => Math.max(p.hi, isNaN(p.o) ? 0 : p.o)));
  const x = (i: number) => pad + (i / (pts.length - 1)) * (W - pad - 4);
  const y = (v: number) => H - 14 - (v / mx) * (H - 24);
  const band = pts.map((p, i) => `${x(i)},${y(p.hi)}`).join(" ") + " " + pts.map((p, i) => `${x(i)},${y(p.lo)}`).reverse().join(" ");
  const nh = d.history.length;
  return (
    <svg viewBox={`0 0 ${W} ${H}`} className="w-full" role="img" aria-label={`weekly counts ${d.division}`}>
      <polygon points={band} fill="rgba(56,189,248,.15)" />
      <polyline points={pts.map((p, i) => `${x(i)},${y(p.e)}`).join(" ")} fill="none" stroke="#38bdf8" strokeWidth={1.2} strokeDasharray="3 2" />
      <polyline points={pts.slice(0, nh).map((p, i) => `${x(i)},${y(p.o)}`).join(" ")} fill="none" stroke="#e2e8f0" strokeWidth={1.4} />
      {pts.slice(0, nh).map((p, i) => p.alert && <circle key={i} cx={x(i)} cy={y(p.o)} r={2.8} fill="#f43f5e"><title>{`${p.w}: ${p.o} (expected ${p.e})`}</title></circle>)}
      <line x1={x(nh - 0.5)} x2={x(nh - 0.5)} y1={6} y2={H - 14} stroke="#475569" strokeDasharray="2 2" />
      <text x={x(nh - 0.5) + 2} y={12} fontSize={7} fill="#94a3b8">forecast</text>
      <text x={2} y={y(mx) + 3} fontSize={7} fill="#94a3b8">{Math.round(mx)}</text>
      <text x={2} y={y(0)} fontSize={7} fill="#94a3b8">0</text>
      <text x={pad} y={H - 3} fontSize={7} fill="#94a3b8">{pts[0]?.w}</text>
      <text x={W - 4} y={H - 3} fontSize={7} fill="#94a3b8" textAnchor="end">{pts.at(-1)?.w}</text>
    </svg>
  );
}

function ForecastSection({ onError }: { onError: Err }) {
  const [offence, setOffence] = useState("Auto Theft");
  const [division, setDivision] = useState("ALL");
  const [res, setRes] = useState<ForecastResult | null>(null);
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    setBusy(true);
    api.forecast(offence).then(setRes).catch(onError).finally(() => setBusy(false));
  }, [offence, onError]);
  const d = res?.divisions.find((x) => x.division === division);
  const alerts = res?.divisions.flatMap((x) => x.alerts.map((a) => ({ ...a, division: x.division }))).sort((a, b) => b.week.localeCompare(a.week)) ?? [];
  return (
    <div className="space-y-2">
      <div className="flex gap-2">
        <Select value={offence} onChange={setOffence} options={OFFENCES} className="flex-1" />
        <Select value={division} onChange={setDivision} options={DIVISIONS} />
      </div>
      {busy && <div className="text-[11px] text-slate-400">Fitting {DIVISIONS.length} division models…</div>}
      {d && (
        <>
          <ForecastChart d={d} />
          <div className="text-[10px] text-slate-500">
            White = observed weekly count, dashed = one-step expected / forecast, band = 95 % prediction interval, red = alert
            (above the interval or EWMA over its control limit). {d.model}; {d.weeks_of_history} weeks from {d.first_week}{d.seasonal ? "" : " (under 2 years: no seasonal terms)"}.
          </div>
          <table className="w-full text-[10px] font-mono">
            <thead><tr className="text-slate-500"><th className="text-left">week of</th><th>mean</th><th>80 %</th><th>95 %</th></tr></thead>
            <tbody>{d.forecast.map((f) => (
              <tr key={f.week}><td>{f.week}</td><td className="text-center">{f.mean}</td><td className="text-center">{f.lo80}–{f.hi80}</td><td className="text-center">{f.lo95}–{f.hi95}</td></tr>
            ))}</tbody>
          </table>
        </>
      )}
      {res?.backtest_all && (
        <div className="text-[10px] text-slate-400">
          Back-test (city-wide, last {res.backtest_all.weeks} weeks, 1 week ahead): MAE {res.backtest_all.mae_model} vs 4-week mean {res.backtest_all.mae_mean4}
          {res.backtest_all.mae_last_year !== undefined && ` vs same week last year ${res.backtest_all.mae_last_year}`}; 95 % interval coverage {pct(res.backtest_all.coverage95)}.
        </div>
      )}
      {res && (
        <div>
          <div className="label mb-1">Alerts, last {8} weeks ({alerts.length})</div>
          {!alerts.length && <div className="text-[11px] text-slate-500">No division exceeded expectation.</div>}
          {alerts.slice(0, 12).map((a) => (
            <button key={a.division + a.week} className="row flex gap-2" onClick={() => setDivision(a.division)}>
              <span className="font-mono w-10">{a.division}</span><span>{a.week}</span>
              <span className="text-rose-300">{a.observed} vs {a.expected} (≤{a.hi95})</span>
              <span className="ml-auto text-slate-500">{a.exceeds_pi ? "PI" : ""}{a.exceeds_pi && a.ewma_alert ? "+" : ""}{a.ewma_alert ? "EWMA" : ""}</span>
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

function RegressionSection({ onError }: { onError: Err }) {
  const [offence, setOffence] = useState("Auto Theft");
  const [res, setRes] = useState<RegressionResult | null>(null);
  const [busy, setBusy] = useState(false);
  const run = async () => {
    setBusy(true);
    try { setRes(await api.regression(offence)); } catch (e) { onError(e); } finally { setBusy(false); }
  };
  return (
    <div className="space-y-2">
      <p className="text-[11px] text-slate-400">
        Neighbourhood crime (158 City of Toronto neighbourhoods) against Census 2021 profiles: correlations, OLS on the log rate,
        a negative-binomial model with a population offset, and Moran's I on the residuals.
      </p>
      <div className="flex gap-2">
        <Select value={offence} onChange={setOffence} options={OFFENCES} className="flex-1" />
        <button className="btn-primary" disabled={busy} onClick={run}>{busy ? "Fitting…" : "Run regression"}</button>
      </div>
      {res && (
        <>
          <div className="text-[11px] text-slate-300">n = {res.n} · {res.response} · OLS R² <b>{res.ols.r2.toFixed(3)}</b> (adj {res.ols.adj_r2.toFixed(3)}) · NB pseudo-R² {res.negbin.pseudo_r2.toFixed(3)}</div>
          <table className="w-full text-[10px] font-mono">
            <thead><tr className="text-slate-500"><th className="text-left">term</th><th>β (OLS)</th><th>p</th><th>VIF</th><th>IRR (NB)</th></tr></thead>
            <tbody>{res.ols.coefficients.map((c) => {
              const nb = res.negbin.coefficients.find((x) => x.term === c.term);
              return (
                <tr key={c.term}>
                  <td className="truncate max-w-[110px]" title={c.term}>{c.term}</td>
                  <td className="text-center">{c.coef.toFixed(3)}{sig(c.p)}</td>
                  <td className="text-center">{c.p < 0.001 ? "<.001" : c.p.toFixed(3)}</td>
                  <td className="text-center">{c.vif?.toFixed(1) ?? ""}</td>
                  <td className="text-center">{nb ? `${nb.irr.toFixed(2)}${sig(nb.p)}` : ""}</td>
                </tr>
              );
            })}</tbody>
          </table>
          <div className="text-[10px] text-slate-400">
            Diagnostics: {Object.entries(res.ols.diagnostics).map(([k, v]) => `${k} ${typeof v === "number" ? v.toFixed(3) : v}`).join(" · ")}
          </div>
          <div className={`text-[11px] ${res.morans_i_residuals.p_perm < 0.05 ? "text-amber-300" : "text-emerald-300"}`}>
            Moran's I of residuals {res.morans_i_residuals.I.toFixed(3)} (p {res.morans_i_residuals.p_perm}) — {res.morans_i_residuals.p_perm < 0.05
              ? "residuals are spatially clustered: the model misses a spatial process; treat p-values as optimistic."
              : "no significant spatial autocorrelation left in the residuals."}
            {" "}Raw rates: I {res.morans_i_response.I.toFixed(3)}.
          </div>
          <div className="label">Correlations with the rate (Spearman ρ)</div>
          <Bars rows={res.correlations.map((c) => ({ key: c.label, count: Math.abs(c.spearman_rho), share: c.spearman_rho }))}
            fmt={(r) => `${r.share >= 0 ? "+" : ""}${r.share.toFixed(2)}`} color="#a78bfa" max={12} />
          {res.notes.map((n) => <div key={n} className="text-[10px] text-slate-500">{n}</div>)}
        </>
      )}
    </div>
  );
}

// ---------------------------------------------------------------- series ----
export function SeriesPanel({ onSeries, selected, onSelect, onError }: {
  onSeries: (s: Series[] | null) => void; selected: string | null; onSelect: (s: Series) => void; onError: Err;
}) {
  const [p, setP] = useState({ offence: "", eps_m: 400, eps_days: 10, eps_hours: 3, min_samples: 4 });
  const [res, setRes] = useState<SeriesResult | null>(null);
  const [busy, setBusy] = useState(false);
  const [prof, setProf] = useState<Profiles | null>(null);
  const [division, setDivision] = useState("ALL");
  const run = async () => {
    setBusy(true);
    try {
      const r = await api.series({ ...p, offence: p.offence || null });
      setRes(r);
      onSeries(r.series.filter((s) => s.likely_series));
    } catch (e) { onError(e); } finally { setBusy(false); }
  };
  useEffect(() => {
    api.profiles(p.offence || null, division === "ALL" ? null : division).then(setProf).catch(onError);
  }, [p.offence, division, onError]);
  const num = (k: "eps_m" | "eps_days" | "eps_hours" | "min_samples", label: string) => (
    <label className="flex flex-col gap-0.5 text-[10px] text-slate-400">{label}
      <input type="number" className="input text-xs w-full" value={p[k]} onChange={(e) => setP({ ...p, [k]: Number(e.target.value) })} />
    </label>
  );
  const likely = res?.series.filter((s) => s.likely_series) ?? [];
  return (
    <div className="p-3 space-y-3">
      <p className="text-[11px] text-slate-400">
        Space-time-MO clustering (ST-DBSCAN): incidents link only if they share offence detail and premises type and fall within the
        distance, days and clock-hour limits. Each cluster is tested against that MO's local background rate (Binomial, FDR).
      </p>
      <Select value={p.offence} onChange={(v) => setP({ ...p, offence: v })} options={[["", "All offences"], ...OFFENCES.map((o) => [o, o] as [string, string])]} className="w-full" />
      <div className="grid grid-cols-4 gap-1.5">{num("eps_m", "metres")}{num("eps_days", "days")}{num("eps_hours", "± hours")}{num("min_samples", "min size")}</div>
      <button className="btn-primary" disabled={busy} onClick={run}>{busy ? "Clustering…" : "Detect series"}</button>
      {res && (
        <div className="text-[11px] text-slate-300">
          {res.incidents_scanned.toLocaleString()} incidents → {res.clusters} clusters, <b>{res.likely_series}</b> likely series, <b className="text-rose-300">{res.emerging}</b> emerging (active in the last 3 weeks to {res.data_last_date}).
        </div>
      )}
      {likely.slice(0, 40).map((s) => (
        <button key={s.series_id} className={`row ${selected === s.series_id ? "bg-slate-800" : ""}`} onClick={() => onSelect(s)}>
          <div className="flex gap-2 items-center">
            <span className="font-mono text-[10px] text-slate-400">{s.series_id}</span>
            <span>{s.detail} · {s.premises}</span>
            {s.emerging && <span className="chip text-rose-300">emerging</span>}
            <span className="ml-auto font-mono">{s.incidents}</span>
          </div>
          <div className="text-slate-500">
            {s.first_date}{s.last_date !== s.first_date ? ` → ${s.last_date}` : ""} · r {s.radius_m} m · ~{String(s.hour_mode).padStart(2, "0")}:00 · {s.neighbourhoods[0]?.replace(/ \(\d+\)$/, "")}
            {" "}· expected {s.expected_in_window} · q {s.q.toExponential(1)}
          </div>
        </button>
      ))}
      <div className="border-t border-slate-800 pt-3 space-y-2">
        <div className="flex items-center gap-2">
          <div className="label flex-1">Victim / target profile</div>
          <Select value={division} onChange={setDivision} options={DIVISIONS} />
        </div>
        {prof && (
          <>
            <div className="text-[11px] text-slate-400">{prof.incidents.toLocaleString()} incidents · {p.offence || "all offences"} · {division === "ALL" ? "city-wide" : division}</div>
            <div className="label">Premises type</div>
            <Bars rows={prof.premises} color="#f97316" />
            <div className="label">Offence detail</div>
            <Bars rows={prof.offence_detail} color="#a78bfa" max={6} />
            <div className="label">Premises × time of day</div>
            <table className="w-full text-[10px] font-mono">
              <thead><tr className="text-slate-500"><th className="text-left">premises</th>{prof.time_bands.map((b) => <th key={b}>{b}</th>)}</tr></thead>
              <tbody>{prof.premises_by_time.slice(0, 7).map((r) => {
                const tot = prof.time_bands.reduce((a, b) => a + Number(r[b] ?? 0), 0) || 1;
                return (
                  <tr key={String(r.premises)}><td>{String(r.premises)}</td>
                    {prof.time_bands.map((b) => <td key={b} className="text-center" style={{ background: `rgba(249,115,22,${(Number(r[b]) / tot) * 0.9})` }}>{Number(r[b])}</td>)}
                  </tr>
                );
              })}</tbody>
            </table>
            <div className="label">Day of week × hour</div>
            <Matrix m={prof.dow_hour} rows={prof.dow_labels} label="occurrences by day of week and hour" />
            <div className="label">Top neighbourhoods</div>
            <Bars rows={prof.neighbourhoods} color="#38bdf8" max={8} />
          </>
        )}
      </div>
    </div>
  );
}

// ------------------------------------------------------------ deployment ----
const MUNIS = ["", "Toronto", "Mississauga", "London", "Windsor", "Kitchener", "Guelph", "Milton", "Chatham-Kent", "Woodstock"];
export function DeployPanel({ onPlaces, onFly, onError, analyst }: { onPlaces: (p: CadAnalytics["grid_hotspots"] | null) => void; onFly: Fly; onError: Err; analyst: string }) {
  const [p, setP] = useState({ municipality: "", max_priority: 5, unit: "grid", cell_m: 500, window_h: 4 });
  const [res, setRes] = useState<CadAnalytics | null>(null);
  const [busy, setBusy] = useState(false);
  const run = async () => {
    setBusy(true);
    try {
      const r = await api.cadAnalytics({ ...p, municipality: p.municipality || null });
      setRes(r);
      onPlaces(r.micro_places.places);
    } catch (e) { onError(e); } finally { setBusy(false); }
  };
  useEffect(() => { setRes(null); onPlaces(null); }, [analyst, onPlaces]);
  const mp = res?.micro_places;
  return (
    <div className="p-3 space-y-3">
      <p className="text-[11px] text-slate-400">
        High-call areas from 911 CAD (synthetic; agency records, every query audited): calls by hour × day, the “power few”
        micro-places, and the 4-hour windows that capture the most calls.
      </p>
      <div className="grid grid-cols-2 gap-2">
        <Select value={p.municipality} onChange={(v) => setP({ ...p, municipality: v })} options={MUNIS.map((m) => [m, m || "All municipalities"] as [string, string])} />
        <Select value={String(p.max_priority)} onChange={(v) => setP({ ...p, max_priority: Number(v) })} options={[["5", "All priorities"], ["3", "P1–P3"], ["2", "P1–P2 (urgent)"], ["1", "P1 only"]]} />
        <Select value={`${p.unit}:${p.cell_m}`} onChange={(v) => { const [u, c] = v.split(":"); setP({ ...p, unit: u, cell_m: Number(c) }); }}
          options={[["grid:250", "250 m cells"], ["grid:500", "500 m cells"], ["grid:1000", "1 km cells"], ["segment:500", "Street segments"]]} />
        <Select value={String(p.window_h)} onChange={(v) => setP({ ...p, window_h: Number(v) })} options={[["2", "2-h windows"], ["4", "4-h windows"], ["8", "8-h shifts"]]} />
      </div>
      <button className="btn-primary" disabled={busy} onClick={run}>{busy ? "Analysing…" : "Analyse CAD"}</button>
      {res && mp && (
        <>
          <div className="label">Calls by day × hour ({res.hour_dow.total.toLocaleString()})</div>
          <Matrix m={res.hour_dow.matrix} rows={res.hour_dow.dow_labels} label="CAD calls by day of week and hour" />
          <div className="label">Suggested deployment windows</div>
          {res.overall_windows.map((w) => (
            <div key={w.start} className="text-[11px] flex gap-2">
              <span className="font-mono w-32">{w.start}–{w.end.split(" ")[1]}</span>
              <span>{w.calls} calls · {pct(w.share_of_calls)} of calls in {pct(w.share_of_time)} of the week</span>
              <span className="ml-auto text-emerald-300">×{w.lift}</span>
            </div>
          ))}
          {res.deployment.length > 1 && res.deployment.slice(0, 5).map((d) => (
            <div key={d.municipality} className="text-[10px] text-slate-400">
              <b className="text-slate-300">{d.municipality}</b> ({d.calls}): {d.windows.map((w) => `${w.start}–${w.end.split(" ")[1]} ×${w.lift}`).join(" · ")}
            </div>
          ))}
          <div className="label">Power few ({mp.unit === "grid" ? `${mp.cell_m} m cells` : "street segments"})</div>
          <div className="text-[11px] text-slate-300">
            Top 5 % of places with calls hold <b>{pct(mp.top_5pct_share)}</b> of calls; top 10 % hold {pct(mp.top_10pct_share)};
            half the calls fall on {mp.places_for_half.toLocaleString()} of {mp.places_with_calls.toLocaleString()} places (Gini {mp.gini}).
            {mp.segments_in_area ? ` ${mp.places_with_calls.toLocaleString()} of ${mp.segments_in_area.toLocaleString()} road segments in the area had any call.` : ""}
          </div>
          {mp.gini < 0.15 && <div className="text-[10px] text-amber-300">Little concentration: the synthetic CAD generator spreads background calls evenly over road segments, unlike real CAD.</div>}
          {mp.places.slice(0, 10).map((pl) => (
            <button key={String(pl.seg_id)} className="row flex gap-2" onClick={() => onFly(pl.lon, pl.lat, 15)}>
              <span className="font-mono w-8">{pl.calls}</span>
              <span className="truncate">{pl.street_name ?? `cell ${pl.seg_id}`} · {pl.municipality}</span>
              <span className="ml-auto text-slate-500 truncate">{pl.top_type}{pl.urgent ? ` · ${pl.urgent} urgent` : ""}</span>
            </button>
          ))}
        </>
      )}
    </div>
  );
}

// --------------------------------------------------------------- traffic ----
export function TrafficPanel({ onHotspots, onFly, onError }: { onHotspots: (h: TrafficHotspots | null) => void; onFly: Fly; onError: Err }) {
  const [sum, setSum] = useState<TrafficSummary | null>(null);
  const [kind, setKind] = useState("all");
  const [hot, setHot] = useState<TrafficHotspots | null>(null);
  useEffect(() => { api.traffic().then(setSum).catch(onError); }, [onError]);
  const run = async (k: string) => {
    setKind(k);
    try {
      const h = await api.trafficHotspots(k);
      setHot(h);
      onHotspots(h);
    } catch (e) { onError(e); }
  };
  const top = hot?.features.filter((f) => f.properties.class.startsWith("Hot")).sort((a, b) => b.properties.z - a.properties.z) ?? [];
  return (
    <div className="p-3 space-y-3">
      <p className="text-[11px] text-slate-400">Toronto Police traffic collisions (open data): Gi* collision hot spots, timing, and killed-or-seriously-injured (KSI) persons.</p>
      <div className="flex gap-2">
        <Select value={kind} onChange={run} options={[["all", "All collisions"], ["injury", "Injury"], ["pedestrian", "Pedestrian"], ["bicycle", "Cyclist"], ["ftr", "Fail to remain"]]} className="flex-1" />
        <button className="btn-primary" onClick={() => run(kind)}>Map hot spots</button>
        {hot && <button className="btn" onClick={() => { setHot(null); onHotspots(null); }}>Clear</button>}
      </div>
      {hot && (
        <>
          <div className="text-[11px] text-slate-300">{String(hot.summary.incidents ?? "")} collisions · {String(hot.summary.fdr_q_lt_05 ?? "")} cells significant after FDR</div>
          {top.slice(0, 8).map((f) => (
            <button key={`${f.properties.i}-${f.properties.j}`} className="row flex gap-2" onClick={() => onFly(f.properties.lon, f.properties.lat, 15)}>
              <span className="font-mono">z {f.properties.z.toFixed(1)}</span><span>{f.properties.count} collisions</span>
              <span className="ml-auto text-slate-500">{f.properties.injury} injury · {f.properties.ped} ped · {f.properties.bike} bike</span>
            </button>
          ))}
        </>
      )}
      {sum && (
        <>
          <div className="text-[11px] text-slate-400">{sum.collisions.toLocaleString()} collisions, {sum.window[0]} → {sum.window[1]}</div>
          <Bars rows={Object.entries(sum.by_type).map(([k, v]) => ({ key: k, count: v, share: v / Math.max(1, sum.collisions) }))} color="#facc15" />
          <div className="label">Day × hour</div>
          <Matrix m={sum.dow_hour} rows={sum.dow_labels} label="collisions by day of week and hour" />
          <div className="label">KSI persons {sum.ksi.window[0]} → {sum.ksi.window[1]} ({sum.ksi.persons.toLocaleString()})</div>
          <KsiYears rows={sum.ksi.by_year} />
          <table className="w-full text-[10px] font-mono">
            <thead><tr className="text-slate-500"><th className="text-left">road user</th><th>killed</th><th>serious</th></tr></thead>
            <tbody>{sum.ksi.by_invtype.slice(0, 7).map((r) => <tr key={r.key}><td>{r.key}</td><td className="text-center text-rose-300">{r.fatal}</td><td className="text-center">{r.major}</td></tr>)}</tbody>
          </table>
          <div className="label">Contributing factors (share of KSI persons)</div>
          <Bars rows={sum.ksi.by_factor} color="#f43f5e" />
        </>
      )}
    </div>
  );
}

function KsiYears({ rows }: { rows: { year: number; fatal: number; major: number }[] }) {
  const mx = Math.max(1, ...rows.map((r) => r.fatal + r.major));
  const w = 240 / Math.max(1, rows.length);
  return (
    <svg viewBox="0 0 250 80" className="w-full" role="img" aria-label="KSI persons by year">
      {rows.map((r, i) => {
        const hm = (r.major / mx) * 62, hf = (r.fatal / mx) * 62;
        return (
          <g key={r.year}>
            <rect x={6 + i * w} y={66 - hm - hf} width={w - 2} height={hm} fill="#fb923c"><title>{`${r.year}: ${r.major} seriously injured`}</title></rect>
            <rect x={6 + i * w} y={66 - hf} width={w - 2} height={hf} fill="#e11d48"><title>{`${r.year}: ${r.fatal} killed`}</title></rect>
            {i % 3 === 0 && <text x={6 + i * w + w / 2} y={76} fontSize={7} fill="#94a3b8" textAnchor="middle">{r.year}</text>}
          </g>
        );
      })}
    </svg>
  );
}

// --------------------------------------------------------------- geocode ----
export function GeocodePanel({ onMarkers, onFly, onError, reverseMode, setReverseMode, lastClick }: {
  onMarkers: (m: { lon: number; lat: number; label: string }[]) => void; onFly: Fly; onError: Err;
  reverseMode: boolean; setReverseMode: (b: boolean) => void; lastClick: { lon: number; lat: number; key: number } | null;
}) {
  const [q, setQ] = useState("100 Queen St W, Toronto");
  const [res, setRes] = useState<GeocodeHit[] | null>(null);
  const [parsed, setParsed] = useState<Record<string, unknown> | null>(null);
  const [rev, setRev] = useState<{ address: string; distance_m: number; confidence: number }[] | null>(null);
  const run = async (e?: React.FormEvent) => {
    e?.preventDefault();
    try {
      const r = await api.geocode(q);
      setRes(r.results);
      setParsed(r.parsed);
      onMarkers(r.results.slice(0, 1).map((h) => ({ lon: h.lon, lat: h.lat, label: h.matched })));
      if (r.results[0]) onFly(r.results[0].lon, r.results[0].lat, 16);
    } catch (err) { onError(err); }
  };
  useEffect(() => {
    if (!lastClick || !reverseMode) return;
    api.reverse(lastClick.lon, lastClick.lat).then((r) => {
      setRev(r.results);
      onMarkers(r.results.slice(0, 1).map((h) => ({ lon: h.lon, lat: h.lat, label: h.address })));
    }).catch(onError);
  }, [lastClick, reverseMode, onMarkers, onError]);
  return (
    <div className="p-3 space-y-3">
      <p className="text-[11px] text-slate-400">
        Address-range interpolation on the Ontario Road Network: the house number is placed along the matching segment side,
        by parity, 10 m off the centre-line. Confidence reflects name, type, direction, municipality and parity matches.
      </p>
      <form onSubmit={run} className="flex gap-2">
        <input className="input flex-1 text-xs" value={q} onChange={(e) => setQ(e.target.value)} placeholder="123 Main St W, Hamilton" />
        <button className="btn-primary">Geocode</button>
      </form>
      {parsed && <div className="text-[10px] font-mono text-slate-500">parsed: {JSON.stringify(parsed)}</div>}
      {res && !res.length && <div className="text-[11px] text-amber-300">No address range contains that number on a matching street.</div>}
      {res?.slice(0, 5).map((h, i) => (
        <button key={i} className="row" onClick={() => { onMarkers([{ lon: h.lon, lat: h.lat, label: h.matched }]); onFly(h.lon, h.lat, 17); }}>
          <div className="flex gap-2"><span>{h.matched}</span><span className="ml-auto font-mono">{(h.confidence * 100).toFixed(0)}%</span></div>
          <div className="text-slate-500">{h.lat.toFixed(5)}, {h.lon.toFixed(5)} · {h.side} side {h.range[0]}–{h.range[1]} · {h.reasons.join(", ")}</div>
        </button>
      ))}
      <label className="flex items-center gap-2 text-xs">
        <input type="checkbox" checked={reverseMode} onChange={(e) => setReverseMode(e.target.checked)} /> Reverse geocode: click the map
      </label>
      {rev?.slice(0, 3).map((r, i) => (
        <div key={i} className="text-[11px]"><b>{r.address}</b> <span className="text-slate-500">· {r.distance_m} m from click · {(r.confidence * 100).toFixed(0)}%</span></div>
      ))}
    </div>
  );
}

// --------------------------------------------------------------- reports ----
export function ReportButtons({ onError }: { onError: Err }) {
  const [busy, setBusy] = useState<string | null>(null);
  const go = async (path: string, name: string) => {
    setBusy(name);
    try { await download(path, name); } catch (e) { onError(e); } finally { setBusy(null); }
  };
  return (
    <div className="flex gap-1.5">
      <button className="btn" disabled={!!busy} title="Weekly crime bulletin (PDF, audited)" onClick={() => go("/bulletin/weekly.pdf", "corridorwatch_weekly_bulletin.pdf")}>
        {busy?.endsWith(".pdf") ? "Building…" : "Bulletin PDF"}
      </button>
      <button className="btn" disabled={!!busy} title="Analytic tables (Excel, audited)" onClick={() => go("/export/analytics.xlsx", "corridorwatch_analytics.xlsx")}>
        {busy?.endsWith(".xlsx") ? "Exporting…" : "Excel"}
      </button>
    </div>
  );
}
