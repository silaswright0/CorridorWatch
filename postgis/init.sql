-- =============================================================================
-- CorridorWatch — PostGIS 3.4 spatial schema
--   Storage CRS  : EPSG:4326 (WGS 84)
--   Planar math  : EPSG:26917 (NAD83 / UTM 17N) — all distances in metres
-- =============================================================================
CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS fuzzystrmatch;      -- levenshtein() for ALPR OCR-misread tolerance

CREATE SCHEMA IF NOT EXISTS gis_infrastructure;
CREATE SCHEMA IF NOT EXISTS investigative_events;

-- LTE Timing Advance step (TA unit = 16 Ts -> ~78.12 m one-way distance).
CREATE OR REPLACE FUNCTION gis_infrastructure.ta_step_m() RETURNS double precision
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$ SELECT 78.12::double precision $$;

-- Meridian convergence (degrees) for UTM 17N (central meridian -81°).
-- Grid bearing = true bearing - convergence. ISED azimuths are true-north.
CREATE OR REPLACE FUNCTION gis_infrastructure.utm17_convergence_deg(p_lon double precision, p_lat double precision)
RETURNS double precision LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
  SELECT degrees(atan(tan(radians(p_lon - (-81.0))) * sin(radians(p_lat))))
$$;

-- Directional RF pie wedge built in UTM 17N, returned in EPSG:4326.
--   p_azimuth_deg : true-north azimuth of the antenna boresight
--   p_beamwidth   : horizontal half-power beamwidth (>= 360 -> omni disc)
CREATE OR REPLACE FUNCTION gis_infrastructure.fn_sector_wedge(
    p_site geometry, p_azimuth_deg double precision, p_beamwidth_deg double precision,
    p_radius_m double precision, p_segments integer DEFAULT 24)
RETURNS geometry LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE AS $$
DECLARE
  c      geometry := ST_Transform(p_site, 26917);
  cx     double precision := ST_X(c);
  cy     double precision := ST_Y(c);
  grid_az double precision;
  a      double precision;
  pts    geometry[] := ARRAY[]::geometry[];
  i      integer;
BEGIN
  IF p_radius_m IS NULL OR p_radius_m <= 0 THEN
    RETURN NULL;
  END IF;
  IF p_beamwidth_deg IS NULL OR p_beamwidth_deg >= 360 THEN
    RETURN ST_Transform(ST_Buffer(c, p_radius_m, 32), 4326);
  END IF;
  grid_az := p_azimuth_deg - gis_infrastructure.utm17_convergence_deg(ST_X(p_site), ST_Y(p_site));
  pts := pts || ST_MakePoint(cx, cy);
  FOR i IN 0..p_segments LOOP
    a := radians(grid_az - p_beamwidth_deg / 2.0 + p_beamwidth_deg * i / p_segments);
    pts := pts || ST_MakePoint(cx + p_radius_m * sin(a), cy + p_radius_m * cos(a));
  END LOOP;
  pts := pts || ST_MakePoint(cx, cy);
  RETURN ST_Transform(ST_SetSRID(ST_MakePolygon(ST_MakeLine(pts)), 26917), 4326);
END $$;

-- CellHawk-style Timing Advance annular sector: outer wedge minus inner wedge.
CREATE OR REPLACE FUNCTION gis_infrastructure.fn_ta_ring(
    p_site geometry, p_azimuth_deg double precision, p_beamwidth_deg double precision,
    p_inner_m double precision, p_outer_m double precision)
RETURNS geometry LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE AS $$
DECLARE
  outer_w geometry;
  inner_w geometry;
