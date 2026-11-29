import { useState } from "react";
import { AlprDevice, AlprRead, Aoristic, api, CoTraveler } from "../api";

const fmt = (s: string) => new Date(s).toLocaleString("en-CA", { timeZone: "America/Toronto", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });

// ------------------------------------------------------------ co-travelers --
export function CoTravelerPanel({ onPick, onError }: { onPick: (r: CoTraveler) => void; onError: (e: unknown) => void }) {
  const [p, setP] = useState({ min_towers: 12, min_municipalities: 3, min_days: 2 });
  const [rows, setRows] = useState<CoTraveler[] | null>(null);
  const [busy, setBusy] = useState(false);
  const run = async () => {
    setBusy(true);
    try {
      setRows((await api.cotravelers(p)).results);
    } catch (e) {
      onError(e);
    } finally {
      setBusy(false);
    }
  };
  const field = (k: keyof typeof p, label: string) => (
    <label className="flex flex-col gap-0.5 text-[10px] text-slate-400">
      {label}
      <input type="number" min={1} className="input w-full text-xs" value={p[k]} onChange={(e) => setP({ ...p, [k]: Number(e.target.value) })} />
    </label>
  );
  return (
    <div className="p-3 space-y-3">
      <p className="text-[11px] text-slate-400">
        Handset pairs whose Timing Advance rings intersect within ±10 min. Spec thresholds (4 / 1 / 1) catch everything but are noisy; the defaults
        were calibrated on synthetic data.
      </p>
      <div className="grid grid-cols-3 gap-2">
        {field("min_towers", "≥ towers")}
        {field("min_municipalities", "≥ municipalities")}
        {field("min_days", "≥ days")}
      </div>
      <button className="btn-primary" disabled={busy} onClick={run}>{busy ? "Running…" : "Find co-travelers"}</button>
      {rows && <div className="label">{rows.length} pairs</div>}
      {rows?.map((r) => (
        <button key={r.imei_a + r.imei_b} className="row" onClick={() => onPick(r)}>
          <div className="font-mono text-[11px]">{r.msisdns_a.join("/")} ⇄ {r.msisdns_b.join("/")}</div>
          <div className="text-slate-400">
            {r.distinct_towers} towers · {r.distinct_municipalities} places ({r.municipalities.join(", ")}) · {r.distinct_days} days
          </div>
        </button>
      ))}
    </div>
  );
}

// ------------------------------------------------------------------- ALPR --
export function AlprPanel({ onReads, onPickDevice, onError, plates }: {
  onReads: (plate: string, reads: AlprRead[]) => void;
  onPickDevice: (d: AlprDevice) => void;
  onError: (e: unknown) => void;
  plates: string[];
}) {
  const [plate, setPlate] = useState("");
  const [fuzzy, setFuzzy] = useState(false);
  const [res, setRes] = useState<{ reads: AlprRead[]; devices: AlprDevice[] } | null>(null);
  const run = async (e?: React.FormEvent) => {
    e?.preventDefault();
    if (!plate) return;
    try {
      const r = await api.alpr(plate, fuzzy);
      setRes(r);
      onReads(r.plate, r.reads);
    } catch (err) {
      onError(err);
    }
  };
  return (
    <div className="p-3 space-y-3">
      <form onSubmit={run} className="flex gap-2">
        <input className="input flex-1 font-mono uppercase" list="plates" placeholder="Plate e.g. ABCD123" value={plate} onChange={(e) => setPlate(e.target.value.toUpperCase())} />
        <datalist id="plates">{plates.map((p) => <option key={p} value={p} />)}</datalist>
        <button className="btn-primary">Correlate</button>
      </form>
      <label className="flex items-center gap-2 text-xs text-slate-400">
        <input type="checkbox" checked={fuzzy} onChange={(e) => setFuzzy(e.target.checked)} /> include OCR misreads (Levenshtein ≤ 1)
      </label>
      <p className="text-[11px] text-slate-500">Devices whose TA ring lies within 3 km of the gantry ±5 min of each plate read.</p>
      {res && (
        <>
          <div className="label">Devices travelling with the plate</div>
          {res.devices.slice(0, 12).map((d) => (
            <button key={d.imei} className="row flex items-center gap-2" onClick={() => onPickDevice(d)}>
              <span className="font-mono flex-1 truncate">{d.msisdns.join("/")}</span>
              <span className="text-slate-400">{d.reads_matched}/{d.total_reads}</span>
              <div className="w-14 h-1.5 bg-slate-800 rounded overflow-hidden">
                <div className="h-full bg-emerald-500" style={{ width: `${Number(d.match_ratio) * 100}%` }} />
              </div>
            </button>
          ))}
          <div className="label">{res.reads.length} gantry reads</div>
          <div className="max-h-48 overflow-y-auto">
            {res.reads.map((r) => (
              <div key={r.read_id} className="text-[10px] font-mono text-slate-400 flex gap-2">
                <span>{fmt(r.read_utc)}</span>
                <span className={r.confidence_pct < 90 ? "text-amber-300" : ""}>{r.plate_number}</span>
                <span className="truncate">{r.direction} {r.highway_exit}</span>
              </div>
            ))}
          </div>
        </>
      )}
    </div>
  );
}

