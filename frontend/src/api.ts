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

// ---------------------------------------------------------- analyst statistics
export interface GiCell { i: number; j: number; count: number; lon: number; lat: number; z: number; p: number; q: number; class: string }
export interface HotArea { area_id: string; cells: number; incidents: number; peak_z: number; min_q: number; lon: number; lat: number }
export interface GiResult extends FC<{ type: "Polygon"; coordinates: Position[][] }, GiCell> {
  params: Record<string, string | number | null>;
  areas: HotArea[];
  summary: { cells: number; incidents: number; classes: Record<string, number>; raw_p_lt_05: number; fdr_q_lt_05: number;
    hot_cells_share_of_incidents: number; hot_cells_share_of_area: number };
}
export interface KnoxResult {
  offence: string; events: number; pairs: number; permutations: number; spatial_bands: string[]; temporal_bands: string[];
  observed: number[][]; expected: number[][]; knox_ratio: number[][]; p: number[][];
  significant_cells: { distance: string; time: string; ratio: number; p: number }[];
}
export interface ForecastWeek { week: string; observed: number; expected: number; lo95: number; hi95: number; ewma: number; ewma_ucl: number; exceeds_pi: boolean; ewma_alert: boolean }
export interface DivisionForecast {
  division: string; weeks_of_history: number; first_week: string; last_week: string; seasonal: boolean; mean_weekly: number; model: string;
  history: ForecastWeek[]; forecast: { week: string; mean: number; lo80: number; hi80: number; lo95: number; hi95: number }[]; alerts: ForecastWeek[];
}
export interface ForecastResult { offence: string; backtest_all: Record<string, number> | null; divisions: DivisionForecast[] }
export interface RegressionResult {
  offence: string; n: number; response: string; variables: { key: string; label: string }[];
  correlations: { key: string; label: string; pearson_r: number; pearson_p: number; spearman_rho: number; spearman_p: number }[];
  ols: { r2: number; adj_r2: number; f_p: number; aic: number; coefficients: { term: string; coef: number; se: number; p: number; vif: number | null }[];
    diagnostics: Record<string, number> };
  negbin: { pseudo_r2: number; alpha: number; coefficients: { term: string; irr: number; p: number }[] };
  morans_i_residuals: { I: number; expected_I: number; z_perm: number; p_perm: number };
  morans_i_response: { I: number; p_perm: number };
  neighbourhoods: { hood_id: number; name: string; count: number; rate: number; fitted: number; residual: number }[];
  notes: string[];
}
export interface FreqRow { key: string; count: number; share: number }
export interface Profiles {
  incidents: number; premises: FreqRow[]; offence_detail: FreqRow[]; time_bands: string[];
  premises_by_time: ({ premises: string } & Record<string, number | string>)[]; dow_hour: number[][]; dow_labels: string[];
  divisions: FreqRow[]; neighbourhoods: FreqRow[]; monthly: FreqRow[];
}
export interface Series {
  series_id: string; offence: string; detail: string; premises: string; incidents: number; first_date: string; last_date: string;
  span_days: number; radius_m: number; centroid: Position; divisions: string[]; neighbourhoods: string[]; hour_mode: number;
  background_in_radius: number; expected_in_window: number; p: number; q: number; likely_series: boolean; emerging: boolean;
  members: { occ_id: string; date: string; hour: number; lon: number; lat: number }[];
}
export interface SeriesResult { incidents_scanned: number; clusters: number; likely_series: number; emerging: number; data_last_date: string; series: Series[]; params: Record<string, unknown> }
export interface CadPlace { seg_id: string | number; street_name: string | null; municipality: string; calls: number; urgent: number; top_type: string; lon: number; lat: number; geometry: { type: string; coordinates: unknown } }
export interface DeployWindow { start: string; end: string; calls: number; share_of_calls: number; share_of_time: number; lift: number }
export interface CadAnalytics {
  hour_dow: { matrix: number[][]; dow_labels: string[]; total: number; by_hour: number[]; by_dow: number[] };
  overall_windows: DeployWindow[];
  micro_places: { unit: string; cell_m: number | null; places_with_calls: number; calls: number; places: CadPlace[]; top_1pct_share: number; top_5pct_share: number;
    top_10pct_share: number; top_25pct_share: number; places_for_half: number; gini: number; lorenz: number[]; segments_in_area?: number };
  grid_hotspots: CadPlace[];
  deployment: { municipality: string; calls: number; windows: DeployWindow[] }[];
}
export interface GeocodeHit {
  lon: number; lat: number; confidence: number; matched: string; seg_id: number; side: string; municipality: string | null;
  house_number: number; range: [number, number]; reasons: string[];
}
export interface TrafficSummary {
  window: [string, string]; collisions: number; by_type: Record<string, number>; dow_hour: number[][]; dow_labels: string[];
  by_division: FreqRow[];
  ksi: { window: [string, string]; persons: number; by_year: { year: number; fatal: number; major: number }[];
    by_invtype: { key: string; fatal: number; major: number }[]; by_factor: FreqRow[]; by_light: FreqRow[] };
}
export interface TrafficHotspots extends FC<{ type: "Polygon"; coordinates: Position[][] }, GiCell & { injury: number; fatal: number; ped: number; bike: number }> {
  summary: Record<string, unknown>;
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
  giHotspots: (offence: string, cell_m: number, band_m: number) => get<GiResult>(`/stats/hotspots${qs({ offence, cell_m, band_m })}`),
  knox: (offence: string, permutations = 999) => get<KnoxResult>(`/stats/knox${qs({ offence, permutations })}`),
  forecast: (offence: string) => get<ForecastResult>(`/stats/forecast${qs({ offence })}`),
  regression: (offence: string) => get<RegressionResult>(`/stats/regression${qs({ offence })}`),
  profiles: (offence: string | null, division: string | null) => get<Profiles>(`/stats/profiles${qs({ offence, division })}`),
  series: (p: { offence?: string | null; eps_m: number; eps_days: number; eps_hours: number; min_samples: number }) =>
    get<SeriesResult>(`/series${qs(p)}`),
  cadAnalytics: (p: { municipality?: string | null; max_priority: number; unit: string; cell_m: number; window_h: number; types?: string | null }) =>
    get<CadAnalytics>(`/cad/analytics${qs(p)}`),
  geocode: (q: string) => get<{ query: string; parsed: Record<string, unknown>; results: GeocodeHit[] }>(`/geocode${qs({ q })}`),
  reverse: (lon: number, lat: number) => get<{ results: (GeocodeHit & { address: string; distance_m: number })[] }>(`/geocode/reverse${qs({ lon, lat })}`),
  traffic: () => get<TrafficSummary>("/traffic/summary"),
  trafficHotspots: (kind: string) => get<TrafficHotspots>(`/traffic/hotspots${qs({ kind })}`),
};

/** Authenticated file download (bulletin PDF, Excel export): the analyst header cannot ride on a plain link. */
export async function download(path: string, filename: string): Promise<void> {
  const r = await fetch(`/api${path}`, { headers: { "X-Analyst-Id": analystId } });
  if (!r.ok) throw new Error(`${r.status}: ${r.statusText}`);
  const url = URL.createObjectURL(await r.blob());
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}

export function replaySocket(start: Date, end: Date, speed: number): WebSocket {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  return new WebSocket(`${proto}://${location.host}/api/ws/replay${qs({ start: start.toISOString(), end: end.toISOString(), speed, analyst: analystId })}`);
}
