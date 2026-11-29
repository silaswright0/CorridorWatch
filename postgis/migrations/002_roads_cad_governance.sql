-- =============================================================================
-- CorridorWatch migration 002
--   * gis_infrastructure.road_segments : every ORN road class + Mapbox Vector Tile function
--   * investigative_events.cad_events  : 911 CAD (computer-aided dispatch) events
--   * governance                       : Charter s. 8 warrant scoping for phone pings and plate reads,
--                                        analyst roles, hash-chained audit log
-- Public open data (ISED towers, ORN roads, TPS occurrences) is NOT scoped: it carries no
-- reasonable expectation of privacy. Phone pings (s. 487.016 transmission data / 487.017 tracking
-- data, tower dumps per R. v. Rogers Communications, 2016 ONSC 70) and historical plate reads
-- (modelled as needing a s. 492.1 tracking warrant) are visible only inside an authorization.
-- CAD events are the agency's own records: visible to analysts, but every access is audited.
-- Idempotent: safe to run on a fresh database (after 20_corridorwatch.sql) or an existing one.
-- =============================================================================

-- ------------------------------------------------------------- roads -------
CREATE TABLE IF NOT EXISTS gis_infrastructure.road_segments (
  seg_id         bigint PRIMARY KEY,                  -- ORN Composite OBJECTID
  street_name    text,
  road_class     varchar(32),
  route_number   varchar(16),
  speed_limit    smallint,
  lanes          smallint,
  municipality   varchar(96),
  jurisdiction   varchar(96),
  geom           geometry(MultiLineString, 4326) NOT NULL,
  geom_3857      geometry(MultiLineString, 3857) NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_roadseg_geom ON gis_infrastructure.road_segments USING GIST (geom);
CREATE INDEX IF NOT EXISTS idx_roadseg_geom3857 ON gis_infrastructure.road_segments USING GIST (geom_3857);
CREATE INDEX IF NOT EXISTS idx_roadseg_class ON gis_infrastructure.road_segments (road_class);

-- Self-hosted vector tiles (replaces the external raster basemap). Road classes thin out by zoom.
CREATE OR REPLACE FUNCTION gis_infrastructure.fn_roads_mvt(z integer, x integer, y integer)
RETURNS bytea LANGUAGE sql STABLE PARALLEL SAFE AS $$
  WITH b AS (SELECT ST_TileEnvelope(z, x, y) AS env),
  q AS (
    SELECT r.road_class, r.street_name, r.route_number, r.speed_limit,
           ST_AsMVTGeom(r.geom_3857, b.env, 4096, 64, true) AS geom
    FROM gis_infrastructure.road_segments r, b
    WHERE r.geom_3857 && b.env
      AND (z >= 12
           OR r.road_class IN ('Freeway', 'Expressway / Highway')
           OR (z >= 9 AND r.road_class IN ('Arterial', 'Ramp', 'Rapid Transit'))
           OR (z >= 11 AND r.road_class = 'Collector')))
  SELECT ST_AsMVT(q, 'roads', 4096, 'geom') FROM q WHERE q.geom IS NOT NULL
$$;

-- ---------------------------------------------------------------- CAD -------
CREATE TABLE IF NOT EXISTS investigative_events.cad_events (
  cad_id          varchar(32) PRIMARY KEY,
  event_type      varchar(48) NOT NULL,
  priority        smallint NOT NULL CHECK (priority BETWEEN 1 AND 5),   -- 1 = emergency
  received_utc    timestamptz NOT NULL,
  dispatched_utc  timestamptz,
  on_scene_utc    timestamptz,
  cleared_utc     timestamptz,
  disposition     varchar(48),
  municipality    varchar(64),
  location_text   text,
  reported_plate  varchar(10),                       -- partial / full plate from the caller, if any
  narrative       text,
  geom            geometry(Point, 4326) NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cad_geom ON investigative_events.cad_events USING GIST (geom);
CREATE INDEX IF NOT EXISTS idx_cad_time ON investigative_events.cad_events (received_utc);

-- Ground elevation from the NRCan MRDEM, sampled at each site (terrain verification).
ALTER TABLE gis_infrastructure.cell_towers ADD COLUMN IF NOT EXISTS ground_elev_m double precision;

-- ---------------------------------------------------------- governance -----
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cw_analyst')    THEN CREATE ROLE cw_analyst NOLOGIN;    END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cw_supervisor') THEN CREATE ROLE cw_supervisor NOLOGIN; END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cw_api') THEN
    CREATE ROLE cw_api LOGIN NOINHERIT PASSWORD 'cw_api_dev_only';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cw_briefing') THEN   -- QGIS briefing export (supervisor scope)
    CREATE ROLE cw_briefing LOGIN PASSWORD 'cw_briefing_dev_only';
  END IF;
END $$;
GRANT cw_analyst, cw_supervisor TO cw_api;
GRANT cw_supervisor TO cw_briefing;

CREATE SCHEMA IF NOT EXISTS governance;

CREATE OR REPLACE FUNCTION governance.current_analyst() RETURNS text
LANGUAGE sql STABLE AS $$ SELECT nullif(current_setting('app.analyst_id', true), '') $$;
CREATE OR REPLACE FUNCTION governance.is_supervisor() RETURNS boolean
LANGUAGE sql STABLE AS $$ SELECT pg_has_role(current_user, 'cw_supervisor', 'USAGE') $$;

CREATE TABLE IF NOT EXISTS governance.judicial_authorizations (
  warrant_id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  warrant_ref           varchar(40) NOT NULL,
  authorization_type    varchar(40) NOT NULL CHECK (authorization_type IN (
                          'PRODUCTION_ORDER_487.016',   -- transmission data (incl. tower dumps)
                          'PRODUCTION_ORDER_487.017',   -- tracking data
                          'TRACKING_WARRANT_492.1')),   -- historical plate reads (modelled)
  target_type           varchar(8) NOT NULL CHECK (target_type IN ('MSISDN', 'IMEI', 'PLATE', 'TOWER')),
  target_identifier     varchar(64) NOT NULL,
  valid_from            timestamptz NOT NULL,
  valid_to              timestamptz NOT NULL,
  authorized_analyst_id varchar(32) NOT NULL,
  issuing_court         varchar(64),
  issued_at             timestamptz,
  CONSTRAINT ck_cw_window CHECK (valid_to > valid_from)
);
CREATE INDEX IF NOT EXISTS idx_cw_ja ON governance.judicial_authorizations (target_identifier, authorized_analyst_id);
ALTER TABLE governance.judicial_authorizations ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS ja_sup ON governance.judicial_authorizations;
DROP POLICY IF EXISTS ja_own ON governance.judicial_authorizations;
CREATE POLICY ja_sup ON governance.judicial_authorizations FOR SELECT TO cw_supervisor USING (true);
CREATE POLICY ja_own ON governance.judicial_authorizations FOR SELECT TO cw_analyst
  USING (authorized_analyst_id = governance.current_analyst());

CREATE OR REPLACE FUNCTION governance.warrant_for(p_ids text[], p_ts timestamptz) RETURNS uuid
LANGUAGE sql STABLE AS $$
  SELECT ja.warrant_id FROM governance.judicial_authorizations ja
  WHERE ja.target_identifier = ANY (p_ids) AND p_ts >= ja.valid_from AND p_ts < ja.valid_to
    AND ja.authorized_analyst_id = governance.current_analyst()
  ORDER BY ja.valid_from LIMIT 1
$$;

CREATE TABLE IF NOT EXISTS governance.audit_log (
  audit_id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  seq               bigserial UNIQUE,
  analyst_id        varchar(32) NOT NULL,
  action_type       varchar(48) NOT NULL,
  query_hash_sha256 char(64),
  payload           jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_at        timestamptz NOT NULL DEFAULT clock_timestamp(),
  prev_hash         char(64),
  row_hash          char(64)
);
CREATE OR REPLACE FUNCTION governance.tg_audit_chain() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE v_prev char(64);
BEGIN
  PERFORM pg_advisory_xact_lock(hashtext('cw.governance.audit_log.chain'));
  SELECT row_hash INTO v_prev FROM governance.audit_log ORDER BY seq DESC LIMIT 1;
  NEW.created_at := clock_timestamp();
  NEW.prev_hash  := coalesce(v_prev, repeat('0', 64));
  NEW.row_hash   := encode(sha256(convert_to(NEW.prev_hash || '|' || NEW.analyst_id || '|' || NEW.action_type || '|' ||
                    coalesce(NEW.query_hash_sha256, '') || '|' || NEW.payload::text || '|' ||
                    to_char(NEW.created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US'), 'UTF8')), 'hex');
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS trg_audit_chain ON governance.audit_log;
CREATE TRIGGER trg_audit_chain BEFORE INSERT ON governance.audit_log FOR EACH ROW EXECUTE FUNCTION governance.tg_audit_chain();
CREATE OR REPLACE FUNCTION governance.tg_audit_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'governance.audit_log is append-only: % blocked', TG_OP; END $$;
DROP TRIGGER IF EXISTS trg_audit_no_update ON governance.audit_log;
DROP TRIGGER IF EXISTS trg_audit_no_truncate ON governance.audit_log;
CREATE TRIGGER trg_audit_no_update BEFORE UPDATE OR DELETE ON governance.audit_log FOR EACH ROW EXECUTE FUNCTION governance.tg_audit_immutable();
CREATE TRIGGER trg_audit_no_truncate BEFORE TRUNCATE ON governance.audit_log FOR EACH STATEMENT EXECUTE FUNCTION governance.tg_audit_immutable();

CREATE OR REPLACE FUNCTION governance.verify_audit_chain() RETURNS TABLE (seq bigint, audit_id uuid, problem text)
LANGUAGE sql STABLE AS $$
  WITH o AS (SELECT a.*, lag(a.row_hash) OVER (ORDER BY a.seq) AS expected_prev FROM governance.audit_log a)
  SELECT o.seq, o.audit_id, CASE WHEN o.prev_hash <> coalesce(o.expected_prev, repeat('0', 64)) THEN 'BROKEN_LINK' ELSE 'HASH_MISMATCH' END
  FROM o WHERE o.prev_hash <> coalesce(o.expected_prev, repeat('0', 64))
     OR o.row_hash <> encode(sha256(convert_to(o.prev_hash || '|' || o.analyst_id || '|' || o.action_type || '|' ||
          coalesce(o.query_hash_sha256, '') || '|' || o.payload::text || '|' ||
          to_char(o.created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US'), 'UTF8')), 'hex')
$$;

CREATE OR REPLACE FUNCTION governance.log_action(p_action text, p_query text, p_payload jsonb DEFAULT '{}'::jsonb)
RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER SET search_path = governance, pg_catalog AS $$
DECLARE v uuid;
BEGIN
  INSERT INTO governance.audit_log (analyst_id, action_type, query_hash_sha256, payload)
  VALUES (coalesce(governance.current_analyst(), session_user::text), p_action,
          CASE WHEN p_query IS NULL THEN NULL ELSE encode(sha256(convert_to(p_query, 'UTF8')), 'hex') END,
          coalesce(p_payload, '{}'::jsonb) || jsonb_build_object('db_role', current_user::text))
  RETURNING audit_id INTO v;
  RETURN v;
END $$;

-- -------------------------------------------------- row-level security -----
ALTER TABLE investigative_events.cdr_pings ENABLE ROW LEVEL SECURITY;
ALTER TABLE investigative_events.alpr_reads ENABLE ROW LEVEL SECURITY;
ALTER TABLE investigative_events.cad_events ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS pings_sup ON investigative_events.cdr_pings;
DROP POLICY IF EXISTS pings_scope ON investigative_events.cdr_pings;
DROP POLICY IF EXISTS alpr_sup ON investigative_events.alpr_reads;
DROP POLICY IF EXISTS alpr_scope ON investigative_events.alpr_reads;
DROP POLICY IF EXISTS cad_read ON investigative_events.cad_events;
CREATE POLICY pings_sup ON investigative_events.cdr_pings FOR SELECT TO cw_supervisor USING (true);
-- A ping is in scope if its MSISDN or IMEI is a target, or its tower is covered by a tower-dump order.
CREATE POLICY pings_scope ON investigative_events.cdr_pings FOR SELECT TO cw_analyst
  USING (governance.warrant_for(ARRAY[msisdn, imei, tower_id]::text[], ping_utc) IS NOT NULL);
CREATE POLICY alpr_sup ON investigative_events.alpr_reads FOR SELECT TO cw_supervisor USING (true);
CREATE POLICY alpr_scope ON investigative_events.alpr_reads FOR SELECT TO cw_analyst
  USING (governance.warrant_for(ARRAY[plate_number]::text[], read_utc) IS NOT NULL);
CREATE POLICY cad_read ON investigative_events.cad_events FOR SELECT TO cw_analyst, cw_supervisor USING (true);

-- --------------------------------------------------------------- grants -----
GRANT USAGE ON SCHEMA gis_infrastructure, investigative_events, governance TO cw_analyst, cw_supervisor, cw_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA gis_infrastructure, investigative_events TO cw_analyst, cw_supervisor;
GRANT SELECT ON governance.judicial_authorizations TO cw_analyst, cw_supervisor;
GRANT SELECT ON governance.audit_log TO cw_supervisor;
REVOKE ALL ON FUNCTION governance.log_action(text, text, jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION governance.log_action(text, text, jsonb) TO cw_analyst, cw_supervisor;
GRANT EXECUTE ON FUNCTION governance.verify_audit_chain() TO cw_supervisor;
-- cw_reader (QGIS / public layers) keeps SELECT on public tables only.
REVOKE SELECT ON investigative_events.cdr_pings, investigative_events.alpr_reads, investigative_events.cad_events FROM cw_reader;
GRANT SELECT ON gis_infrastructure.road_segments TO cw_reader;

INSERT INTO governance.audit_log (analyst_id, action_type, payload)
SELECT 'system', 'SCHEMA_MIGRATION', jsonb_build_object('migration', '002_roads_cad_governance')
WHERE NOT EXISTS (SELECT 1 FROM governance.audit_log WHERE payload->>'migration' = '002_roads_cad_governance');