BEGIN
  IF p_outer_m IS NULL OR p_outer_m <= coalesce(p_inner_m, 0) THEN
    RETURN NULL;
  END IF;
  outer_w := ST_Transform(gis_infrastructure.fn_sector_wedge(p_site, p_azimuth_deg, p_beamwidth_deg, p_outer_m, 48), 26917);
  IF coalesce(p_inner_m, 0) <= 0 THEN
    RETURN ST_Multi(ST_Transform(outer_w, 4326));
  END IF;
  -- Slightly over-sized inner wedge (more segments) so the difference is a clean single polygon.
  inner_w := ST_Transform(gis_infrastructure.fn_sector_wedge(p_site, p_azimuth_deg, p_beamwidth_deg + 0.01, p_inner_m, 48), 26917);
  RETURN ST_Transform(ST_Multi(ST_CollectionExtract(ST_Difference(outer_w, inner_w), 3)), 4326);
END $$;

-- =============================================================================
-- gis_infrastructure
-- =============================================================================
CREATE TABLE gis_infrastructure.cell_towers (
  tower_id      varchar(64) PRIMARY KEY,
  site_id       varchar(48),
  carrier       varchar(64),
  technology    varchar(12),
  frequency_mhz double precision,
  azimuth_deg   double precision NOT NULL CHECK (azimuth_deg >= 0 AND azimuth_deg < 360),
  beamwidth_deg double precision NOT NULL CHECK (beamwidth_deg > 0 AND beamwidth_deg <= 360),
  max_radius_m  double precision NOT NULL DEFAULT 5000 CHECK (max_radius_m > 0),
  source        varchar(24) NOT NULL,                 -- ISED_SMS | FIXTURE
  place_code    varchar(8),                           -- nearest corridor municipality (set at ingest)
  site_geom     geometry(Point, 4326) NOT NULL,
  sector_geom   geometry(Polygon, 4326)
);

CREATE OR REPLACE FUNCTION gis_infrastructure.tg_cell_sector() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  NEW.sector_geom := gis_infrastructure.fn_sector_wedge(NEW.site_geom, NEW.azimuth_deg, NEW.beamwidth_deg, NEW.max_radius_m);
  RETURN NEW;
END $$;
CREATE TRIGGER trg_cell_sector BEFORE INSERT OR UPDATE OF site_geom, azimuth_deg, beamwidth_deg, max_radius_m
  ON gis_infrastructure.cell_towers FOR EACH ROW EXECUTE FUNCTION gis_infrastructure.tg_cell_sector();

CREATE INDEX idx_sector_geom ON gis_infrastructure.cell_towers USING GIST (sector_geom);
CREATE INDEX idx_site_geom   ON gis_infrastructure.cell_towers USING GIST (site_geom);

CREATE TABLE gis_infrastructure.road_network (
  road_id    serial PRIMARY KEY,
  road_name  varchar(128),
  highway_num varchar(16),
  source     varchar(24) NOT NULL,                    -- ORN | FIXTURE
  geom       geometry(MultiLineString, 4326) NOT NULL
);
CREATE INDEX idx_road_geom ON gis_infrastructure.road_network USING GIST (geom);
CREATE INDEX idx_road_hwy  ON gis_infrastructure.road_network (highway_num);

CREATE TABLE gis_infrastructure.alpr_gantries (
  gantry_id    varchar(32) PRIMARY KEY,
  highway_exit varchar(96),
  highway_num  varchar(16),
  direction    varchar(2) NOT NULL CHECK (direction IN ('EB','WB','NB','SB')),
  chainage_m   double precision,                      -- distance along highway from its west/south end
  geom         geometry(Point, 4326) NOT NULL
);
CREATE INDEX idx_gantry_geom ON gis_infrastructure.alpr_gantries USING GIST (geom);

CREATE TABLE gis_infrastructure.corridor_places (
  place_code varchar(8) PRIMARY KEY,
  place_name varchar(64) NOT NULL,
  geom       geometry(Point, 4326) NOT NULL
);

