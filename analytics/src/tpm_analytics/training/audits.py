"""Profile-only audits for the journey-identity change.

These queries answer the review questions that do not belong in the model matrix: route-day scrape
cadence, duplicate keys in one scrape, and how the v1 chains compare with the v2 ``journey_id``
sequence in the overlap. All of them are descriptive; none feeds a feature or a label.
"""

from typing import Any

import duckdb

from tpm_analytics.training.chains import build_chain_map
from tpm_analytics.training.features import CATEGORICAL, feature_spec
from tpm_analytics.training.identity import LINK_TOLERANCE_SECONDS, SAME_SCRAPE_ORDER, series_key_sql


def duplicate_audit(connection: duckdb.DuckDBPyConnection) -> dict[str, Any]:
    """Count same-scrape rows and the cross-sections that lose their 3-peer status after dedup."""
    row = connection.execute(
        """
        WITH pairs AS (
            SELECT series_key, observed_at, count(*) AS rows
            FROM base_sampled
            GROUP BY series_key, observed_at
        ),
        duplicates AS (
            SELECT count(*) AS groups, coalesce(sum(rows), 0) AS rows
            FROM pairs
            WHERE rows > 1
        ),
        pre_cross AS (
            SELECT route_id, departure_date, service_class, observed_at, count(*) AS peers
            FROM base_sampled
            GROUP BY route_id, departure_date, service_class, observed_at
        ),
        post_cross AS (
            SELECT route_id, departure_date, service_class, observed_at, count(*) AS peers
            FROM dedup_candidates
            WHERE dedup_rank = 1
            GROUP BY route_id, departure_date, service_class, observed_at
        )
        SELECT
            (SELECT sum(rows) FROM pairs),
            duplicates.groups,
            duplicates.rows,
            (SELECT count(*) FROM pre_cross WHERE peers >= 3) AS pre_ge3,
            (SELECT count(*) FROM post_cross WHERE peers >= 3) AS post_ge3,
            (
                SELECT count(*)
                FROM pre_cross p
                LEFT JOIN post_cross q USING (route_id, departure_date, service_class, observed_at)
                WHERE p.peers >= 3 AND coalesce(q.peers, 0) < 3
            ) AS dependent
        FROM duplicates
        """
    ).fetchone()
    if row is None:
        return {
            "rows": 0,
            "duplicate_groups": 0,
            "duplicate_rows": 0,
            "extra_duplicate_rows": 0,
            "duplicate_share": 0.0,
            "extra_duplicate_share": 0.0,
            "cross_sections_ge3": 0,
            "cross_sections_ge3_after_dedup": 0,
            "dependent_cross_sections": 0,
        }
    rows = int(row[0])
    duplicate_groups = int(row[1])
    duplicate_rows = int(row[2])
    extra_duplicate_rows = max(0, duplicate_rows - duplicate_groups)
    return {
        "rows": rows,
        "duplicate_groups": duplicate_groups,
        "duplicate_rows": duplicate_rows,
        "extra_duplicate_rows": extra_duplicate_rows,
        "duplicate_share": duplicate_rows / rows if rows else 0.0,
        "extra_duplicate_share": extra_duplicate_rows / rows if rows else 0.0,
        "cross_sections_ge3": int(row[3]),
        "cross_sections_ge3_after_dedup": int(row[4]),
        "dependent_cross_sections": int(row[5]),
    }


def scrape_gap_audit(connection: duckdb.DuckDBPyConnection) -> list[dict[str, Any]]:
    """Median route-day scrape gap and the share without a scrape within 24 h (A3)."""
    rows = connection.execute(
        """
        WITH ordered AS (
            SELECT
                observation_era,
                observed_at,
                departure_date,
                lead(observed_at) OVER (
                    PARTITION BY route_id, departure_date ORDER BY observed_at
                ) AS next_observed_at
            FROM scrape_grid_all
        ),
        banded AS (
            SELECT
                observation_era AS era,
                CASE
                    WHEN date_diff('second', observed_at, departure_date + INTERVAL 12 HOUR) / 3600.0 < 168
                        THEN '<7d'
                    WHEN date_diff('second', observed_at, departure_date + INTERVAL 12 HOUR) / 3600.0 <= 720
                        THEN '7-30d'
                    ELSE '>30d'
                END AS band,
                date_diff('second', observed_at, next_observed_at) / 3600.0 AS gap_h
            FROM ordered
        )
        SELECT
            era,
            band,
            count(*) AS scrapes,
            median(gap_h) AS median_gap_h,
            avg(CASE WHEN gap_h IS NULL OR gap_h > 24 THEN 1.0 ELSE 0.0 END) AS without_24h_share
        FROM banded
        GROUP BY era, band
        ORDER BY era, CASE band WHEN '<7d' THEN 0 WHEN '7-30d' THEN 1 ELSE 2 END
        """
    ).fetchall()
    return [
        {
            "era": str(row[0]),
            "band": str(row[1]),
            "scrapes": int(row[2]),
            "median_gap_h": None if row[3] is None else float(row[3]),
            "without_24h_share": None if row[4] is None else float(row[4]),
        }
        for row in rows
    ]