// --------------------------------------------------------------- aoristic --
export function AoristicPanel({ data, offence, setOffence, hours, setHours }: {
  data: Aoristic | null;
  offence: string;
  setOffence: (o: string) => void;
  hours: number[];
  setHours: (h: number[]) => void;
}) {
  const max = Math.max(1e-9, ...(data?.hourly ?? [0]));
  const toggle = (h: number) => setHours(hours.includes(h) ? hours.filter((x) => x !== h) : [...hours, h].sort((a, b) => a - b));
  return (
    <div className="p-3 space-y-3">
      <select className="input w-full text-xs" value={offence} onChange={(e) => setOffence(e.target.value)}>
        <option value="Auto Theft">Auto Theft</option>
        <option value="Break and Enter">Break and Enter</option>
        <option value="">All offences</option>
      </select>
      <p className="text-[11px] text-slate-400">
        Aoristic weight: each occurrence’s probability spread uniformly across its reporting window, summed per local hour.
        Click bars to restrict the KDE hotspot surface to those hours.
      </p>
      <svg viewBox="0 0 240 110" className="w-full" role="img" aria-label="Aoristic hourly weights">
        {data?.hourly.map((w, h) => {
          const bh = (w / max) * 85;
          const on = hours.length === 0 || hours.includes(h);
          return (
            <g key={h} onClick={() => toggle(h)} className="cursor-pointer">
              <rect x={h * 10 + 1} y={0} width={8} height={95} fill="transparent" />
              <rect x={h * 10 + 1} y={92 - bh} width={8} height={bh} rx={1} fill={on ? "#f97316" : "#334155"}>
                <title>{`${String(h).padStart(2, "0")}:00 — weight ${w.toFixed(1)}`}</title>
              </rect>
              {h % 3 === 0 && <text x={h * 10 + 5} y={105} fontSize={7} fill="#94a3b8" textAnchor="middle">{h}</text>}
            </g>
          );
        })}
      </svg>
      <div className="flex items-center gap-2 text-xs">
        <span className="text-slate-400">{data ? `${data.occurrences} occurrences · weight ${data.total_weight.toFixed(0)}` : "loading…"}</span>
        <button className="btn ml-auto" onClick={() => setHours([22, 23, 0, 1, 2, 3, 4, 5])}>Overnight</button>
        <button className="btn" onClick={() => setHours([])}>All hours</button>
      </div>
      {data && (
        <div>
          <div className="label mb-1">Top KDE cells ({data.kde.bandwidth_m} m quartic, {data.kde.cell_m} m grid)</div>
          {data.kde.cells.slice(0, 6).map((c, i) => (
            <div key={i} className="text-[10px] font-mono text-slate-400">
              {c.lat.toFixed(4)}, {c.lon.toFixed(4)} · {c.density_per_km2.toFixed(1)}/km² · {c.contributing} occ.
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
