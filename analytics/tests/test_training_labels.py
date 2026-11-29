"""Fare-loss, censoring and label-state SQL helpers."""

import duckdb

from tpm_analytics.training.labels import (
    censor_reason_sql,
    fare_lost_sql,
    label_observed_sql,
    nullable_breach_sql,
)


def test_fare_lost_requires_a_prior_priced_observation() -> None:
    connection = duckdb.connect()
    try:
        rows = connection.execute(
            f"""
            SELECT censor, lost, observed, breached
            FROM (
                SELECT
                    schema_version,
                    check_at,
                    check_price_cents,
                    check_listed,
                    check_prior_priced,
                    price_cents,
                    {censor_reason_sql()} AS censor,
                    {fare_lost_sql()} AS lost,
                    {label_observed_sql()} AS observed,
                    {nullable_breach_sql("check_price_cents", "price_cents", "5")} AS breached
                FROM (VALUES
                    (1, NULL, NULL, FALSE, FALSE, 100),
                    (1, TIMESTAMP '2026-11-28 12:00:00', NULL, TRUE, TRUE, 100),
                    (2, TIMESTAMP '2026-11-28 12:00:00', NULL, FALSE, FALSE, 100),
                    (2, TIMESTAMP '2026-11-28 12:00:00', NULL, TRUE, FALSE, 100),
                    (2, TIMESTAMP '2026-11-28 12:00:00', NULL, TRUE, TRUE, 100),
                    (2, TIMESTAMP '2026-11-28 12:00:00', 110, TRUE, TRUE, 100),
                    (2, TIMESTAMP '2026-11-28 12:00:00', 110, TRUE, TRUE, NULL),
                    (2, NULL, NULL, FALSE, FALSE, 100)
                ) t(
                    schema_version, check_at, check_price_cents, check_listed,
                    check_prior_priced, price_cents
                )
            )
            """
        ).fetchall()
    finally:
        connection.close()

    assert rows == [
        ("no_check", False, False, None),
        ("not_listed", False, False, None),
        ("not_listed", None, False, None),
        ("never_priced", False, False, None),
        ("fare_lost", True, False, None),
        (None, False, True, 1),
        ("unpriced_snapshot", None, False, None),
        ("no_check", None, False, None),
    ]