def _overlap_bounds(connection: duckdb.DuckDBPyConnection, source_sql: str) -> tuple[str, str] | None:
    """Return the departure window where v1 and v2 can both have observations."""
    rows = connection.execute(
        f"""
        WITH v1 AS (
            SELECT min(departure_date) AS first_day, max(departure_date) AS last_day
            FROM {source_sql}
            WHERE schema_version = 1
              AND fare_lowest_eur IS NOT NULL
              AND observed_at < departure_planned
        ),
        v2 AS (
            SELECT min(departure_date) AS first_day, max(departure_date) AS last_day
            FROM {source_sql}
            WHERE schema_version = 2
              AND journey_id IS NOT NULL
              AND fare_lowest_eur IS NOT NULL
              AND observed_at < departure_planned
        )
        SELECT greatest(v1.first_day, v2.first_day), least(v1.last_day, v2.last_day)
        FROM v1, v2
        WHERE v1.first_day IS NOT NULL AND v2.first_day IS NOT NULL
        """
    ).fetchall()
    if not rows or rows[0][0] is None or rows[0][1] is None or rows[0][0] > rows[0][1]:
        return None
    return str(rows[0][0]), str(rows[0][1])


def v2_chain_audit(
    connection: duckdb.DuckDBPyConnection,
    source_sql: str,
    *,
    strict: bool = False,
) -> dict[str, Any] | None:
    """Compare v1 chains with v2 ``journey_id`` sequences on the true overlap cohort.

    The v2 id is **per-offer**: it re-issues when the offer changes and does not distinguish
    service class, so the comparison is per ``(journey_id, service_class)``. This is a **handover
    diagnostic**, not a link-precision check: v1 and v2 never share a scrape, so it cannot show
    whether a link is correct. Split and merge rates are within-scrape multiplicity and itinerary
    granularity, not identity precision. The v2-internal chain 2x2 is in
    :func:`v2_identity_audit`.
    """
    bounds = _overlap_bounds(connection, source_sql)
    if bounds is None:
        return None
    start, end = bounds
    connection.execute(
        f"""
        CREATE OR REPLACE TEMP TABLE v2audit_base AS
        SELECT
            observed_at,
            route_id,
            train_number,
            service_class,
            departure_planned,
            arrival_planned,
            departure_date,
            transfers_actual,
            observation_era,
            fare_lowest_eur AS price_eur,
            load_factor_ordinal,
            {series_key_sql()} AS series_key
        FROM {source_sql}
        WHERE schema_version = 1
          AND fare_lowest_eur IS NOT NULL
          AND departure_date BETWEEN DATE '{start}' AND DATE '{end}'
          AND observed_at < departure_planned
        """
    )
    connection.execute(
        """
        CREATE OR REPLACE TEMP TABLE v2audit_grid AS
        SELECT DISTINCT route_id, departure_date, observed_at
        FROM v2audit_base
        """
    )
    chain_stats = build_chain_map(
        connection,
        base_view="v2audit_base",
        grid_view="v2audit_grid",
        prefix="v2audit",
        map_table="v2audit_map",
        strict=strict,
    )
    connection.execute(
        f"""
        CREATE OR REPLACE TEMP TABLE v2_journeys AS
        SELECT
            journey_id,
            service_class,
            route_id,
            train_number,
            departure_planned,
            departure_date,
            arrival_planned,
            transfers_actual,
            first_obs,
            {series_key_sql()} AS itinerary_key
        FROM (
            SELECT
                journey_id,
                service_class,
                route_id,
                train_number,
                departure_planned,
                departure_date,
                arrival_planned,
                transfers_actual,
                observed_at AS first_obs,
                row_number() OVER (
                    PARTITION BY journey_id, service_class ORDER BY observed_at
                ) AS rn
            FROM {source_sql}
            WHERE schema_version = 2
              AND journey_id IS NOT NULL
              AND fare_lowest_eur IS NOT NULL
              AND observed_at < departure_planned
              AND departure_date BETWEEN DATE '{start}' AND DATE '{end}'
        )
        WHERE rn = 1
        """
    )
    connection.execute(
        """
        CREATE OR REPLACE TEMP TABLE v2_candidates AS
        SELECT DISTINCT v.journey_id, v.service_class
        FROM v2_journeys v
        JOIN v2audit_series s
          ON s.route_id = v.route_id
         AND s.departure_date = v.departure_date
         AND s.service_class = v.service_class
         AND s.train_number IS NOT NULL
         AND v.train_number IS NOT NULL
         AND s.train_number = v.train_number
         AND s.last_obs < v.first_obs
        """
    )
    connection.execute(
        f"""
        CREATE OR REPLACE TEMP TABLE v2_matches AS
        SELECT DISTINCT
            v.journey_id,
            v.service_class,
            m.chain_id,
            v.arrival_planned,
            v.transfers_actual,
            v.itinerary_key
        FROM v2_journeys v
        JOIN v2audit_series s
          ON s.route_id = v.route_id
         AND s.departure_date = v.departure_date
         AND s.service_class = v.service_class
         AND s.train_number IS NOT NULL
         AND v.train_number IS NOT NULL
         AND s.train_number = v.train_number
         AND abs(date_diff('second', s.last_departure, v.departure_planned)) <= {LINK_TOLERANCE_SECONDS}
         AND s.last_obs < v.first_obs
        JOIN v2audit_map m USING (series_key)
        """
    )
    connection.execute(
        """
        CREATE OR REPLACE TEMP TABLE v2_chain_windows AS
        SELECT m.chain_id, min(s.first_obs) AS first_obs, max(s.last_obs) AS last_obs
        FROM v2audit_series s
        JOIN v2audit_map m USING (series_key)
        GROUP BY m.chain_id
        """
    )
    totals = connection.execute(
        """
        WITH split_parallel AS (
            SELECT count(*) AS journeys
            FROM (
                SELECT a.journey_id, a.service_class
                FROM v2_matches a
                JOIN v2_matches b
                  ON a.journey_id = b.journey_id
                 AND a.service_class = b.service_class
                 AND a.chain_id < b.chain_id
                JOIN v2_chain_windows wa ON wa.chain_id = a.chain_id
                JOIN v2_chain_windows wb ON wb.chain_id = b.chain_id
                WHERE wa.first_obs <= wb.last_obs AND wb.first_obs <= wa.last_obs
                GROUP BY a.journey_id, a.service_class
            )
        ),
        merged_detail AS (
            SELECT
                chain_id,
                count(DISTINCT journey_id || '|' || CAST(service_class AS VARCHAR)) AS journeys,
                count(DISTINCT itinerary_key) AS itineraries
            FROM v2_matches
            GROUP BY chain_id
            HAVING count(DISTINCT journey_id || '|' || CAST(service_class AS VARCHAR)) > 1
        )
        SELECT
            (SELECT count(*) FROM v2_journeys) AS journeys,
            (SELECT count(*) FROM v2_candidates) AS overlap_journeys,
            (SELECT count(*) FROM (SELECT DISTINCT journey_id, service_class FROM v2_matches)) AS matched,
            (
                SELECT count(*) FROM (
                    SELECT journey_id, service_class
                    FROM v2_matches
                    GROUP BY journey_id, service_class
                    HAVING count(DISTINCT chain_id) > 1
                )
            ) AS split_journeys,
            (SELECT journeys FROM split_parallel) AS parallel_split_journeys,
            (SELECT count(DISTINCT chain_id) FROM v2_matches) AS matched_series,
            (SELECT count(*) FROM merged_detail) AS merged_series,
            (SELECT count(*) FROM merged_detail WHERE itineraries = 1) AS same_itinerary_merges
        """
    ).fetchone()
    if totals is None:
        return None
    (
        journeys,
        overlap_journeys,
        matched,
        split_journeys,
        parallel_split_journeys,
        matched_series,
        merged_series,
        same_itinerary_merges,
    ) = (int(value) for value in totals)
    no_v1_counterpart = journeys - overlap_journeys
    unmatched_overlap = overlap_journeys - matched
    return {
        "departure_window": [start, end],
        "strict": strict,
        "v1_series": chain_stats.series,
        "v1_linked_chains": chain_stats.chains,
        "v1_identities": chain_stats.identities,
        "v2_journeys": journeys,
        "no_v1_counterpart": no_v1_counterpart,
        "no_v1_counterpart_share": 0.0 if journeys == 0 else no_v1_counterpart / journeys,
        "overlap_journeys": overlap_journeys,
        "matched_journeys": matched,
        "unmatched_overlap": unmatched_overlap,
        "unmatched_share": 0.0 if overlap_journeys == 0 else unmatched_overlap / overlap_journeys,
        "split_journeys": split_journeys,
        "parallel_split_journeys": parallel_split_journeys,
        "sequential_split_journeys": split_journeys - parallel_split_journeys,
        "split_rate": 0.0 if matched == 0 else split_journeys / matched,
        "matched_series": matched_series,
        "merged_series": merged_series,
        "same_itinerary_merges": same_itinerary_merges,
        "different_itinerary_merges": merged_series - same_itinerary_merges,
        "merge_rate": 0.0 if matched_series == 0 else merged_series / matched_series,
    }


