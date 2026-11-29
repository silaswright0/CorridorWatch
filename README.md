# CorridorWatch — Geospatial Crime & Cell-Tower Trajectory System

Tactical geospatial platform (ArcGIS Crime Analysis / CellHawk-style) for mobile organized-crime rings on
Southern Ontario's Hwy 401 / 6 / 403 corridor. **Towers, highways and crime occurrences are real Canadian open data;
all movement, CDR and ALPR data is synthetic.**

## Build status

| Phase | Scope | Status |
|---|---|---|
| 1 | `docker-compose.yml`, PostGIS schema + RF wedge / TA ring engine, ingestion + movement seeding, verification | ✅ verified on real data |
| 2 | FastAPI `/spatial/*` endpoints, WebSocket/Redis replay, pytest | ✅ 30 tests pass on real data |
| 2b | QGIS tactical briefing map PDF (`docs/briefing_maps/`) | ⏳ needs QGIS desktop |
| 3 | React + MapLibre GL + Deck.gl viewer with timeline scrubber | ✅ built, driven in browser |

## Phase 3 — Viewer (`frontend/`)

```powershell
docker compose up -d --build                     # everything; viewer at http://localhost:8082
cd frontend; npm install; npm run dev            # or dev server at http://localhost:5174 (proxies /api + WS -> :8002)
```

* **Deck.gl layers:** `PolygonLayer` RF sectors and TA rings · `PathLayer` highways and device trajectories (split at gaps
  over 20 min) · `ScatterplotLayer` gantries, ALPR hits, KDE cells, live events · `HeatmapLayer` occurrences.
* **Co-travel tab:** run the analysis, click a pair to load both handsets as coloured TA-ring tracks.
* **ALPR tab:** plate → gantry hits on the map + ranked devices; click one to track it. Optional OCR-misread matching.
* **Hotspots tab:** aoristic 24-hour bar chart; click bars (or "Overnight") to recompute the KDE surface for those hours.
* **Scrubber + replay:** drag through the 14 days; ▶ streams events from the scrubber time via Redis → WebSocket at 60–3600×.
* **Basemap:** OpenStreetMap raster tiles (free, no key, but an **external** request). Set `VITE_BASEMAP_TILES` at build
  time to a self-hosted tile server, or untick the basemap; every analytic layer comes from the local API.

## Quick start (Phase 1)

```powershell
docker compose up -d
py -3.12 -m venv .venv; .venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python -I scripts\fetch_open_data.py        # ~75 MB download -> data/open_data/ (see below)
$D = "data\open_data"
.venv\Scripts\python -I scripts\ingest_open_data.py --orn $D\orn\orn_segments_401_403_6.geojson `
    --ised-csv $D\ised\Site_Data_Extract_FX.csv --tps-csv $D\tps\tps_autotheft_bne_2025-10-01_2026-10-01.csv
