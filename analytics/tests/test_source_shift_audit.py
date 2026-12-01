"""Source-shift audit across the v1 / v2-web / v2-nav eras."""

from datetime import datetime, timedelta
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from tpm_analytics.silver._duck import read_parquet
from tpm_analytics.training.audits import VOCABULARY_COLUMNS, source_shift_audit
from tpm_analytics.training.features import CATEGORICAL, feature_spec

DEPARTURE = datetime(2026, 12, 10, 10, 0)


def _row(
    observed_at: datetime,
    train: str,
    train_type: str,
    fare: float,
    schema: int,
    source: str,
    *,
    load_factor: str = "high",
    load_factor_ordinal: int = 2,
) -> dict[str, object]:
    return {
        "observed_at": observed_at,
        "service_class": 2,
        "route_id": "r1",
        "train_number": train,
        "train_type": train_type,
        "departure_planned": DEPARTURE,
        "arrival_planned": DEPARTURE + timedelta(hours=4),
        "departure_date": DEPARTURE.date(),
        "departure_weekday": DEPARTURE.weekday(),
        "transfers_actual": 0,
        "fare_lowest_eur": fare,
        "load_factor": load_factor,
        "load_factor_ordinal": load_factor_ordinal,
        "origin_state": "Berlin",
        "dest_state": "Bayern",
        "origin_station_category": 1,
        "dest_station_category": 1,
        "schema_version": schema,
        "source_profile": source,
    }


def _source(tmp_path: Path) -> str:
    v1 = datetime(2026, 11, 13, 12, 0)
    web = [datetime(2026, 11, 14, 12, 0), datetime(2026, 11, 17, 12, 0), datetime(2026, 11, 22, 12, 0)]
    nav = [datetime(2026, 11, 23, 18, 0), datetime(2026, 11, 26, 18, 0)]
    rows = [_row(v1, "ICE 1", "ICE", 50.0, 1, "dbweb"), _row(v1, "4524", "RE", 30.0, 1, "dbweb")]
    for at in web:
        rows += [_row(at, "ICE 1", "ICE", 50.0, 2, "dbweb"), _row(at, "4524", "RE", 30.0, 2, "dbweb")]
    for at in nav:
        rows += [
            _row(at, "ICE 1", "ICE", 55.0, 2, "dbnav"),
            # The Navigator API names the same regional train by its line.
            _row(at, "RE5", "RE", 30.0, 2, "dbnav"),
            _row(at, "NJ 40", "NJ", 80.0, 2, "dbnav", load_factor="exceptionally-high", load_factor_ordinal=4),
        ]
    path = tmp_path / "silver.parquet"
    pq.write_table(pa.Table.from_pylist(rows), path)
    return read_parquet(str(path))


def test_source_shift_measures_boundaries_controls_and_vocabulary(tmp_path: Path) -> None:
    expected_categorical = tuple(
        feature.name for feature in feature_spec("none").features if feature.kind == CATEGORICAL
    )
    assert expected_categorical == VOCABULARY_COLUMNS
    connection = duckdb.connect()
    try:
        audit = source_shift_audit(connection, _source(tmp_path), baseline_end="2026-12-31")
        temp_tables = {row[0] for row in connection.execute("SHOW TABLES").fetchall()}
    finally:
        connection.close()
    assert audit is not None
    assert not ({"shift_rows", "shift_vocabulary"} & temp_tables)

    eras = {item["era"]: item for item in audit["eras"]}
    assert list(eras) == ["v1", "v2-web", "v2-nav"]
    assert eras["v1"]["numeric_train_share"] == pytest.approx(0.5)
    assert eras["v2-nav"]["numeric_train_share"] == 0.0
    assert eras["v2-nav"]["load_factor_values"] == ["exceptionally-high", "high"]

    schema_cutover, source_switch = audit["boundaries"]
    assert (schema_cutover["before"], schema_cutover["after"]) == ("v1", "v2-web")
    assert (schema_cutover["series"], schema_cutover["same_key"]) == (2, 2)
    assert schema_cutover["control"]["continuation"] == pytest.approx(1.0)

    assert (source_switch["before"], source_switch["after"]) == ("v2-web", "v2-nav")
    # The regional train re-keys at the API switch; the ICE keeps its key and changes fare.
    assert (source_switch["series"], source_switch["same_key"]) == (2, 1)
    assert source_switch["continuation"] == pytest.approx(0.5)
    assert source_switch["price_pairs"] == 1
    assert source_switch["price_up"] == pytest.approx(1.0)
    assert source_switch["control"]["before"] == "v2-nav"
    assert (source_switch["control"]["series"], source_switch["control"]["same_key"]) == (3, 3)

    train_types = {item["era"]: item for item in audit["vocabulary"] if item["column"] == "train_type"}
    assert train_types["v2-nav"]["unseen_rows"] == 2
    assert train_types["v2-nav"]["unseen_share"] == pytest.approx(2 / 6)
    assert train_types["v2-nav"]["unseen_values"] == ["NJ=2"]
    assert train_types["v2-web"]["unseen_rows"] == 0

    # Categorical drift covers every core CATEGORICAL feature, including load_factor_ordinal=4.
    load_factors = {item["era"]: item for item in audit["vocabulary"] if item["column"] == "load_factor_ordinal"}
    assert load_factors["v2-nav"]["unseen_rows"] == 2
    assert load_factors["v2-nav"]["unseen_values"] == ["4=2"]
    assert load_factors["v2-web"]["unseen_rows"] == 0


def test_source_shift_omits_control_when_later_era_is_short(tmp_path: Path) -> None:
    rows = [
        _row(datetime(2026, 11, 10, 12, 0), "ICE 1", "ICE", 45.0, 1, "dbweb"),
        _row(datetime(2026, 11, 12, 12, 0), "ICE 1", "ICE", 50.0, 1, "dbweb"),
        _row(datetime(2026, 11, 14, 12, 0), "ICE 1", "ICE", 55.0, 2, "dbweb"),
    ]
    path = tmp_path / "short.parquet"
    pq.write_table(pa.Table.from_pylist(rows), path)
    connection = duckdb.connect()
    try:
        audit = source_shift_audit(connection, read_parquet(str(path)), baseline_end="2026-09-30")
    finally:
        connection.close()
    assert audit is not None
    # Never falls back into the earlier era (which could touch reserved v1-forward rows).
    assert audit["boundaries"][0]["control"] is None


def test_source_shift_is_omitted_for_a_single_era(tmp_path: Path) -> None:
    path = tmp_path / "v1.parquet"
    pq.write_table(
        pa.Table.from_pylist([_row(datetime(2026, 11, 1, 12, 0), "ICE 1", "ICE", 50.0, 1, "dbweb")]),
        path,
    )
    connection = duckdb.connect()
    try:
        assert source_shift_audit(connection, read_parquet(str(path)), baseline_end="2026-09-30") is None
    finally:
        connection.close()
