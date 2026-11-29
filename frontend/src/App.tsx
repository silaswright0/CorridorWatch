import { HeatmapLayer } from "@deck.gl/aggregation-layers";
import type { Layer, PickingInfo } from "@deck.gl/core";
import { PathLayer, PolygonLayer, ScatterplotLayer } from "@deck.gl/layers";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AlprRead, Aoristic, api, FC, Meta, Position, replaySocket, ReplayEvent, TrackProps } from "./api";
import MapView from "./components/MapView";
import { AlprPanel, AoristicPanel, CoTravelerPanel } from "./components/Panels";

type Tab = "layers" | "cotravel" | "alpr" | "aoristic";
type RGB = [number, number, number];
const TRACK_COLORS: RGB[] = [[244, 63, 94], [34, 211, 238], [163, 230, 53], [245, 158, 11], [192, 132, 252], [251, 113, 133]];
const CARRIER: Record<string, RGB> = {
  BELL: [56, 189, 248], ROGERS: [248, 113, 113], TELUS: [167, 139, 250], VIDEOTRON: [250, 204, 21],
  "FIXTURE-CARRIER-A": [56, 189, 248], "FIXTURE-CARRIER-B": [167, 139, 250], "FIXTURE-CARRIER-C": [52, 211, 153],
};
const carrierColor = (c: unknown): RGB => CARRIER[String(c)] ?? [148, 163, 184];
const TZ = "America/Toronto";
const fmtT = (ms: number) => new Date(ms).toLocaleString("en-CA", { timeZone: TZ, weekday: "short", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });

interface Track {
  ident: string;
  label: string;
  color: RGB;
  pings: { t: number; ring: Position[][]; centroid: Position; p: TrackProps }[];
}

function centroid(ring: Position[]): Position {
  let x = 0, y = 0;
  for (const [a, b] of ring) { x += a; y += b; }
  return [x / ring.length, y / ring.length];
}