def v2_identity_audit(connection: duckdb.DuckDBPyConnection, source_sql: str) -> dict[str, Any] | None:
    """Measure whether the v2 ``journey_id`` behaves as one stable journey.

    The v2 id is per-offer, not a journey id: it can rotate inside one itinerary. The unit is the
    v1-style itinerary key, not ``journey_id``. A window is one ``(itinerary, journey_id)`` pair;
    windows after the first start mid-stream. The v2-internal chain 2x2 compares the chain matcher
    with id continuations across a series change.
    """
    row = connection.execute(
        f"""
        WITH v2 AS (
            SELECT
                observed_at,
                departure_date,
                service_class,
                journey_id,
                train_number,
                departure_planned,
                arrival_planned,
                transfers_actual,
                fare_lowest_eur AS price_eur,
                load_factor_ordinal,
                {series_key_sql()} AS series_key
            FROM {source_sql}
            WHERE schema_version = 2
              AND journey_id IS NOT NULL
        ),
        v2c AS (
            SELECT * EXCLUDE (rn)
            FROM (
                SELECT
                    *,
                    row_number() OVER (
                        PARTITION BY series_key, observed_at
                        ORDER BY {SAME_SCRAPE_ORDER}, journey_id
                    ) AS rn
                FROM v2
            )
            WHERE rn = 1
        ),
        bounds AS (
            SELECT
                count(*) AS rows,
                count(DISTINCT journey_id) AS journeys,
                count(DISTINCT series_key) AS itineraries,
                min(observed_at) AS first_observed_at,
                max(observed_at) AS last_observed_at,
                min(departure_date) AS first_departure,
                max(departure_date) AS last_departure
            FROM v2
        ),
        id_windows AS (
            SELECT series_key, journey_id, count(*) AS observations
            FROM v2c
            GROUP BY 1, 2
        ),
        itineraries AS (
            SELECT
                series_key,
                count(*) AS ids,
                sum(observations) AS observations
            FROM id_windows
            GROUP BY 1
        ),
        id_classes AS (
            SELECT journey_id, count(DISTINCT service_class) AS classes
            FROM v2c
            GROUP BY 1
        ),
        id_classes_series AS (
            SELECT journey_id, service_class, count(DISTINCT series_key) AS itineraries
            FROM v2c
            GROUP BY 1, 2
        ),
        sequences AS (
            SELECT
                series_key,
                observed_at,
                journey_id,
                lag(journey_id) OVER (PARTITION BY series_key ORDER BY observed_at) AS previous_id
            FROM v2c
        ),
        switches AS (
            SELECT
                series_key,
                count(DISTINCT journey_id) AS ids,
                count(*) FILTER (
                    WHERE previous_id IS NOT NULL AND journey_id <> previous_id
                ) AS id_switches
            FROM sequences
            GROUP BY 1
        )
        SELECT
            bounds.rows,
            bounds.journeys,
            bounds.itineraries,
            (SELECT sum(ids) FROM itineraries),
            (SELECT sum(ids - 1) FROM itineraries),
            (SELECT sum(id_switches) FROM switches),
            (SELECT count(*) FROM switches WHERE id_switches > ids - 1),
            (SELECT count(*) FROM itineraries WHERE ids >= 2),
            (SELECT count(*) FROM itineraries WHERE ids >= 3),
            (SELECT count(*) FROM id_classes_series WHERE itineraries > 1),
            (SELECT count(*) FROM id_classes WHERE classes > 1),
            (SELECT count(*) FROM id_classes_series),
            (SELECT sum(observations) FROM itineraries),
            (SELECT count(*) FROM itineraries WHERE observations = 1),
            (SELECT sum(observations - 1) FROM itineraries),
            date_diff('day', bounds.first_observed_at, bounds.last_observed_at) + 1,
            bounds.first_departure,
            bounds.last_departure
        FROM bounds
        """
    ).fetchone()
    if row is None or int(row[0]) == 0:
        return None
    (
        rows,
        journeys,
        itineraries,
        id_windows,
        mid_stream,
        id_switches,
        recurring,
        multi_id,
        three_plus,
        id_multi_series,
        id_multi_class,
        id_class_pairs,
        canonical_rows,
        single_observation,
        transitions,
        days,
        first_dep,
        last_dep,
    ) = row
    null_ids_row = connection.execute(
        f"""
        SELECT count(*) FROM {source_sql}
        WHERE schema_version = 2 AND journey_id IS NULL
        """
    ).fetchone()
    null_ids = 0 if null_ids_row is None else int(null_ids_row[0])
    never_row = connection.execute(
        f"""
        WITH journey_prices AS (
            SELECT journey_id, max(CASE WHEN fare_lowest_eur IS NOT NULL THEN 1 ELSE 0 END) AS priced
            FROM {source_sql}
            WHERE schema_version = 2 AND journey_id IS NOT NULL
            GROUP BY 1
        )
        SELECT count(*) FILTER (WHERE priced = 0), count(*) FROM journey_prices
        """
    ).fetchone()
    never_priced, priced_journey_total = (0, 0) if never_row is None else (int(never_row[0]), int(never_row[1]))
    connection.execute(
        f"""
        CREATE OR REPLACE TEMP TABLE v2self_base AS
        SELECT
            observed_at,
            route_id,
            departure_date,
            service_class,
            train_number,
            departure_planned,
            arrival_planned,
            transfers_actual,
            fare_lowest_eur AS price_eur,
            load_factor_ordinal,
            journey_id,
            {series_key_sql()} AS series_key
        FROM {source_sql}
        WHERE schema_version = 2
          AND journey_id IS NOT NULL
          AND observed_at < departure_planned
        """
    )
    connection.execute(
        """
        CREATE OR REPLACE TEMP TABLE v2self_grid AS
        SELECT DISTINCT route_id, departure_date, observed_at
        FROM v2self_base
        """
    )
    chain_stats = build_chain_map(
        connection,
        base_view="v2self_base",
        grid_view="v2self_grid",
        prefix="v2self",
        map_table="v2self_map",
    )
    connection.execute(
        """
        CREATE OR REPLACE TEMP TABLE v2self_rekey_base AS
        SELECT DISTINCT series_key, base_series_key
        FROM v2self_obs_rekeyed
        """
    )
    # Links use rekeyed names (``X`` or ``X#rN``); the ids are on the canonical rows.
    connection.execute(
        """
        CREATE OR REPLACE TEMP TABLE v2self_series_ids AS
        SELECT
            r.series_key,
            arg_min(c.journey_id, r.observed_at) AS first_id,
            arg_max(c.journey_id, r.observed_at) AS last_id
        FROM v2self_obs_rekeyed r
        JOIN v2self_canonical c
          ON c.series_key = r.base_series_key
         AND c.observed_at = r.observed_at
        GROUP BY 1
        """
    )
    connection.execute(
        """
        CREATE OR REPLACE TEMP TABLE v2self_link_ids AS
        SELECT
            l.predecessor,
            l.successor,
            pb.base_series_key AS predecessor_base,
            sb.base_series_key AS successor_base,
            p.last_id AS predecessor_last_id,
            s.first_id AS successor_first_id,
            p.last_id = s.first_id AS same_id
        FROM v2self_links l
        LEFT JOIN v2self_rekey_base pb ON pb.series_key = l.predecessor
        LEFT JOIN v2self_rekey_base sb ON sb.series_key = l.successor
        LEFT JOIN v2self_series_ids p ON p.series_key = l.predecessor
        LEFT JOIN v2self_series_ids s ON s.series_key = l.successor
        """
    )
    connection.execute(
        """
        CREATE OR REPLACE TEMP TABLE v2self_id_seq AS
        SELECT
            journey_id,
            service_class,
            series_key,
            observed_at,
            lead(series_key) OVER (
                PARTITION BY journey_id, service_class ORDER BY observed_at, series_key
            ) AS next_series
        FROM v2self_canonical
        """
    )
    chain_row = connection.execute(
        """
        SELECT
            (SELECT count(*) FROM v2self_series),
            (SELECT count(*) FROM v2self_links),
            (
                SELECT count(*) FROM v2self_link_ids
                WHERE predecessor_last_id IS NOT NULL AND successor_first_id IS NOT NULL
            ),
            (
                SELECT count(*) FROM v2self_link_ids
                WHERE predecessor_last_id IS NOT NULL
                  AND successor_first_id IS NOT NULL
                  AND NOT same_id
            ),
            (
                SELECT count(*) FROM v2self_id_seq
                WHERE next_series IS NOT NULL AND next_series <> series_key
            ),
            (
                SELECT count(*) FROM v2self_id_seq s
                JOIN v2self_link_ids l
                  ON l.predecessor_base = s.series_key
                 AND l.successor_base = s.next_series
                WHERE s.next_series IS NOT NULL
                  AND s.next_series <> s.series_key
            )
        """
    ).fetchone()
    if chain_row is None:
        raise RuntimeError("v2 self-chain audit returned no row")
    v2_series, links, links_with_ids, links_crossing_id, id_continuations, id_continuations_linked = chain_row
    return {
        "rows": int(rows),
        "journeys": int(journeys),
        "itineraries": int(itineraries),
        "id_windows": int(id_windows),
        "mid_stream_windows": int(mid_stream),
        "mid_stream_share": 0.0 if id_windows == 0 else mid_stream / id_windows,
        "id_switches": int(id_switches),
        "recurring_itineraries": int(recurring),
        "multi_id_itineraries": int(multi_id),
        "three_plus_id_itineraries": int(three_plus),
        "journey_id_class_multi_series": int(id_multi_series),
        "journey_id_multi_class": int(id_multi_class),
        "journey_id_class_pairs": int(id_class_pairs),
        "v2_canonical_rows": int(canonical_rows),
        "observations_per_itinerary": 0.0 if int(itineraries) == 0 else int(canonical_rows) / int(itineraries),
        "single_observation_itineraries": int(single_observation),
        "single_observation_share": 0.0 if int(itineraries) == 0 else int(single_observation) / int(itineraries),
        "id_transitions": int(transitions),
        "switch_rate": 0.0 if int(transitions) == 0 else int(id_switches) / int(transitions),
        "v2_days": int(days),
        "departure_window": [str(first_dep), str(last_dep)],
        "v2_series": int(v2_series),
        "v2_at_risk_series": chain_stats.at_risk_series,
        "v2_chain_links": int(links),
        "v2_links_with_ids": int(links_with_ids),
        "v2_links_crossing_id": int(links_crossing_id),
        "v2_id_continuations": int(id_continuations),
        "v2_id_continuations_linked": int(id_continuations_linked),
        "journey_id_null_rows": null_ids,
        "never_priced_journeys": never_priced,
        "never_priced_share": 0.0 if priced_journey_total == 0 else never_priced / priced_journey_total,
    }