-- =============================================================================
-- investigative_events
-- =============================================================================
CREATE TABLE investigative_events.cdr_pings (
  ping_id      uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  msisdn       varchar(16) NOT NULL,
  imei         varchar(15),
  event_type   varchar(8) NOT NULL DEFAULT 'DATA' CHECK (event_type IN ('VOICE','SMS','DATA')),
  ping_utc     timestamptz NOT NULL,
  tower_id     varchar(64) NOT NULL REFERENCES gis_infrastructure.cell_towers(tower_id),
  ta_inner_m   double precision CHECK (ta_inner_m >= 0),
  ta_outer_m   double precision,
  ta_ring_geom geometry(MultiPolygon, 4326),
  CONSTRAINT ck_ta CHECK (ta_outer_m IS NULL OR ta_outer_m > ta_inner_m)
);

CREATE OR REPLACE FUNCTION investigative_events.tg_ta_ring() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE t gis_infrastructure.cell_towers%ROWTYPE;
BEGIN
  IF NEW.ta_ring_geom IS NULL AND NEW.ta_outer_m IS NOT NULL THEN
    SELECT * INTO t FROM gis_infrastructure.cell_towers WHERE tower_id = NEW.tower_id;
    NEW.ta_ring_geom := gis_infrastructure.fn_ta_ring(t.site_geom, t.azimuth_deg, t.beamwidth_deg,
                                                      NEW.ta_inner_m, NEW.ta_outer_m);
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER trg_ta_ring BEFORE INSERT OR UPDATE OF ta_inner_m, ta_outer_m, tower_id
  ON investigative_events.cdr_pings FOR EACH ROW EXECUTE FUNCTION investigative_events.tg_ta_ring();

CREATE INDEX idx_ta_ring_geom ON investigative_events.cdr_pings USING GIST (ta_ring_geom);
CREATE INDEX idx_ping_msisdn  ON investigative_events.cdr_pings (msisdn, ping_utc);
CREATE INDEX idx_ping_tower   ON investigative_events.cdr_pings (tower_id, ping_utc);
CREATE INDEX idx_ping_time    ON investigative_events.cdr_pings (ping_utc);

CREATE TABLE investigative_events.alpr_reads (
  read_id        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  plate_number   varchar(10) NOT NULL,
  gantry_id      varchar(32) NOT NULL REFERENCES gis_infrastructure.alpr_gantries(gantry_id),
  read_utc       timestamptz NOT NULL,
  confidence_pct double precision CHECK (confidence_pct BETWEEN 0 AND 100)
);
CREATE INDEX idx_alpr_plate  ON investigative_events.alpr_reads (plate_number, read_utc);
CREATE INDEX idx_alpr_gantry ON investigative_events.alpr_reads (gantry_id, read_utc);

CREATE TABLE investigative_events.occurrences (
  occ_id           varchar(40) PRIMARY KEY,
  offence_type     varchar(48) NOT NULL,
  premises_type    varchar(32),
  neighbourhood    varchar(64),
  source           varchar(24) NOT NULL,              -- TPS_OPEN_DATA | FIXTURE
  start_window_utc timestamptz NOT NULL,
  end_window_utc   timestamptz NOT NULL,
  window_hours     double precision GENERATED ALWAYS AS
                     (extract(epoch FROM (end_window_utc - start_window_utc)) / 3600.0) STORED,
  geom             geometry(Point, 4326) NOT NULL,
  CONSTRAINT ck_occ_window CHECK (end_window_utc >= start_window_utc)
);
CREATE INDEX idx_occ_geom ON investigative_events.occurrences USING GIST (geom);
CREATE INDEX idx_occ_time ON investigative_events.occurrences (start_window_utc, end_window_utc);

-- Read-only role for QGIS / the API.
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cw_reader') THEN
    CREATE ROLE cw_reader LOGIN PASSWORD 'cw_reader_dev_only';
  END IF;
END $$;
GRANT USAGE ON SCHEMA gis_infrastructure, investigative_events TO cw_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA gis_infrastructure, investigative_events TO cw_reader;