export default function App() {
  const [meta, setMeta] = useState<Meta | null>(null);
  const [tab, setTab] = useState<Tab>("layers");
  const [show, setShow] = useState({ basemap: true, roads: true, sectors: false, gantries: true, heat: true, kde: false, tracks: true, live: true, alpr: true });
  const [roads, setRoads] = useState<FC | null>(null);
  const [towers, setTowers] = useState<FC | null>(null);
  const [gantries, setGantries] = useState<FC | null>(null);
  const [occ, setOcc] = useState<FC | null>(null);
  const [plates, setPlates] = useState<string[]>([]);
  const [offence, setOffence] = useState("Auto Theft");
  const [hours, setHours] = useState<number[]>([]);
  const [aor, setAor] = useState<Aoristic | null>(null);
  const [tracks, setTracks] = useState<Track[]>([]);
  const [trailMin, setTrailMin] = useState(90);
  const [allRings, setAllRings] = useState(false);
  const [alprHits, setAlprHits] = useState<{ plate: string; reads: AlprRead[] } | null>(null);
  const [t, setT] = useState(0);
  const [playing, setPlaying] = useState(false);
  const [speed, setSpeed] = useState(600);
  const [live, setLive] = useState<ReplayEvent[]>([]);
  const [toast, setToast] = useState<string | null>(null);
  const [bounds, setBounds] = useState<[number, number, number, number] | null>(null);
  const [flyTo, setFlyTo] = useState<{ lon: number; lat: number; zoom: number; key: number } | null>(null);
  const ws = useRef<WebSocket | null>(null);
  const buf = useRef<ReplayEvent[]>([]);

  const onError = useCallback((e: unknown) => {
    const m = String((e as Error)?.message ?? e);
    setToast(m);
    setTimeout(() => setToast((x) => (x === m ? null : x)), 6000);
  }, []);

  useEffect(() => {
    api.meta().then((m) => { setMeta(m); setBounds(m.bbox); setT(Date.parse(m.event_window_utc[0]) + 4 * 86400e3 + 26 * 3600e3); }).catch(onError);
    api.layer("roads").then(setRoads).catch(onError);
    api.layer("towers", 50000, 700).then(setTowers).catch(onError);   // 700 m orientation wedges
    api.layer("gantries").then(setGantries).catch(onError);
    api.layer("occurrences").then(setOcc).catch(onError);
    api.plates().then((r) => setPlates([...new Set(r.results.map((x) => x.plate_number))].sort())).catch(onError);
  }, [onError]);

  useEffect(() => {
    api.aoristic(offence || null, hours.length ? hours : null).then(setAor).catch(onError);
  }, [offence, hours, onError]);

  // ---------------------------------------------------------------- tracks --
  const addTrack = useCallback(async (ident: string, label: string) => {
    try {
      const fc = await api.track(ident);
      setTracks((ts) => {
        if (ts.some((x) => x.ident === ident)) return ts;
        const color = TRACK_COLORS[ts.length % TRACK_COLORS.length];
        const pings = fc.features.flatMap((f) => f.geometry.coordinates.map((poly) => ({
          t: Date.parse(f.properties.ping_utc), ring: poly, centroid: centroid(poly[0]), p: f.properties,
        }))).sort((a, b) => a.t - b.t);
        return [...ts, { ident, label, color, pings }];
      });
      setShow((s) => ({ ...s, tracks: true }));
    } catch (e) {
      onError(e);
    }
  }, [onError]);

  // ---------------------------------------------------------------- replay --
  const stop = useCallback(() => {
    ws.current?.close();
    ws.current = null;
    setPlaying(false);
  }, []);
  const play = useCallback(() => {
    if (!meta) return;
    stop();
    const end = Date.parse(meta.event_window_utc[1]);
    const start = t >= end ? Date.parse(meta.event_window_utc[0]) : t;
    const sock = replaySocket(new Date(start), new Date(Math.min(end + 1000, start + 24 * 3600e3)), speed);
    sock.onmessage = (m) => {
      const ev = JSON.parse(m.data) as ReplayEvent;
      if (ev.type === "end") return stop();
      if (ev.type !== "start") buf.current.push(ev);
    };
    sock.onerror = () => onError("replay socket error");
    sock.onclose = () => setPlaying(false);
    ws.current = sock;
    setLive([]);
    setPlaying(true);
  }, [meta, t, speed, stop, onError]);
  useEffect(() => {
    const id = setInterval(() => {
      if (!buf.current.length) return;
      const batch = buf.current.splice(0);
      setT(Date.parse(batch[batch.length - 1].ts));
      setLive((l) => [...l, ...batch].slice(-3000));
    }, 120);
    return () => clearInterval(id);
  }, []);
  useEffect(() => () => ws.current?.close(), []);

  // ---------------------------------------------------------------- layers --
  const layers = useMemo(() => {
    const L: Layer[] = [];
    if (show.heat && occ) {
      const pts = occ.features.filter((f) => !offence || f.properties.offence_type === offence);
      L.push(new HeatmapLayer({
        id: "heat", data: pts, getPosition: (f: (typeof pts)[number]) => f.geometry.coordinates as Position,
        radiusPixels: 35, intensity: 1, threshold: 0.04, opacity: 0.6,
      }));
    }
    if (show.kde && aor) {
      const mx = Math.max(...aor.kde.cells.map((c) => c.density_per_km2), 1e-9);
      L.push(new ScatterplotLayer({
        id: "kde", data: aor.kde.cells, getPosition: (c) => [c.lon, c.lat], getRadius: aor.kde.cell_m / 2, radiusUnits: "meters",
        getFillColor: (c) => [255, Math.round(220 * (1 - c.density_per_km2 / mx)), 0, 60 + Math.round(170 * (c.density_per_km2 / mx))],
        pickable: true, updateTriggers: { getFillColor: mx },
      }));
    }
    if (show.roads && roads) {
      const paths = roads.features.flatMap((f) => (f.geometry.coordinates as Position[][]).map((c) => ({ path: c, p: f.properties })));
      L.push(new PathLayer({ id: "roads", data: paths, getPath: (d) => d.path, getColor: [148, 163, 184, 200], getWidth: 3, widthUnits: "pixels", pickable: true }));
    }
    if (show.sectors && towers) {
      L.push(new PolygonLayer({
        id: "sectors", data: towers.features, getPolygon: (f: FC["features"][number]) => (f.geometry.coordinates as Position[][]),
        getFillColor: (f: FC["features"][number]) => [...carrierColor(f.properties.carrier), 38] as [number, number, number, number],
        getLineColor: (f: FC["features"][number]) => [...carrierColor(f.properties.carrier), 150] as [number, number, number, number],
        lineWidthMinPixels: 0.6, stroked: true, pickable: true,
      }));
    }
    if (show.tracks) {
      tracks.forEach((tr) => {
        const vis = tr.pings.filter((x) => x.t <= t && (allRings || x.t >= t - trailMin * 60e3));
        L.push(new PolygonLayer({
          id: `rings-${tr.ident}`, data: vis, getPolygon: (d) => d.ring,
          getFillColor: (d) => [...tr.color, allRings ? 30 : Math.round(30 + 110 * (1 - (t - d.t) / (trailMin * 60e3)))] as [number, number, number, number],
          getLineColor: [...tr.color, 220], lineWidthMinPixels: 1, pickable: true, updateTriggers: { getFillColor: [t, allRings, trailMin] },
        }));
        const past = tr.pings.filter((x) => x.t <= t && x.t >= t - 24 * 3600e3);
        // Split the trajectory wherever pings are > 20 min apart, so gaps don't draw false straight-line travel.
        const segs: Position[][] = [];
        past.forEach((x, i) => {
          if (i === 0 || x.t - past[i - 1].t > 20 * 60e3) segs.push([]);
          segs[segs.length - 1].push(x.centroid);
        });
        const multi = segs.filter((s) => s.length > 1).map((path) => ({ path }));
        if (multi.length) {
          L.push(new PathLayer({ id: `path-${tr.ident}`, data: multi, getPath: (d) => d.path, getColor: [...tr.color, 200], getWidth: 3, widthUnits: "pixels" }));
        }
        const head = past[past.length - 1];
        if (head) L.push(new ScatterplotLayer({ id: `head-${tr.ident}`, data: [head], getPosition: (d) => d.centroid, getRadius: 7, radiusUnits: "pixels", getFillColor: tr.color, stroked: true, getLineColor: [255, 255, 255], lineWidthMinPixels: 2 }));
      });
    }
    if (show.gantries && gantries) {
      L.push(new ScatterplotLayer({
        id: "gantries", data: gantries.features, getPosition: (f: FC["features"][number]) => f.geometry.coordinates as Position,
        getRadius: 5, radiusUnits: "pixels", getFillColor: [250, 204, 21], stroked: true, getLineColor: [15, 23, 42], lineWidthMinPixels: 1, pickable: true,
      }));
    }
    if (show.alpr && alprHits) {
      const recent = alprHits.reads.filter((r) => Date.parse(r.read_utc) <= t);
      L.push(new ScatterplotLayer({
        id: "alpr-hits", data: recent, getPosition: (r) => [r.lon, r.lat], radiusUnits: "pixels",
        getRadius: (r) => (t - Date.parse(r.read_utc) < 30 * 60e3 ? 16 : 9), getFillColor: (r) => (r.confidence_pct < 90 ? [251, 146, 60, 200] : [16, 185, 129, 200]),
        stroked: true, getLineColor: [255, 255, 255], lineWidthMinPixels: 1, pickable: true, updateTriggers: { getRadius: t },
      }));
    }
    if (show.live && live.length) {
      const win = live.filter((e) => Date.parse(e.ts) >= t - 20 * 60e3);
      L.push(new ScatterplotLayer({
        id: "live", data: win, getPosition: (e) => [e.lon, e.lat], radiusUnits: "pixels",
        getRadius: (e) => (e.type === "ALPR" ? 9 : 4), getFillColor: (e) => (e.type === "ALPR" ? [250, 204, 21, 230] : [56, 189, 248, Math.max(40, 220 - Math.round((t - Date.parse(e.ts)) / 6000))]),
        pickable: true, updateTriggers: { getFillColor: t },
      }));
    }
    return L;
  }, [show, occ, offence, aor, roads, towers, tracks, t, trailMin, allRings, gantries, alprHits, live]);

  const tooltip = useCallback((info: PickingInfo): string | null => {
    const o = info.object as Record<string, unknown> | undefined;
    if (!o || !info.layer) return null;
    const id = info.layer.id;
    const p = (o.properties ?? o.p ?? o) as Record<string, unknown>;
    if (id === "sectors") return `<b>${p.tower_id}</b><br/>${p.carrier} · ${p.technology} · ${p.frequency_mhz} MHz<br/>az ${p.azimuth_deg}° · bw ${p.beamwidth_deg}° · coverage ${p.max_radius_m} m<br/>${p.source}`;
    if (id === "gantries") return `<b>${p.gantry_id}</b><br/>${p.highway_exit} (${p.direction})`;
    if (id === "roads") return `${p.road_name}`;
    if (id.startsWith("rings-")) return `<b>${p.msisdn}</b><br/>${fmtT(Date.parse(String(p.ping_utc)))}<br/>${p.tower_id} · TA ${Math.round(Number(p.ta_inner_m))}–${Math.round(Number(p.ta_outer_m))} m · ${p.place_code}`;
    if (id === "kde") return `${Number(o.density_per_km2).toFixed(1)} /km² · ${o.contributing} occurrences`;
    if (id === "alpr-hits") return `<b>${o.plate_number}</b> ${o.confidence_pct}%<br/>${o.highway_exit} ${o.direction}<br/>${fmtT(Date.parse(String(o.read_utc)))}`;
    if (id === "live") return o.type === "ALPR" ? `ALPR <b>${o.plate_number}</b> @ ${o.gantry_id}` : `CDR ${o.msisdn} @ ${o.tower_id}`;
    return null;
  }, []);

  const t0 = meta ? Date.parse(meta.event_window_utc[0]) : 0;
  const t1 = meta ? Date.parse(meta.event_window_utc[1]) : 1;
  const toggle = (k: keyof typeof show, label: string, hint?: string) => (
    <label className="flex items-center gap-2 text-xs py-0.5" title={hint}>
      <input type="checkbox" checked={show[k]} onChange={(e) => setShow({ ...show, [k]: e.target.checked })} /> {label}
    </label>
  );

  return (
    <div className="h-full flex flex-col">
      <header className="flex items-center gap-3 px-4 h-11 border-b border-slate-800 bg-slate-900/80 shrink-0">
        <div className="font-bold tracking-wide text-orange-300">CorridorWatch</div>
        <div className="text-[11px] text-slate-500 hidden lg:block">Hwy 401 / 6 / 403 corridor · RTOC replay · synthetic movement data</div>
        {meta && (
          <div className="ml-auto text-[10px] text-slate-500 font-mono">
            {meta.counts["investigative_events.cdr_pings"].toLocaleString()} pings · {meta.counts["investigative_events.alpr_reads"].toLocaleString()} ALPR ·
            towers: {Object.entries(meta.tower_sources).map(([k, v]) => `${k} ${v}`).join(", ")}
          </div>
        )}
      </header>
      <div className="flex-1 min-h-0 flex">
        <aside className="w-[340px] shrink-0 border-r border-slate-800 flex flex-col bg-slate-900/40">
          <nav className="flex border-b border-slate-800 shrink-0">
            {(["layers", "cotravel", "alpr", "aoristic"] as Tab[]).map((k) => (
              <button key={k} className={tab === k ? "tab-active" : "tab"} onClick={() => setTab(k)}>
                {{ layers: "Layers", cotravel: "Co-travel", alpr: "ALPR", aoristic: "Hotspots" }[k]}
              </button>
            ))}
          </nav>
          <div className="flex-1 overflow-y-auto">
            {tab === "layers" && (
              <div className="p-3 space-y-3">
                <div>
                  <div className="label mb-1">Map layers</div>
                  {toggle("basemap", "Basemap (OpenStreetMap raster)", "external tile server — set VITE_BASEMAP_TILES to self-host")}
                  {toggle("roads", "Highways 401 / 6 / 403")}
                  {toggle("sectors", "Cell sectors (700 m orientation wedges)", "hover a wedge for its true coverage radius")}
                  {toggle("gantries", "ALPR gantries")}
                  {toggle("heat", "Occurrence heatmap")}
                  {toggle("kde", "KDE hotspot cells (aoristic-weighted)")}
                  {toggle("tracks", "Device tracks (TA rings + path)")}
                  {toggle("alpr", "ALPR hits for queried plate")}
                  {toggle("live", "Live replay events")}
                </div>
                <div>
                  <div className="label mb-1">Tracked devices ({tracks.length})</div>
                  {!tracks.length && <p className="text-[11px] text-slate-500">Add devices from Co-travel or ALPR.</p>}
                  {tracks.map((tr) => (
                    <div key={tr.ident} className="flex items-center gap-2 text-xs py-0.5">
                      <span className="w-3 h-3 rounded-sm" style={{ background: `rgb(${tr.color.join(",")})` }} />
                      <span className="font-mono flex-1 truncate" title={tr.ident}>{tr.label}</span>
                      <span className="text-slate-500">{tr.pings.length}</span>
                      <button className="text-rose-400" onClick={() => setTracks((ts) => ts.filter((x) => x.ident !== tr.ident))}>×</button>
                    </div>
                  ))}
                  <label className="flex items-center gap-2 text-xs mt-2">
                    Ring trail
                    <input type="range" min={15} max={720} step={15} value={trailMin} onChange={(e) => setTrailMin(Number(e.target.value))} className="flex-1" />
                    <span className="w-12 text-right text-slate-400">{trailMin} min</span>
                  </label>
                  <label className="flex items-center gap-2 text-xs">
                    <input type="checkbox" checked={allRings} onChange={(e) => setAllRings(e.target.checked)} /> show every ring up to the scrubber
                  </label>
                </div>
                <div className="text-[10px] text-slate-500 space-y-1">
                  <div className="flex flex-wrap gap-x-3 gap-y-1">
                    {["BELL", "ROGERS", "TELUS", "VIDEOTRON"].map((c) => (
                      <span key={c} className="flex items-center gap-1">
                        <span className="w-2.5 h-2.5 rounded-sm" style={{ background: `rgb(${carrierColor(c).join(",")})` }} />{c.toLowerCase()}
                      </span>
                    ))}
                  </div>
                  <div>Sector colour = carrier (Vidéotron operates Freedom Mobile's network). Rings = LTE Timing Advance annulus (78 m steps, ±1 step).</div>
                  <div>Sources: {meta ? Object.entries(meta.tower_sources).map(([k, v]) => `${v.toLocaleString()} ${k} sectors`).join(", ") : "…"}. Movement, CDR and ALPR are synthetic.</div>
                </div>
              </div>
            )}
            {tab === "cotravel" && (
              <CoTravelerPanel
                onError={onError}
                onPick={(r) => {
                  addTrack(r.imei_a, r.msisdns_a.join("/"));
                  addTrack(r.imei_b, r.msisdns_b.join("/"));
                  setT(Date.parse(r.first_utc) + 3 * 3600e3);
                }}
              />
            )}
            {tab === "alpr" && (
              <AlprPanel
                plates={plates}
                onError={onError}
                onReads={(plate, reads) => {
                  setAlprHits({ plate, reads });
                  if (reads[0]) setT(Date.parse(reads[Math.min(reads.length - 1, 3)].read_utc));
                }}
                onPickDevice={(d) => addTrack(d.imei, d.msisdns.join("/"))}
              />
            )}
            {tab === "aoristic" && (
              <AoristicPanel data={aor} offence={offence} setOffence={(o) => { setOffence(o); setShow((s) => ({ ...s, heat: true, kde: true })); }} hours={hours}
                setHours={(h) => { setHours(h); setShow((s) => ({ ...s, kde: true })); }} />
            )}
          </div>
        </aside>
        <main className="flex-1 min-w-0 flex flex-col">
          <div className="relative flex-1 min-h-0">
            <MapView layers={layers} basemap={show.basemap} bounds={bounds} flyTo={flyTo} getTooltip={tooltip} />
            <div className="absolute top-2 left-2 flex gap-1.5">
              {Object.entries({ Corridor: null, Toronto: [-79.45, 43.7, 10.3], London: [-81.22, 42.95, 10.5], Windsor: [-82.95, 42.27, 10.5] }).map(([name, v]) => (
                <button key={name} className="btn bg-slate-900/90" onClick={() => (v ? setFlyTo({ lon: v[0], lat: v[1], zoom: v[2], key: Date.now() }) : meta && setBounds([...meta.bbox]))}>
                  {name}
                </button>
              ))}
            </div>
          </div>
          {/* ------------------------------------------------ timeline scrubber */}
          <section className="h-[72px] shrink-0 border-t border-slate-800 bg-slate-900/70 px-4 py-2 flex items-center gap-3">
            <button className={playing ? "btn-danger w-20" : "btn-primary w-20"} disabled={!meta} onClick={playing ? stop : play}>
              {playing ? "■ Pause" : "▶ Replay"}
            </button>
            <select className="input text-xs" value={speed} onChange={(e) => setSpeed(Number(e.target.value))} title="simulated seconds per real second">
              {[60, 300, 600, 1800, 3600].map((s) => <option key={s} value={s}>{s}×</option>)}
            </select>
            <div className="flex-1 flex flex-col">
              <input type="range" min={t0} max={t1} step={60e3} value={t || t0} disabled={!meta}
                onChange={(e) => { if (playing) stop(); setT(Number(e.target.value)); }} aria-label="timeline scrubber" />
              <div className="flex justify-between text-[10px] text-slate-500 font-mono">
                <span>{meta ? fmtT(t0) : ""}</span>
                <span className="text-sky-300 text-xs">{t ? fmtT(t) : ""} {TZ.split("/")[1]}</span>
                <span>{meta ? fmtT(t1) : ""}</span>
              </div>
            </div>
            <div className="text-[10px] text-slate-500 w-36 text-right">
              {playing ? "streaming via Redis → WebSocket" : "paused"}<br />
              {live.length ? `${live.length} events buffered` : ""}
            </div>
          </section>
        </main>
      </div>
      {toast && <div className="fixed bottom-24 right-4 z-50 panel px-3 py-2 text-xs max-w-md" role="status">{toast}</div>}
    </div>
  );
}