SOURCE_ERA_SQL = (
    "CASE WHEN coalesce(schema_version, 1) = 1 THEN 'v1' "
    "WHEN source_profile = 'dbnav' THEN 'v2-nav' "
    "WHEN source_profile = 'dbweb' THEN 'v2-web' "
    "ELSE 'v2-other' END"
)
SOURCE_ERA_ORDER = ("v1", "v2-web", "v2-nav", "v2-other")
SHIFT_PAIR_HOURS = 72
SHIFT_PRICE_HOURS = 36
VOCABULARY_COLUMNS = tuple(feature.name for feature in feature_spec("none").features if feature.kind == CATEGORICAL)


def _shift_continuation(
    connection: duckdb.DuckDBPyConnection, before_era: str, after_era: str, at: str
) -> dict[str, Any]:
    """Identical-key continuation and price continuity across one instant.

    Continuation pairs each route-day's last scrape of ``before_era`` in the
    ``SHIFT_PAIR_HOURS`` before ``at`` with its first scrape of ``after_era`` after it and asks
    whether every series priced before still has the identical itinerary key after. Price
    continuity compares, per key, the last priced fare before with the first priced fare after,
    both within ``SHIFT_PRICE_HOURS``.
    """
    row = connection.execute(
        f"""
        WITH before_scrape AS (
            SELECT route_id, departure_date, max(observed_at) AS t
            FROM shift_rows
            WHERE era = '{before_era}' AND observed_at < TIMESTAMP '{at}'
              AND observed_at >= TIMESTAMP '{at}' - INTERVAL {SHIFT_PAIR_HOURS} HOUR
            GROUP BY 1, 2
        ),
        after_scrape AS (
            SELECT route_id, departure_date, min(observed_at) AS t
            FROM shift_rows
            WHERE era = '{after_era}' AND observed_at >= TIMESTAMP '{at}'
              AND observed_at < TIMESTAMP '{at}' + INTERVAL {SHIFT_PAIR_HOURS} HOUR
            GROUP BY 1, 2
        ),
        pairs AS (
            SELECT b.route_id, b.departure_date, b.t AS tb, a.t AS ta
            FROM before_scrape b JOIN after_scrape a USING (route_id, departure_date)
        ),
        keys_before AS (
            SELECT DISTINCT p.route_id, p.departure_date, r.series_key
            FROM pairs p
            JOIN shift_rows r
              ON r.route_id = p.route_id AND r.departure_date = p.departure_date AND r.observed_at = p.tb
            WHERE r.era = '{before_era}' AND r.price_eur IS NOT NULL
        ),
        keys_after AS (
            SELECT DISTINCT p.route_id, p.departure_date, r.series_key
            FROM pairs p
            JOIN shift_rows r
              ON r.route_id = p.route_id AND r.departure_date = p.departure_date AND r.observed_at = p.ta
            WHERE r.era = '{after_era}'
        ),
        price_before AS (
            SELECT series_key, arg_max(price_eur, observed_at) AS fare, max(observed_at) AS t
            FROM shift_rows
            WHERE era = '{before_era}' AND price_eur IS NOT NULL AND observed_at < TIMESTAMP '{at}'
              AND observed_at >= TIMESTAMP '{at}' - INTERVAL {SHIFT_PRICE_HOURS} HOUR
            GROUP BY 1
        ),
        price_after AS (
            SELECT series_key, arg_min(price_eur, observed_at) AS fare, min(observed_at) AS t
            FROM shift_rows
            WHERE era = '{after_era}' AND price_eur IS NOT NULL AND observed_at >= TIMESTAMP '{at}'
              AND observed_at < TIMESTAMP '{at}' + INTERVAL {SHIFT_PRICE_HOURS} HOUR
            GROUP BY 1
        ),
        price_pairs AS (
            SELECT b.fare AS before_fare, a.fare AS after_fare
            FROM price_before b JOIN price_after a USING (series_key)
            WHERE b.fare > 0 AND a.fare > 0
        )
        SELECT
            (SELECT count(DISTINCT (route_id, departure_date)) FROM keys_before),
            (SELECT count(*) FROM keys_before),
            (SELECT count(*) FROM keys_before b SEMI JOIN keys_after a USING (route_id, departure_date, series_key)),
            (SELECT count(*) FROM price_pairs),
            (SELECT count(*) FILTER (WHERE after_fare = before_fare) FROM price_pairs),
            (SELECT count(*) FILTER (WHERE after_fare > before_fare) FROM price_pairs),
            (SELECT count(*) FILTER (WHERE after_fare < before_fare) FROM price_pairs),
            (SELECT avg(ln(after_fare / before_fare)) FROM price_pairs)
        """
    ).fetchone()
    if row is None:
        raise RuntimeError("source-shift continuation returned no row")
    route_days, series, same_key, pairs, equal, up, down, mean_log = row
    pair_count = int(pairs)
    return {
        "before": before_era,
        "after": after_era,
        "at": at,
        "route_days": int(route_days),
        "series": int(series),
        "same_key": int(same_key),
        "continuation": None if int(series) == 0 else int(same_key) / int(series),
        "price_pairs": pair_count,
        "price_equal": None if pair_count == 0 else int(equal) / pair_count,
        "price_up": None if pair_count == 0 else int(up) / pair_count,
        "price_down": None if pair_count == 0 else int(down) / pair_count,
        "price_mean_log_ratio": None if mean_log is None else float(mean_log),
    }


