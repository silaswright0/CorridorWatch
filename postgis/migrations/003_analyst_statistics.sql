-- =============================================================================
-- CorridorWatch migration 003: crime-analyst statistics, geocoding and traffic.
--   * occurrences             : + division, offence detail, neighbourhood id, local date / hour (TPS MCI)
--   * occurrence_history      : longer TPS MCI history (weekly forecasts); public open data
--   * neighbourhoods          : City of Toronto 158 social-planning neighbourhoods (boundaries)
--   * census_2021_profile     : Census 2021 neighbourhood profile, long format (hood, characteristic, value)
--   * road_segments           : + ORN house-number ranges and street-name parts (interpolation geocoder)
--   * traffic_collisions      : TPS Traffic Collisions open data
--   * ksi_persons             : TPS Killed or Seriously Injured (person-level) open data
-- All of it is public open data: readable by cw_reader and the analyst roles. CAD stays scoped/audited.
-- Idempotent: safe on a fresh database (after 002) or an existing one.
-- =============================================================================

-- --------------------------------------------------------- occurrences ------
ALTER TABLE investigative_events.occurrences ADD COLUMN IF NOT EXISTS division        varchar(8);
ALTER TABLE investigative_events.occurrences ADD COLUMN IF NOT EXISTS offence_detail  varchar(64);
ALTER TABLE investigative_events.occurrences ADD COLUMN IF NOT EXISTS hood_158        smallint;
ALTER TABLE investigative_events.occurrences ADD COLUMN IF NOT EXISTS occ_local_date  date;
ALTER TABLE investigative_events.occurrences ADD COLUMN IF NOT EXISTS occ_local_hour  smallint;
CREATE INDEX IF NOT EXISTS idx_occ_division ON investigative_events.occurrences (division);
CREATE INDEX IF NOT EXISTS idx_occ_hood ON investigative_events.occurrences (hood_158);

-- Longer MCI history (any CSI category) for the weekly forecasts. Coordinates may be missing.
CREATE TABLE IF NOT EXISTS investigative_events.occurrence_history (
  occ_id          varchar(40) PRIMARY KEY,
  offence_type    varchar(48) NOT NULL,
  offence_detail  varchar(64),
  premises_type   varchar(32),
  division        varchar(8),
  hood_158        smallint,
  occ_local_date  date NOT NULL,
  occ_local_hour  smallint,
  report_local_date date,
  geom            geometry(Point, 4326)
);
CREATE INDEX IF NOT EXISTS idx_occhist_date ON investigative_events.occurrence_history (offence_type, occ_local_date);
CREATE INDEX IF NOT EXISTS idx_occhist_div ON investigative_events.occurrence_history (division, occ_local_date);

