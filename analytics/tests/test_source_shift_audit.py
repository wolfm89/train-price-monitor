"""Source-shift audit across the v1 / v2-web / v2-nav eras."""

from datetime import datetime, timedelta
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from tpm_analytics.silver._duck import read_parquet
from tpm_analytics.training.audits import source_shift_audit

DEPARTURE = datetime(2026, 12, 10, 10, 0)


def _row(observed_at: datetime, train: str, train_type: str, fare: float, schema: int, source: str) -> dict:
    return {
        "observed_at": observed_at,
        "service_class": 2,
        "route_id": "r1",
        "train_number": train,
        "train_type": train_type,
        "departure_planned": DEPARTURE,
        "arrival_planned": DEPARTURE + timedelta(hours=4),
        "departure_date": DEPARTURE.date(),
        "transfers_actual": 0,
        "fare_lowest_eur": fare,
        "load_factor": "high",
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
            _row(at, "NJ 40", "NJ", 80.0, 2, "dbnav"),
        ]
    path = tmp_path / "silver.parquet"
    pq.write_table(pa.Table.from_pylist(rows), path)
    return read_parquet(str(path))


def test_source_shift_measures_boundaries_controls_and_vocabulary(tmp_path: Path) -> None:
    connection = duckdb.connect()
    try:
        audit = source_shift_audit(connection, _source(tmp_path), train_end="2026-12-31")
    finally:
        connection.close()
    assert audit is not None

    eras = {item["era"]: item for item in audit["eras"]}
    assert list(eras) == ["v1", "v2-web", "v2-nav"]
    assert eras["v1"]["numeric_train_share"] == pytest.approx(0.5)
    assert eras["v2-nav"]["numeric_train_share"] == 0.0
    assert eras["v2-nav"]["load_factor_values"] == ["high"]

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


def test_source_shift_is_omitted_for_a_single_era(tmp_path: Path) -> None:
    path = tmp_path / "v1.parquet"
    pq.write_table(
        pa.Table.from_pylist([_row(datetime(2026, 11, 1, 12, 0), "ICE 1", "ICE", 50.0, 1, "dbweb")]),
        path,
    )
    connection = duckdb.connect()
    try:
        assert source_shift_audit(connection, read_parquet(str(path)), train_end="2026-09-30") is None
    finally:
        connection.close()