# (run ingest_open_data.py with no arguments for the offline fixtures instead)
.venv\Scripts\python scripts\seed_corridor_movement.py     # 14 days of pings + ALPR reads
.venv\Scripts\python scripts\verify_phase1.py              # 22 checks
```

Ports: PostGIS `5434` (QGIS: user `cw_reader`), Redis `6380`. RAM caps: PostGIS 768 MB, Redis 128 MB.

## Phase 2 — API (`api/corridorwatch`, container `cw-api` on port 8002, read-only `cw_reader` role)

```powershell
cd api; ..\.venv\Scripts\python -m pytest
```

| Endpoint | What it does |
|---|---|
| `GET /spatial/cotravelers` | Handset pairs whose TA rings intersect within ±`window_min` (time-bucketed hash join, 1.7 s on 42k pings) |
| `GET /spatial/alpr-correlate/{plate}` | Devices with a ring within `km` of the gantry ±`minutes` of each read; `fuzzy=true` adds OCR misreads (Levenshtein ≤ 1) |
| `GET /spatial/aoristic-hotspots` | Aoristic hourly + day-of-week weights (mass-conserving) and a quartic KDE on a UTM grid, optionally restricted to local hours |
| `GET /layers/{towers,sites,roads,gantries,occurrences,places}` | GeoJSON assembled in PostGIS (18k sectors in ~1 s); `bbox`; `display_radius_m` caps drawn wedge length |
| `GET /tracks/{msisdn or imei}`, `/alpr/reads`, `/meta` | Trajectory rings, plate reads, dataset extent |
| `WS /ws/replay?start&end&speed` | Private replay: events → per-session Redis stream → socket, ending with `{"type":"end"}` |
| `WS /ws/rtoc` + `scripts/replay_feed.py` | Shared live RTOC stream `rtoc:events` |

**Co-traveler thresholds.** On the fixture network the spec's thresholds (≥ 4 towers) found all 27 true pairs at only 16 %
precision; the API defaults (≥ 12 towers, ≥ 3 municipalities, ≥ 2 days) kept recall 1.00 at ~0.90 precision. On the **real
ISED network** (18,180 sectors) the same defaults return exactly the 27 true pairs (precision 1.00): denser real coverage spreads
pings across more sectors, so chance overlaps drop. The 3 innocent couples are correctly reported: they really do co-travel.
**Movement is synthetic, so thresholds still need re-tuning on real CDR returns.**

## Geometry engine (`postgis/init.sql`)

* `fn_sector_wedge(site, azimuth, beamwidth, radius)` — pie wedge built in **EPSG:26917**, with UTM meridian
  convergence applied so true-north ISED azimuths become grid bearings (≈1.4° at Windsor). Stored in EPSG:4326.
* `fn_ta_ring(site, az, bw, inner_m, outer_m)` — `ST_Difference(outer_wedge, inner_wedge)` annular sector.
* Triggers fill `cell_towers.sector_geom` and `cdr_pings.ta_ring_geom` automatically (also for live replay inserts).
* TA bands: 78.12 m LTE steps; each ping stores the measured step ±1 (234 m band) to model estimation error.

## Data inputs (real open data, fetched by `scripts/fetch_open_data.py`)

| Input | Source | What is loaded |
|---|---|---|
| Cell towers | ISED [Terrestrial Spectrum Licence Site Data Extract](https://ised-isde.canada.ca/site/spectrum-management-system/en/download-sms-data) (`Site_Data_Extract_FX.zip`, 71 MB → 1.2 GB CSV, monthly) | 658,798 Ontario LTE/5G band records of Bell, Rogers/Fido, TELUS, Vidéotron/Freedom collapsed to **18,180 sectors at 6,279 sites** within 10 km of the corridor; real azimuth + horizontal beamwidth; coverage radius by band (no clutter model). Licensee contact columns are never read. |
| Roads | Ontario GeoHub **ORN Composite – Segment** (ArcGIS query, `ROUTE_NUMBER` 401/403/6) | 1,593 carriageway segments routed into continuous centre-lines: 401 = 385.8 km (2.8 km bridged at the Hwy 6 concurrency), 403 = 120.9 km (37.3 km bridged where it is co-signed QEW / unrouted), Hwy 6 = 11.9 km Hanlon Expressway |
| Occurrences | Toronto Police **Major Crime Indicators** open data (ArcGIS query), Auto Theft + Break and Enter, Oct 2025 – Sep 2026 | 12,543 geocoded occurrences (1,113 without coordinates dropped); aoristic window = occurrence hour → report hour, capped at 72 h |
| ALPR gantries | none public | 36 synthetic gantries (18 interchanges × 2 directions), projected onto the real highways |

Provenance (URL, retrieval time, bytes, SHA-256) is recorded in `data/open_data/SOURCES.json`, which is gitignored with the data.
Licences: Open Government Licence – Canada (ISED), Open Government Licence – Ontario (ORN), TPS Open Data terms.

Findings from the real TPS data: auto-theft aoristic weight peaks at **05:00** with 43 % in the eight overnight hours
(33 % if uniform). The densest auto-theft surface is around Yonge & Finch; break-and-enter peaks downtown near Yonge & Bloor.

## Scenario (seed 401, 2026-10-05 → 2026-10-19 local)

* 10 suspect vehicles / 25 suspect devices: 5 clean+dirty pairs, 5 three-device crews, SV03+SV04 convoy on
  6 nights, 2 burner handsets swapping SIMs.
* 60 background vehicles / 63 devices: commuters, long-haul drivers, locals, and 3 innocent couples who
  genuinely co-travel (expected false positives for the co-traveler query).
* Answer key: `data/ground_truth/corridor_answer_key.json`; per-ping true GPS: `gps_truth.csv` (never loaded).
* Phone numbers use the NANP fictional block `NXX-555-01XX`.