-- ----------------------------------------------------- neighbourhoods -------
CREATE TABLE IF NOT EXISTS gis_infrastructure.neighbourhoods (
  hood_id    smallint PRIMARY KEY,                    -- AREA_SHORT_CODE (1..174, 158 model)
  hood_name  text NOT NULL,
  area_km2   double precision,
  geom       geometry(MultiPolygon, 4326) NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hood_geom ON gis_infrastructure.neighbourhoods USING GIST (geom);

CREATE TABLE IF NOT EXISTS gis_infrastructure.census_2021_profile (
  hood_id         smallint NOT NULL,
  characteristic_row integer NOT NULL,                -- row order in the City's file (topic hierarchy)
  characteristic  text NOT NULL,
  value           double precision,
  PRIMARY KEY (hood_id, characteristic_row)
);

-- ------------------------------------------------- ORN address ranges -------
ALTER TABLE gis_infrastructure.road_segments ADD COLUMN IF NOT EXISTS dir_prefix   varchar(16);
ALTER TABLE gis_infrastructure.road_segments ADD COLUMN IF NOT EXISTS type_prefix  varchar(24);
ALTER TABLE gis_infrastructure.road_segments ADD COLUMN IF NOT EXISTS name_body    text;
ALTER TABLE gis_infrastructure.road_segments ADD COLUMN IF NOT EXISTS type_suffix  varchar(24);
ALTER TABLE gis_infrastructure.road_segments ADD COLUMN IF NOT EXISTS dir_suffix   varchar(16);
ALTER TABLE gis_infrastructure.road_segments ADD COLUMN IF NOT EXISTS l_first_hn   integer;
ALTER TABLE gis_infrastructure.road_segments ADD COLUMN IF NOT EXISTS l_last_hn    integer;
ALTER TABLE gis_infrastructure.road_segments ADD COLUMN IF NOT EXISTS l_hn_struct  varchar(16);
ALTER TABLE gis_infrastructure.road_segments ADD COLUMN IF NOT EXISTS l_municipality varchar(96);
ALTER TABLE gis_infrastructure.road_segments ADD COLUMN IF NOT EXISTS r_first_hn   integer;
ALTER TABLE gis_infrastructure.road_segments ADD COLUMN IF NOT EXISTS r_last_hn    integer;
ALTER TABLE gis_infrastructure.road_segments ADD COLUMN IF NOT EXISTS r_hn_struct  varchar(16);
ALTER TABLE gis_infrastructure.road_segments ADD COLUMN IF NOT EXISTS r_municipality varchar(96);
CREATE INDEX IF NOT EXISTS idx_roadseg_namebody ON gis_infrastructure.road_segments (lower(name_body))
  WHERE l_first_hn IS NOT NULL OR r_first_hn IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_roadseg_geom_addr ON gis_infrastructure.road_segments USING GIST (geom)
  WHERE l_first_hn IS NOT NULL OR r_first_hn IS NOT NULL;

-- --------------------------------------------------- traffic ----------------
CREATE TABLE IF NOT EXISTS investigative_events.traffic_collisions (
  event_id        varchar(40) PRIMARY KEY,
  occ_local_date  date NOT NULL,
  occ_local_hour  smallint,
  occ_dow         smallint,                           -- ISO 1 = Monday
  division        varchar(8),
  hood_158        smallint,
  fatalities      smallint NOT NULL DEFAULT 0,
  injury          boolean NOT NULL DEFAULT false,
  fail_to_remain  boolean NOT NULL DEFAULT false,
  property_damage boolean NOT NULL DEFAULT false,
  automobile      boolean, motorcycle boolean, passenger boolean, bicycle boolean, pedestrian boolean,
  geom            geometry(Point, 4326)
);
CREATE INDEX IF NOT EXISTS idx_coll_geom ON investigative_events.traffic_collisions USING GIST (geom);
CREATE INDEX IF NOT EXISTS idx_coll_date ON investigative_events.traffic_collisions (occ_local_date);

CREATE TABLE IF NOT EXISTS investigative_events.ksi_persons (
  object_id     integer PRIMARY KEY,
  accnum        varchar(24),
  occ_local_date date NOT NULL,
  occ_time      smallint,                             -- HHMM
  street1 text, street2 text, road_class varchar(48), district varchar(48),
  acclass       varchar(32),                          -- Fatal | Non-Fatal Injury | Property Damage O
  invtype       varchar(48),                          -- Driver | Pedestrian | Cyclist | Passenger ...
  invage        varchar(16),
  injury        varchar(16),                          -- Fatal | Major | Minor | Minimal | None
  impactype     varchar(48),
  light varchar(48), visibility varchar(48), rdsfcond varchar(48),
  speeding boolean, ag_driv boolean, redlight boolean, alcohol boolean,
  hood_158      smallint,
  division      varchar(8),
  geom          geometry(Point, 4326)
);
CREATE INDEX IF NOT EXISTS idx_ksi_geom ON investigative_events.ksi_persons USING GIST (geom);

-- ------------------------------------------------------ privileges ----------
GRANT SELECT ON investigative_events.occurrence_history, investigative_events.traffic_collisions,
               investigative_events.ksi_persons, gis_infrastructure.neighbourhoods,
               gis_infrastructure.census_2021_profile
  TO cw_reader, cw_analyst, cw_supervisor;

INSERT INTO governance.audit_log (analyst_id, action_type, payload)
SELECT 'system', 'SCHEMA_MIGRATION', jsonb_build_object('migration', '003_analyst_statistics')
WHERE NOT EXISTS (SELECT 1 FROM governance.audit_log WHERE action_type = 'SCHEMA_MIGRATION'
                  AND payload->>'migration' = '003_analyst_statistics');
