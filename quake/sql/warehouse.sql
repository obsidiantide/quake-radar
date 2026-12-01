-- Schema of the warehouse: a real DuckDB database file (warehouse.duckdb) built from the lake.
-- Placeholders {ALERT_NEAR_KM}, {ALERT_NEAR_MAG}, {ALERT_REGION_MAG} come from config.py.

CREATE SCHEMA raw;     -- catalog of every raw file the pipeline ever stored (provenance)
CREATE SCHEMA stage;   -- typed, deduplicated rows per source
CREATE SCHEMA final;   -- one row per earthquake: what the website reads
CREATE SCHEMA ops;     -- run history and quality-check results

CREATE TABLE raw.files (
    path        VARCHAR PRIMARY KEY,
    source      VARCHAR NOT NULL,
    run_id      VARCHAR,
    fetched_at  TIMESTAMP,
    bytes       BIGINT,
    sha256      VARCHAR,
    params      VARCHAR            -- request parameters as JSON text
);

CREATE TABLE stage.cities (
    geonameid     BIGINT PRIMARY KEY,
    name          VARCHAR NOT NULL,
    lat           DOUBLE NOT NULL,
    lon           DOUBLE NOT NULL,
    country_code  VARCHAR,
    population    BIGINT
);

CREATE TABLE stage.usgs_events (
    source           VARCHAR,
    source_event_id  VARCHAR PRIMARY KEY,
    event_time       TIMESTAMP NOT NULL,
    updated_at       TIMESTAMP,
    lat              DOUBLE NOT NULL,
    lon              DOUBLE NOT NULL,
    depth_km         DOUBLE,
    mag              DOUBLE,
    mag_type         VARCHAR,
    place            VARCHAR,
    event_type       VARCHAR,
    status           VARCHAR,
    raw_file         VARCHAR,
    loaded_at        TIMESTAMP
);

CREATE TABLE stage.emsc_events (
    source           VARCHAR,
    source_event_id  VARCHAR PRIMARY KEY,
    event_time       TIMESTAMP NOT NULL,
    updated_at       TIMESTAMP,
    lat              DOUBLE NOT NULL,
    lon              DOUBLE NOT NULL,
    depth_km         DOUBLE,
    mag              DOUBLE,
    mag_type         VARCHAR,
    place            VARCHAR,
    event_type       VARCHAR,
    status           VARCHAR,
    raw_file         VARCHAR,
    loaded_at        TIMESTAMP
);

CREATE TABLE final.events (
    event_id          VARCHAR PRIMARY KEY,
    event_time        TIMESTAMP NOT NULL,
    lat               DOUBLE NOT NULL,
    lon               DOUBLE NOT NULL,
    depth_km          DOUBLE,
    mag               DOUBLE NOT NULL,
    mag_type          VARCHAR,
    place             VARCHAR,
    event_type        VARCHAR,
    preferred_source  VARCHAR,
    sources           VARCHAR,     -- emsc | usgs | emsc+usgs
    emsc_id           VARCHAR,
    usgs_id           VARCHAR,
    mag_emsc          DOUBLE,
    mag_usgs          DOUBLE,
    updated_at        TIMESTAMP,
    nearest_city      VARCHAR,
    country_code      VARCHAR,
    nearest_city_km   DOUBLE,
    dist_home_km      DOUBLE
);

CREATE TABLE ops.runs (
    run_id       VARCHAR PRIMARY KEY,
    mode         VARCHAR,
    started_at   TIMESTAMP,
    finished_at  TIMESTAMP,
    duration_s   DOUBLE,
    status       VARCHAR,          -- success | partial | failed
    rows_usgs    BIGINT,
    rows_emsc    BIGINT,
    bytes_raw    BIGINT,
    final_rows   BIGINT,
    error        VARCHAR
);

CREATE TABLE ops.task_runs (
    run_id      VARCHAR NOT NULL,
    task        VARCHAR NOT NULL,
    status      VARCHAR,
    duration_s  DOUBLE,
    error       VARCHAR,
    PRIMARY KEY (run_id, task)
);

CREATE TABLE ops.checks (
    run_id        VARCHAR NOT NULL,
    name          VARCHAR NOT NULL,
    passed        BOOLEAN,
    failing_rows  BIGINT,
    detail        VARCHAR,
    PRIMARY KEY (run_id, name)
);

CREATE TABLE ops.build_info (
    built_at  TIMESTAMP,
    note      VARCHAR
);

-- ------------------------------------------------------------------ views

-- the same rule the website uses for the "Тревоги" page
CREATE VIEW final.alerts AS
SELECT event_id, event_time, mag, place, nearest_city, dist_home_km,
       CASE WHEN dist_home_km <= {ALERT_NEAR_KM} AND mag >= {ALERT_NEAR_MAG} THEN 'near' ELSE 'strong' END AS reason
FROM final.events
WHERE event_type = 'earthquake'
  AND ((dist_home_km <= {ALERT_NEAR_KM} AND mag >= {ALERT_NEAR_MAG}) OR mag >= {ALERT_REGION_MAG})
ORDER BY event_time DESC;

CREATE VIEW final.daily AS
SELECT CAST(event_time AS DATE) AS day,
       count(*)                                       AS events,
       max(mag)                                       AS max_mag,
       count(*) FILTER (WHERE sources = 'emsc+usgs')  AS matched
FROM final.events
WHERE event_type = 'earthquake'
GROUP BY 1
ORDER BY 1;

-- events seen by both agencies, with the disagreement between them
CREATE VIEW final.agency_comparison AS
SELECT event_id, event_time, place, mag_emsc, mag_usgs, round(mag_usgs - mag_emsc, 2) AS diff
FROM final.events
WHERE sources = 'emsc+usgs'
ORDER BY event_time DESC;

CREATE VIEW ops.latest_run AS
SELECT * FROM ops.runs ORDER BY started_at DESC LIMIT 1;
