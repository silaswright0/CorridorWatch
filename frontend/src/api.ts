// CorridorWatch API client (proxied at /api; WebSockets at /api/ws/*).
// Sensitive endpoints (pings, plate reads, CAD) run under the analyst's warrant scope server-side.

export const ANALYSTS = [
  { id: "analyst_01", label: "analyst_01 (analyst)" },
  { id: "analyst_02", label: "analyst_02 (analyst)" },
  { id: "supervisor_01", label: "supervisor_01 (supervisor)" },
] as const;
let analystId = (() => { try { return localStorage.getItem("cw.analyst") ?? "supervisor_01"; } catch { return "supervisor_01"; } })();
export const getAnalyst = () => analystId;
export const setAnalyst = (id: string) => {
  analystId = id;
  try { localStorage.setItem("cw.analyst", id); } catch { /* storage unavailable */ }
};

async function get<T>(path: string): Promise<T> {
  const r = await fetch(`/api${path}`, { headers: { "X-Analyst-Id": analystId } });
  if (!r.ok) {
    let msg = r.statusText;
    try {
      msg = (await r.json()).detail ?? msg;
    } catch {
      /* not json */
    }
    throw new Error(`${r.status}: ${typeof msg === "string" ? msg : JSON.stringify(msg)}`);
  }
  return r.json() as Promise<T>;
}
const qs = (p: Record<string, string | number | boolean | undefined | null>) =>
  "?" + new URLSearchParams(Object.entries(p).filter(([, v]) => v !== undefined && v !== null && v !== "").map(([k, v]) => [k, String(v)])).toString();

export type Position = [number, number];
export interface Feature<G = { type: string; coordinates: unknown }, P = Record<string, unknown>> {
  type: "Feature";
  geometry: G;
  properties: P;
}
export interface FC<G = { type: string; coordinates: unknown }, P = Record<string, unknown>> {
  type: "FeatureCollection";
  features: Feature<G, P>[];
}
export interface Meta {
  analyst: { id: string; role: string };
  event_window_utc: [string, string];
  counts: Record<string, number>;
  bbox: [number, number, number, number];
  tower_sources: Record<string, number>;
}
export interface CoTraveler {
  imei_a: string;
  imei_b: string;
  msisdns_a: string[];
  msisdns_b: string[];
  colocated_events: number;
  distinct_towers: number;
  distinct_municipalities: number;
  municipalities: string[];
  distinct_days: number;
  first_utc: string;
  last_utc: string;
}
export interface AlprRead {
  read_id: string;
  plate_number: string;
  read_utc: string;
  confidence_pct: number;
  gantry_id: string;
  highway_exit: string;
  direction: string;
  lon: number;
  lat: number;
}
export interface AlprDevice {
  imei: string;
  msisdns: string[];
  reads_matched: number;
  total_reads: number;
  match_ratio: string;
  mean_dt_sec: string;
  mean_ring_to_gantry_m: string;
}
export interface KdeCell {
  lon: number;
  lat: number;
  density_per_km2: number;
  contributing: number;
}
export interface Aoristic {
  occurrences: number;
  total_weight: number;
  hourly: number[];
  dow_hour: number[][];
  kde: { bandwidth_m: number; cell_m: number; hours: number[] | null; cells: KdeCell[] };
}
export interface TrackProps {
  ping_id: string;
  msisdn: string;
  imei: string;
  ping_utc: string;
  tower_id: string;
  ta_inner_m: number;
  ta_outer_m: number;
  place_code: string;
  site_lon: number;
  site_lat: number;
}
export interface ReplayEvent {
  type: "CDR" | "ALPR" | "CAD" | "start" | "end";
  event_type?: string;
  id: string;
  ts: string;
  lon: number;
  lat: number;
  msisdn?: string;
  imei?: string;
  tower_id?: string;
  plate_number?: string;
  gantry_id?: string;
  confidence_pct?: number;
  events?: number;
}

export interface CadProps {
  cad_id: string;
  event_type: string;
  priority: number;
  received_utc: string;
  disposition: string;
  municipality: string;
  location_text: string;
  reported_plate: string | null;
}
export interface CadMatch extends CadProps {
  lon: number;
  lat: number;
  narrative: string;
  supporting_pings: number;
  nearest_ping_min: string;
  ring_distance_m: string;
  plate_match: boolean;
}
export interface Authorization {
  warrant_ref: string;
  authorization_type: string;
  target_type: string;
  target_identifier: string;
  valid_from: string;
  valid_to: string;
}

export const api = {
  me: () => get<{ analyst_id: string; role: string; authorizations: Authorization[] }>("/me"),
  cad: () => get<FC<{ type: "Point"; coordinates: Position }, CadProps>>(`/cad${qs({ limit: 50000 })}`),
  cadCorrelate: (ident: string, plate: string | null) =>
    get<{ results: CadMatch[] }>(`/spatial/cad-correlate/${encodeURIComponent(ident)}${qs({ plate })}`),
  meta: () => get<Meta>("/meta"),
  layer: (name: string, limit = 5000, display_radius_m?: number) => get<FC>(`/layers/${name}${qs({ limit, display_radius_m })}`),
  cotravelers: (p: { min_towers: number; min_municipalities: number; min_days: number }) =>
    get<{ results: CoTraveler[] }>(`/spatial/cotravelers${qs(p)}`),
  alpr: (plate: string, fuzzy: boolean) =>
    get<{ plate: string; reads: AlprRead[]; devices: AlprDevice[] }>(`/spatial/alpr-correlate/${encodeURIComponent(plate)}${qs({ fuzzy })}`),
  aoristic: (offence: string | null, hours: number[] | null, bandwidth_m = 750) =>
    get<Aoristic>(`/spatial/aoristic-hotspots${qs({ offence, hours: hours?.join(","), top: 400, bandwidth_m })}`),
  track: (ident: string) => get<FC<{ type: "MultiPolygon"; coordinates: Position[][][] }, TrackProps>>(`/tracks/${encodeURIComponent(ident)}`),
  plates: () => get<{ results: AlprRead[] }>(`/alpr/reads${qs({ limit: 50000 })}`),
};

export function replaySocket(start: Date, end: Date, speed: number): WebSocket {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  return new WebSocket(`${proto}://${location.host}/api/ws/replay${qs({ start: start.toISOString(), end: end.toISOString(), speed, analyst: analystId })}`);
}
