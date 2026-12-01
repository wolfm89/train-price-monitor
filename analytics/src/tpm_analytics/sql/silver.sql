-- Bronze Parquet → silver Parquet.
--
-- The placeholders are substituted by tpm_analytics.silver.build before execution:
--   {{BRONZE_SOURCE}}  table expression over the bronze glob (adds missing v2 columns as NULL)
--   {{STATIONS_PATH}}  station dimension JSON
--   {{TARGET}}         output directory for this build
--   {{QUARANTINE_PREDICATE}}  post-fix rows with an impossible planned duration
--
-- The transform drops duplicate observations and quarantines impossible-duration rows after the
-- observation-era cutoff. The column contract is documented in analytics/README.md and asserted by
-- tpm_analytics.silver.quality. The predicate is shared with the gate and the build accounting.
--
-- All calendar attributes (date, weekday, hour, timetable period, partition) are Berlin wall time.
-- The DB timetable runs on local time, and a 00:30 CET departure is 23:30 UTC on the previous day,
-- so deriving them from the UTC timestamp would put night trains in the wrong day, week and month.

COPY (
    -- NOT MATERIALIZED on purpose: DuckDB 2.0 materialises a CTE that is referenced more than
    -- once, and materialising bronze or normalised would spill the whole corpus to disk. Inlining
    -- trades that for multiple column-pruned scans of bronze (four READ_PARQUET nodes).
    WITH bronze AS NOT MATERIALIZED (
        SELECT * FROM {{BRONZE_SOURCE}}
    ),

    -- A malformed itinerary is dropped rather than failing the whole build. The cutoff is the
    -- observation-era boundary (the earlier poller fix), not this guard; pre-cutoff history is
    -- kept because it predates the duration guarantee.
    eligible AS NOT MATERIALIZED (
        SELECT * FROM bronze
        WHERE NOT COALESCE({{QUARANTINE_PREDICATE}}, FALSE)
    ),

    stations AS (
        SELECT
            station.eva::VARCHAR AS eva,
            station.lat::DOUBLE AS lat,
            station.lon::DOUBLE AS lon,
            station.state::VARCHAR AS state,
            station.category::INTEGER AS category
        FROM (SELECT unnest(stations) AS station FROM read_json_auto('{{STATIONS_PATH}}'))
    ),

    normalised AS NOT MATERIALIZED (
        SELECT
            b.* EXCLUDE (schema_version, train_numbers, source_profile, query_mode),
            COALESCE(b.schema_version, 1) AS schema_version,
            -- v1 files predate these columns; the compactor fills the same values for v1 rows.
            COALESCE(NULLIF(b.train_numbers, ''), b.train_number) AS train_numbers,
            COALESCE(NULLIF(b.source_profile, ''), 'dbweb') AS source_profile,
            COALESCE(NULLIF(b.query_mode, ''), 'bestprice') AS query_mode,
            timezone('Europe/Berlin', b.departure_planned AT TIME ZONE 'UTC') AS departure_local
        FROM eligible b
    ),

    -- Deduplicate only keys that actually repeat. A global window over all ~109M rows spills
    -- more than 9 GB and does not fit the Lambda /tmp; `build.py` precomputes `dedupe_keys` one
    -- observed month at a time so the repeating-hash set stays tiny (<1 MB) without a corpus-wide
    -- hash table. Partitioning the small duplicate subset by the exact `DEDUPE_KEY` columns means
    -- a 64-bit hash collision never drops a unique row, and `build.py` independently checks the
    -- removed count against exact duplicates.
    dedupe_keys AS (
        {{DEDUPE_KEYS_SOURCE}}
    ),

    -- The compactor de-duplicates by this key, but a day that was compacted twice, or whose
    -- batch files outlived the daily file, can still contain repeats. Keep every row whose key
    -- is unique, and use a small window to pick the first observation for duplicate keys.
    normalised_unique AS (
        SELECT n.*
        FROM normalised n
        ANTI JOIN dedupe_keys d ON hash({{DEDUPE_KEY}}) = d.key_hash
    ),

    normalised_duplicates AS (
        SELECT n.*
        FROM normalised n
        SEMI JOIN dedupe_keys d ON hash({{DEDUPE_KEY}}) = d.key_hash
        QUALIFY row_number() OVER (
            PARTITION BY {{DEDUPE_KEY}}
            ORDER BY observed_at, departure_planned, arrival_planned, duration_minutes,
                load_factor, fare_lowest_eur, transfers, train_type, train_number,
                origin_name, dest_name, days_to_departure, load_factor_ordinal,
                source_profile, query_mode, schema_version
        ) = 1
    ),

    deduplicated AS (
        SELECT * FROM normalised_unique
        UNION ALL
        SELECT * FROM normalised_duplicates
    ),

    -- Scrapes are keyed by route and the scraper's local departure day; every row of that pair
    -- shares the count. Bucketing by the UTC date would mix two target days around midnight.
    -- Reads bronze directly: a quarantined row still records that the poller observed the
    -- route-day, so it stays in the density count. `normalised` is NOT MATERIALIZED and inlined
    -- where used.
    route_day_density AS (
        SELECT
            route_id,
            CAST(timezone('Europe/Berlin', departure_planned AT TIME ZONE 'UTC') AS DATE) AS departure_date,
            COUNT(DISTINCT observed_at) AS scrapes_per_route_day_final
        FROM bronze
        GROUP BY route_id, departure_date
    ),

    enriched AS (
        SELECT
            n.*,
            -- v1 counted legs, footways included. Even values are exactly 2x the changes; odd
            -- values (370 rows in the historical corpus) do not identify the change count, so the
            -- derived column is NULL rather than half a guess.
            CAST(
                CASE
                    WHEN n.schema_version = 1 AND n.transfers % 2 = 0 THEN n.transfers // 2
                    WHEN n.schema_version = 1 THEN NULL
                    ELSE n.transfers
                END
                AS INTEGER
            ) AS transfers_actual,
            COALESCE(
                n.load_factor_ordinal,
                CASE n.load_factor
                    WHEN 'low' THEN 1
                    WHEN 'low-to-medium' THEN 1
                    WHEN 'high' THEN 2
                    WHEN 'very-high' THEN 3
                    WHEN 'exceptionally-high' THEN 4
                END
            ) AS load_factor_ordinal_filled,
            CAST(n.departure_local AS DATE) AS departure_date,
            CAST(EXTRACT(isodow FROM n.departure_local) AS INTEGER) - 1 AS departure_weekday,
            CAST(EXTRACT(hour FROM n.departure_local) AS INTEGER) AS departure_hour_local,
            CAST(EXTRACT(week FROM n.departure_local) AS INTEGER) AS departure_iso_week,
            CAST(EXTRACT(isoyear FROM n.departure_local) AS INTEGER) AS departure_iso_year,
            o.lat AS origin_lat,
            o.lon AS origin_lon,
            o.state AS origin_state,
            o.category AS origin_station_category,
            d.lat AS dest_lat,
            d.lon AS dest_lon,
            d.state AS dest_state,
            d.category AS dest_station_category
        FROM deduplicated n
        LEFT JOIN stations o ON o.eva = n.origin_eva
        LEFT JOIN stations d ON d.eva = n.dest_eva
    )

    SELECT
        CAST(observed_at AS TIMESTAMP_MS) AS observed_at,
        service_class,
        enriched.route_id,
        origin_eva,
        origin_name,
        dest_eva,
        dest_name,
        CAST(departure_planned AS TIMESTAMP_MS) AS departure_planned,
        CAST(arrival_planned AS TIMESTAMP_MS) AS arrival_planned,
        train_type,
        train_number,
        train_numbers,
        transfers AS transfers_raw,
        duration_minutes,
        days_to_departure,
        fare_lowest_eur,
        load_factor,
        load_factor_ordinal_filled AS load_factor_ordinal,
        journey_id,
        schema_version,
        source_profile,
        query_mode,
        transfers_actual,
        enriched.departure_date,
        departure_weekday,
        departure_hour_local,
        departure_iso_week,
        departure_iso_year,
        departure_weekday >= 5 AS is_weekend,
        2 * 6371.0088 * asin(
            sqrt(
                pow(sin(radians(dest_lat - origin_lat) / 2), 2)
                + cos(radians(origin_lat))
                  * cos(radians(dest_lat))
                  * pow(sin(radians(dest_lon - origin_lon) / 2), 2)
            )
        ) AS distance_km,
        origin_state,
        dest_state,
        origin_station_category,
        dest_station_category,
        CASE
            WHEN departure_local < TIMESTAMP '{{TIMETABLE_BOUNDARY}} 00:00:00' THEN '{{TIMETABLE_PREVIOUS}}'
            ELSE '{{TIMETABLE_CURRENT}}'
        END AS timetable_period,
        CASE
            WHEN observed_at < TIMESTAMP '{{DENSE_ERA_CUTOFF}}' THEN 'dense'
            WHEN observed_at < TIMESTAMP '{{OBSERVATION_ERA_CUTOFF}}' THEN 'sparse'
            ELSE 'post-fix'
        END AS observation_era,
        density.scrapes_per_route_day_final,
        CAST(EXTRACT(year FROM enriched.departure_date) AS INTEGER) AS departure_year,
        CAST(EXTRACT(month FROM enriched.departure_date) AS INTEGER) AS departure_month
    FROM enriched
    LEFT JOIN route_day_density density
        ON density.route_id = enriched.route_id
       AND density.departure_date = enriched.departure_date
) TO '{{TARGET}}' (
    FORMAT parquet,
    PARTITION_BY (departure_year, departure_month),
    COMPRESSION zstd,
    -- DuckDB 2.0: rows written per file, so the build does not have to re-read its own output
    -- just to count it. The quality gate still reads from disk independently.
    RETURN_STATS
);
