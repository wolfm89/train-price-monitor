"""Fare-loss, censoring and label-state SQL helpers."""

import duckdb

from tpm_analytics.training.labels import (
    censor_reason_sql,
    fare_lost_sql,
    label_observed_sql,
    nullable_breach_sql,
)


def test_fare_lost_is_a_priced_snapshot_with_an_unpriced_listed_check() -> None:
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
                    price_cents,
                    {censor_reason_sql()} AS censor,
                    {fare_lost_sql()} AS lost,
                    {label_observed_sql()} AS observed,
                    {nullable_breach_sql("check_price_cents", "price_cents", "5")} AS breached
                FROM (VALUES
                    (1, NULL, NULL, FALSE, 100),
                    (1, TIMESTAMP '2026-11-28 12:00:00', NULL, TRUE, 100),
                    (2, TIMESTAMP '2026-11-28 12:00:00', NULL, FALSE, 100),
                    (2, TIMESTAMP '2026-11-28 12:00:00', NULL, TRUE, 100),
                    (2, TIMESTAMP '2026-11-28 12:00:00', 110, TRUE, 100),
                    (2, TIMESTAMP '2026-11-28 12:00:00', 110, TRUE, NULL),
                    (2, NULL, NULL, FALSE, 100)
                ) t(
                    schema_version, check_at, check_price_cents, check_listed, price_cents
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
        ("fare_lost", True, False, None),
        (None, False, True, 1),
        ("unpriced_snapshot", None, False, None),
        ("no_check", None, False, None),
    ]