def source_shift_audit(
    connection: duckdb.DuckDBPyConnection, source_sql: str, *, baseline_end: str
) -> dict[str, Any] | None:
    """Describe the source eras and what changes at each boundary.

    Eras: ``v1`` (schema 1), ``v2-web`` (schema 2, DB web API), ``v2-nav`` (schema 2, DB
    Navigator API) and ``v2-other`` (any other v2 ``source_profile``). Each boundary reports
    identical-itinerary-key continuation and price continuity, next to a same-era control
    ``SHIFT_PAIR_HOURS`` after the boundary (omitted when the later era is too short, never falling
    back into the earlier era). Vocabulary drift is the share of each later era's rows whose
    categorical value never occurs in the v1 baseline departures
    (``departure_date <= baseline_end``). Descriptive only; nothing here feeds a feature or label.
    """
    eras = connection.execute(
        f"""
        SELECT
            {SOURCE_ERA_SQL} AS era,
            count(*) AS rows,
            min(observed_at) AS first_observed,
            max(observed_at) AS last_observed,
            avg(CASE WHEN fare_lowest_eur IS NULL THEN 1.0 ELSE 0.0 END) AS unpriced_share,
            avg(CASE WHEN regexp_matches(coalesce(train_number, ''), '^[0-9]+$') THEN 1.0 ELSE 0.0 END)
                AS numeric_train_share,
            list(DISTINCT load_factor ORDER BY load_factor) FILTER (WHERE load_factor IS NOT NULL)
                AS load_factor_values
        FROM {source_sql}
        WHERE observed_at < departure_planned
        GROUP BY 1
        """
    ).fetchall()
    present = {str(row[0]): row for row in eras}
    ordered = sorted(
        (era for era in SOURCE_ERA_ORDER if era in present),
        key=lambda era: (present[era][2], SOURCE_ERA_ORDER.index(era)),
    )
    if len(ordered) < 2:
        return None
    era_rows = [
        {
            "era": era,
            "rows": int(present[era][1]),
            "first_observed": str(present[era][2]),
            "last_observed": str(present[era][3]),
            "unpriced_share": float(present[era][4]),
            "numeric_train_share": float(present[era][5]),
            "load_factor_values": [str(value) for value in (present[era][6] or [])],
        }
        for era in ordered
    ]
    boundaries_at = [
        (ordered[index], ordered[index + 1], str(present[ordered[index + 1]][2]))
        for index in range(len(ordered) - 1)
        if present[ordered[index]][2] < present[ordered[index + 1]][2]
    ]
    try:
        boundaries: list[dict[str, Any]] = []
        if boundaries_at:
            after_window = 2 * SHIFT_PAIR_HOURS
            bounds_sql = " OR ".join(
                f"(observed_at >= TIMESTAMP '{at}' - INTERVAL {SHIFT_PAIR_HOURS} HOUR "
                f"AND observed_at < TIMESTAMP '{at}' + INTERVAL {after_window} HOUR)"
                for _, _, at in boundaries_at
            )
            connection.execute(
                f"""
                CREATE OR REPLACE TEMP TABLE shift_rows AS
                SELECT
                    {SOURCE_ERA_SQL} AS era,
                    route_id,
                    departure_date,
                    observed_at,
                    fare_lowest_eur AS price_eur,
                    {series_key_sql()} AS series_key
                FROM {source_sql}
                WHERE observed_at < departure_planned AND ({bounds_sql})
                """
            )
            for before_era, after_era, at in boundaries_at:
                result = _shift_continuation(connection, before_era, after_era, at)
                control_at = connection.execute(
                    f"SELECT CAST(TIMESTAMP '{at}' + INTERVAL {SHIFT_PAIR_HOURS} HOUR AS VARCHAR)"
                ).fetchone()
                control = (
                    _shift_continuation(connection, after_era, after_era, str(control_at[0])) if control_at else None
                )
                if control is not None and control["series"] == 0:
                    control = None
                result["control"] = control
                boundaries.append(result)

        vocabulary_select = ", ".join(f"CAST({column} AS VARCHAR) AS {column}" for column in VOCABULARY_COLUMNS)
        connection.execute(
            f"""
            CREATE OR REPLACE TEMP TABLE shift_vocabulary AS
            SELECT
                {SOURCE_ERA_SQL} AS era,
                coalesce(schema_version, 1) = 1 AND departure_date <= DATE '{baseline_end}' AS training,
                {vocabulary_select},
                count(*) AS rows
            FROM {source_sql}
            WHERE observed_at < departure_planned
            GROUP BY ALL
            """
        )
        vocabulary: list[dict[str, Any]] = []
        for column in VOCABULARY_COLUMNS:
            for era, rows, unseen, top in connection.execute(
                f"""
                WITH seen AS (SELECT DISTINCT {column} AS value FROM shift_vocabulary WHERE training),
                later AS (
                    SELECT
                        l.era,
                        l.value,
                        l.rows,
                        l.value IS NOT NULL AND s.value IS NULL AS unseen
                    FROM (
                        SELECT era, {column} AS value, sum(rows) AS rows
                        FROM shift_vocabulary
                        WHERE era <> 'v1'
                        GROUP BY 1, 2
                    ) l
                    LEFT JOIN seen s ON s.value = l.value
                )
                SELECT
                    era,
                    sum(rows),
                    sum(rows) FILTER (WHERE unseen),
                    list(value || '=' || CAST(rows AS VARCHAR) ORDER BY rows DESC) FILTER (WHERE unseen)
                FROM later
                GROUP BY 1
                ORDER BY 1
                """
            ).fetchall():
                unseen_rows = int(unseen or 0)
                vocabulary.append(
                    {
                        "column": column,
                        "era": str(era),
                        "rows": int(rows),
                        "unseen_rows": unseen_rows,
                        "unseen_share": 0.0 if int(rows) == 0 else unseen_rows / int(rows),
                        "unseen_values": [str(value) for value in (top or [])[:5]],
                    }
                )
    finally:
        connection.execute("DROP TABLE IF EXISTS shift_rows")
        connection.execute("DROP TABLE IF EXISTS shift_vocabulary")
    return {"eras": era_rows, "boundaries": boundaries, "vocabulary": vocabulary}
