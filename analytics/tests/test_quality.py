"""The quality gate must accept good builds and reject each broken invariant."""

import shutil
from datetime import datetime
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from tests.conftest import BERLIN, MUNICH, V1_FIELDS, Built, bronze_row, v1_row, write_bronze
from tpm_analytics.silver import constants, quality
from tpm_analytics.silver.build import run_build


def unchecked(source: str, target: Path) -> Built:
    return Built(stats=run_build(source, target, verify=False), target=target)


def violations_for(connection: duckdb.DuckDBPyConnection, built: Built, source: str) -> list[quality.Violation]:
    report = quality.check(
        connection,
        bronze_glob=source,
        silver_glob=str(built.target / "**" / "*.parquet"),
        bronze_rows=built.stats.rows_in,
        expected_rows=built.stats.rows_out,
        quarantined_rows=built.stats.quarantined_rows,
    )
    return list(report.violations)


def names(violations: list[quality.Violation]) -> list[str]:
    return [violation.check for violation in violations]


def test_good_build_passes(build, duck, bronze_glob: str) -> None:
    built = build()
    assert violations_for(duck, built, bronze_glob) == []


def test_v1_null_fare_is_rejected(tmp_path: Path, duck) -> None:
    root = tmp_path / "bad-v1"
    write_bronze(root / "day=01", [v1_row(fare_lowest_eur=None)], schema_version=1)
    source = str(root / "**" / "*.parquet")
    assert "null fare on a v1 row" in names(violations_for(duck, unchecked(source, tmp_path / "silver-bad-v1"), source))


def test_v2_journey_id_is_required(tmp_path: Path, duck) -> None:
    root = tmp_path / "bad-v2"
    write_bronze(root / "day=01", [v1_row(journey_id=None, schema_version=2)], schema_version=2)
    source = str(root / "**" / "*.parquet")
    built = unchecked(source, tmp_path / "silver-bad-v2")
    assert "journey_id missing on a v2 row" in names(violations_for(duck, built, source))


def test_duplicate_observations_are_removed(tmp_path: Path, duck) -> None:
    root = tmp_path / "duplicates"
    write_bronze(root / "day=01", [bronze_row(), bronze_row()], schema_version=2)
    source = str(root / "**" / "*.parquet")
    built = Built(stats=run_build(source, tmp_path / "silver-duplicates"), target=tmp_path / "silver-duplicates")
    assert built.stats.rows_in == 2
    assert built.stats.rows_out == 1
    assert built.stats.duplicates_removed == 1
    assert violations_for(duck, built, source) == []


def test_negative_days_are_history_before_the_fix(tmp_path: Path, duck) -> None:
    root = tmp_path / "negative-history"
    write_bronze(
        root / "day=01",
        [bronze_row(observed_at=datetime(2026, 6, 1, 8, 0), days_to_departure=-0.5)],
        schema_version=2,
    )
    source = str(root / "**" / "*.parquet")
    built = unchecked(source, tmp_path / "silver-negative-history")
    assert violations_for(duck, built, source) == []


def test_negative_days_are_rejected_after_the_fix(tmp_path: Path, duck) -> None:
    root = tmp_path / "negative-postfix"
    write_bronze(
        root / "day=01",
        [bronze_row(observed_at=datetime(2026, 11, 14, 8, 0), days_to_departure=-0.5)],
        schema_version=2,
    )
    source = str(root / "**" / "*.parquet")
    built = unchecked(source, tmp_path / "silver-negative-postfix")
    assert "negative days_to_departure after the fix" in names(violations_for(duck, built, source))


def test_odd_v1_transfers_become_null(tmp_path: Path, duck) -> None:
    """An odd v1 value does not identify the change count, so silver refuses to guess."""
    root = tmp_path / "odd-transfers"
    write_bronze(root / "day=01", [v1_row(transfers=3)], schema_version=1)
    source = str(root / "**" / "*.parquet")
    built = unchecked(source, tmp_path / "silver-odd")
    assert violations_for(duck, built, source) == []
    (actual,) = duck.execute(
        "SELECT transfers_actual FROM read_parquet(?, union_by_name = true, hive_partitioning = true)".replace(
            "?", "'" + str(built.target / "**" / "*.parquet") + "'"
        )
    ).fetchone()
    assert actual is None


def test_unknown_load_factor_is_rejected(tmp_path: Path, duck) -> None:
    root = tmp_path / "unknown-factor"
    write_bronze(root / "day=01", [bronze_row(load_factor="packed", load_factor_ordinal=2)], schema_version=2)
    source = str(root / "**" / "*.parquet")
    built = unchecked(source, tmp_path / "silver-unknown-factor")
    assert "unknown load_factor value" in names(violations_for(duck, built, source))


def test_ordinal_value_is_checked(tmp_path: Path, duck) -> None:
    root = tmp_path / "wrong-ordinal"
    write_bronze(root / "day=01", [bronze_row(load_factor="high", load_factor_ordinal=4)], schema_version=2)
    source = str(root / "**" / "*.parquet")
    built = unchecked(source, tmp_path / "silver-wrong-ordinal")
    assert "load_factor_ordinal does not match load_factor" in names(violations_for(duck, built, source))


def test_non_positive_fare_is_rejected(tmp_path: Path, duck) -> None:
    root = tmp_path / "zero-fare"
    write_bronze(root / "day=01", [bronze_row(fare_lowest_eur=0.0)], schema_version=2)
    source = str(root / "**" / "*.parquet")
    built = unchecked(source, tmp_path / "silver-zero-fare")
    assert "fare outside a plausible range" in names(violations_for(duck, built, source))


def test_partition_mismatch_is_rejected(build, duck, bronze_glob: str) -> None:
    built = build()
    source_file = next(built.target.glob("departure_year=2026/departure_month=11/*.parquet"))
    wrong = built.target / "departure_year=2020" / "departure_month=01"
    wrong.mkdir(parents=True)
    shutil.copy(source_file, wrong / "data_0.parquet")
    assert "partition does not match departure_date" in names(violations_for(duck, built, bronze_glob))


def test_bronze_column_dropped_is_rejected(tmp_path: Path, duck) -> None:
    """A column the scraper adds later must fail the build, not be silently projected away."""
    root = tmp_path / "future-schema"
    fields = [pa.field(name, kind) for name, kind, _ in V1_FIELDS]
    fields.append(pa.field("future_metric", pa.float64()))
    table = pa.Table.from_pylist(
        [
            {
                "observed_at": datetime(2026, 11, 14, 8, 0),
                "service_class": 2,
                "route_id": f"{BERLIN[0]}-{MUNICH[0]}",
                "origin_eva": BERLIN[0],
                "origin_name": BERLIN[1],
                "dest_eva": MUNICH[0],
                "dest_name": MUNICH[1],
                "departure_planned": datetime(2026, 12, 1, 10, 0),
                "arrival_planned": datetime(2026, 12, 1, 14, 0),
                "train_type": "ICE",
                "train_number": "1",
                "transfers": 0,
                "duration_minutes": 240,
                "days_to_departure": 3.0,
                "fare_lowest_eur": 49.9,
                "load_factor": "low",
                "future_metric": 1.0,
            }
        ],
        schema=pa.schema(fields),
    )
    root.mkdir()
    pq.write_table(table, root / "batch.parquet")
    source = str(root / "**" / "*.parquet")
    built = unchecked(source, tmp_path / "silver-future")
    assert "bronze column dropped by the transform" in names(violations_for(duck, built, source))


def test_departure_beyond_the_reviewed_timetable_is_rejected(tmp_path: Path, duck) -> None:
    root = tmp_path / "stale-timetable"
    write_bronze(
        root / "day=01",
        [bronze_row(departure_planned=datetime(2027, 7, 1, 9, 0), arrival_planned=datetime(2027, 7, 1, 13, 0))],
        schema_version=2,
    )
    source = str(root / "**" / "*.parquet")
    built = unchecked(source, tmp_path / "silver-stale-timetable")
    assert "departure beyond the reviewed timetable period" in names(violations_for(duck, built, source))


def test_missing_columns_are_reported(duck, bronze_glob: str) -> None:
    """Pointing the gate at bronze (which lacks the derived columns) must fail loudly."""
    report = quality.check(duck, bronze_glob=bronze_glob, silver_glob=bronze_glob, bronze_rows=6)
    assert names(list(report.violations)) == ["missing columns"]
    assert "distance_km" in report.violations[0].detail


def test_raise_for_violations_is_a_runtime_error(duck, build, bronze_glob: str) -> None:
    built = build()
    quality.raise_for_violations(violations_for(duck, built, bronze_glob))  # no raise

    with pytest.raises(quality.QualityError):
        quality.raise_for_violations([quality.Violation("row count bronze != silver", "6 != 5")])


def test_null_required_field_is_rejected(tmp_path: Path, duck) -> None:
    """A NULL defeats range checks; the gate asserts nullability explicitly."""
    root = tmp_path / "null-field"
    write_bronze(
        root / "day=01",
        [bronze_row(service_class=None)],
        schema_version=2,
        nullable={"service_class": True},
    )
    source = str(root / "**" / "*.parquet")
    built = unchecked(source, tmp_path / "silver-null-field")
    assert "null required field" in names(violations_for(duck, built, source))


def test_null_duration_is_rejected_not_quarantined(tmp_path: Path, duck) -> None:
    """A NULL predicate must not silently drop the row before the required-field check."""
    root = tmp_path / "null-duration"
    write_bronze(
        root / "day=01",
        [bronze_row(duration_minutes=None)],
        schema_version=2,
        nullable={"duration_minutes": True},
    )
    source = str(root / "**" / "*.parquet")
    built = unchecked(source, tmp_path / "silver-null-duration")
    assert built.stats.quarantined_rows == 0
    assert "null required field" in names(violations_for(duck, built, source))


def test_unknown_schema_version_is_rejected(tmp_path: Path, duck) -> None:
    root = tmp_path / "schema-v3"
    write_bronze(root / "day=01", [bronze_row(schema_version=3)], schema_version=2)
    source = str(root / "**" / "*.parquet")
    built = unchecked(source, tmp_path / "silver-schema-v3")
    assert "schema_version outside {1,2}" in names(violations_for(duck, built, source))


def test_duplicate_rows_in_silver_are_still_detected(build, duck, bronze_glob: str, tmp_path: Path) -> None:
    """Deduplication happens in the transform; the gate still catches a regression that bypasses it."""
    built = build()
    source_file = next(built.target.glob("departure_year=2026/departure_month=11/*.parquet"))
    table = pq.read_table(source_file)
    duplicate_dir = tmp_path / "silver-regressed" / "departure_year=2026" / "departure_month=11"
    duplicate_dir.mkdir(parents=True)
    pq.write_table(table, duplicate_dir / "a.parquet")
    pq.write_table(table, duplicate_dir / "b.parquet")
    glob = str(tmp_path / "silver-regressed" / "**" / "*.parquet")
    report = quality.check(duck, bronze_glob=bronze_glob, silver_glob=glob)
    assert "duplicate observations" in names(list(report.violations))
    details = [violation.detail for violation in report.violations]
    assert any("sample" in detail for detail in details)


def test_bronze_changing_mid_build_is_rejected(build, duck, bronze_glob: str) -> None:
    """The gate re-counts bronze: a corpus that moved between transform and publish fails."""
    built = build()
    report = quality.check(
        duck,
        bronze_glob=bronze_glob,
        silver_glob=str(built.target / "**" / "*.parquet"),
        bronze_rows=built.stats.rows_in + 1,
        expected_rows=built.stats.rows_out,
    )
    assert "bronze changed during build" in names(list(report.violations))


def test_v1_journey_id_is_rejected(tmp_path: Path, duck) -> None:
    root = tmp_path / "v1-with-id"
    write_bronze(root / "day=01", [v1_row(journey_id="legacy")], schema_version=1, compacted=True)
    source = str(root / "**" / "*.parquet")
    built = unchecked(source, tmp_path / "silver-v1-with-id")
    assert "journey_id set on a v1 row" in names(violations_for(duck, built, source))


def test_ordinal_parity_is_rejected(tmp_path: Path, duck) -> None:
    root = tmp_path / "ordinal-parity"
    write_bronze(root / "day=01", [bronze_row(load_factor=None, load_factor_ordinal=2)], schema_version=2)
    source = str(root / "**" / "*.parquet")
    built = unchecked(source, tmp_path / "silver-ordinal-parity")
    assert "load_factor_ordinal out of sync with load_factor" in names(violations_for(duck, built, source))


def test_invalid_service_class_is_rejected(tmp_path: Path, duck) -> None:
    root = tmp_path / "service-class"
    write_bronze(root / "day=01", [bronze_row(service_class=3)], schema_version=2)
    source = str(root / "**" / "*.parquet")
    built = unchecked(source, tmp_path / "silver-service-class")
    assert "service_class outside {1,2}" in names(violations_for(duck, built, source))


@pytest.mark.parametrize(
    "bad",
    [
        {"journey_id": "bad", "duration_minutes": -64},
        {"journey_id": "bad", "duration_minutes": 0},
        {"journey_id": "bad", "duration_minutes": 3001},
        {
            "journey_id": "bad",
            "duration_minutes": 240,
            "departure_planned": datetime(2026, 11, 15, 10, 0),
            "arrival_planned": datetime(2026, 11, 15, 9, 0),
        },
    ],
)
def test_impossible_duration_is_quarantined_after_the_fix(tmp_path: Path, duck, bad: dict[str, object]) -> None:
    root = tmp_path / "quarantine"
    write_bronze(
        root / "day=01",
        [
            bronze_row(journey_id="good"),
            bronze_row(observed_at=datetime(2026, 11, 14, 8, 0), **bad),
        ],
        schema_version=2,
    )
    source = str(root / "**" / "*.parquet")
    target = tmp_path / "silver-quarantine"
    stats = run_build(source, target)

    assert stats.rows_in == 2
    assert stats.rows_out == 1
    assert stats.quarantined_rows == 1
    assert stats.duplicates_removed == 0
    assert violations_for(duck, Built(stats=stats, target=target), source) == []
    assert duck.execute(
        f"SELECT journey_id FROM read_parquet('{target}/**/*.parquet', union_by_name = true, hive_partitioning = true)"
    ).fetchall() == [("good",)]


def test_pre_fix_impossible_duration_is_kept(tmp_path: Path, duck) -> None:
    """The observation-era cutoff predates this guard; historical v1 rows stay in the corpus."""
    root = tmp_path / "quarantine-history"
    write_bronze(
        root / "day=01",
        [v1_row(observed_at=datetime(2026, 6, 1, 8, 0), duration_minutes=0)],
        schema_version=1,
    )
    source = str(root / "**" / "*.parquet")
    target = tmp_path / "silver-quarantine-history"
    stats = run_build(source, target)

    assert stats.rows_in == 1
    assert stats.rows_out == 1
    assert stats.quarantined_rows == 0
    assert violations_for(duck, Built(stats=stats, target=target), source) == []


def test_quarantined_duplicates_are_not_counted_as_duplicates(tmp_path: Path, duck) -> None:
    """A duplicate pair is removed by the quarantine before dedupe, not by the duplicate check."""
    root = tmp_path / "quarantined-duplicates"
    bad = bronze_row(observed_at=datetime(2026, 11, 14, 9, 0), journey_id="bad", duration_minutes=-1)
    write_bronze(root / "day=01", [bronze_row(journey_id="good"), bad, dict(bad)], schema_version=2)
    source = str(root / "**" / "*.parquet")
    target = tmp_path / "silver-quarantined-duplicates"
    stats = run_build(source, target)

    assert stats.rows_in == 3
    assert stats.rows_out == 1
    assert stats.quarantined_rows == 2
    assert stats.duplicates_removed == 0
    assert violations_for(duck, Built(stats=stats, target=target), source) == []


def test_quarantine_cap_boundary() -> None:
    assert quality.quarantine_violation(constants.MAX_QUARANTINE_ROWS) is None
    violation = quality.quarantine_violation(constants.MAX_QUARANTINE_ROWS + 1)
    assert violation is not None
    assert violation.check == "too many quarantined rows"


def test_all_rows_quarantined_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "all-quarantined"
    write_bronze(root / "day=01", [bronze_row(duration_minutes=-1)], schema_version=2)
    source = str(root / "**" / "*.parquet")

    with pytest.raises(quality.QualityError, match="no rows left after quarantine"):
        run_build(source, tmp_path / "silver-all-quarantined")


def test_quarantine_cap_is_enforced(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "quarantine-cap"
    write_bronze(
        root / "day=01",
        [bronze_row(journey_id="good"), bronze_row(journey_id="bad-1"), bronze_row(journey_id="bad-2")],
        schema_version=2,
    )
    # Make both of the extra rows impossible without changing the good one.
    table = pq.read_table(root / "day=01" / "batch_2.parquet")
    rows = {row["journey_id"]: row for row in table.to_pylist()}
    rows["bad-1"]["duration_minutes"] = -1
    rows["bad-2"]["duration_minutes"] = -2
    pq.write_table(
        pa.Table.from_pylist(list(rows.values()), schema=table.schema),
        root / "day=01" / "batch_2.parquet",
    )

    monkeypatch.setattr(quality, "MAX_QUARANTINE_ROWS", 1)
    source = str(root / "**" / "*.parquet")
    target = tmp_path / "silver-quarantine-cap"
    with pytest.raises(quality.QualityError, match="too many quarantined rows"):
        run_build(source, target)
    assert not target.exists()


def test_quality_gate_reports_too_many_quarantined_rows(build, duck, bronze_glob: str) -> None:
    built = build()
    report = quality.check(
        duck,
        bronze_glob=bronze_glob,
        silver_glob=str(built.target / "**" / "*.parquet"),
        quarantined_rows=constants.MAX_QUARANTINE_ROWS + 1,
    )
    assert "too many quarantined rows" in names(list(report.violations))


def test_impossible_duration_in_silver_is_still_rejected(build, duck, bronze_glob: str, tmp_path: Path) -> None:
    """If the transform filter regresses, the gate must reject the published row."""
    built = build()
    source_file = next(built.target.glob("departure_year=2026/departure_month=11/*.parquet"))
    table = pq.read_table(source_file)
    rows = table.to_pylist()
    # The partition also holds the v1 rows, whose observations predate the cutoff; pick the
    # post-fix v2 row whose duration the gate is supposed to protect.
    row = next(row for row in rows if row["journey_id"] == "journey-a")
    row["duration_minutes"] = 0
    regressed = tmp_path / "silver-regressed-duration" / "departure_year=2026" / "departure_month=11"
    regressed.mkdir(parents=True)
    pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), regressed / "data.parquet")

    report = quality.check(
        duck,
        bronze_glob=bronze_glob,
        silver_glob=str(tmp_path / "silver-regressed-duration" / "**" / "*.parquet"),
    )
    assert "impossible duration after the fix" in names(list(report.violations))


def test_negative_v1_transfers_are_rejected(tmp_path: Path, duck) -> None:
    root = tmp_path / "negative-transfers"
    write_bronze(root / "day=01", [v1_row(transfers=-2)], schema_version=1)
    source = str(root / "**" / "*.parquet")
    built = unchecked(source, tmp_path / "silver-negative-transfers")
    assert "negative transfers_actual" in names(violations_for(duck, built, source))


def test_duplicate_share_is_enforced(tmp_path: Path, monkeypatch, duck) -> None:
    from tpm_analytics.silver import constants

    monkeypatch.setattr(constants, "MAX_DUPLICATE_ABSOLUTE", 0)
    monkeypatch.setattr(constants, "MAX_DUPLICATE_SHARE", 0.0)
    root = tmp_path / "too-many-duplicates"
    write_bronze(root / "day=01", [bronze_row(), bronze_row()], schema_version=2)
    with pytest.raises(quality.QualityError, match="too many duplicates removed"):
        run_build(str(root / "**" / "*.parquet"), tmp_path / "silver-too-many-duplicates")


def test_duplicate_violation_catches_duplicates_across_partitions(
    tmp_path: Path, build, bronze_glob: str, duck
) -> None:
    """Partition-scoped hash-filtered duplicate detection sums across partitions and ranks globally."""
    built: Built = build()
    target_root = tmp_path / "silver-dup-part"
    for index, source_file in enumerate(sorted(built.target.glob("departure_year=*/departure_month=*/*.parquet"))):
        rel = source_file.relative_to(built.target)
        dest = target_root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        table = pq.read_table(source_file)
        rows = table.to_pylist()
        if index == 0:
            # Earlier partition: 1 extra row (n=2)
            rows.append(dict(rows[0]))
        else:
            # Later partition: 3 extra rows (n=4) so global top-3 puts n=4 before n=2
            rows.extend(dict(rows[0]) for _ in range(3))
        pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), dest)

    report = quality.check(duck, bronze_glob=bronze_glob, silver_glob=str(target_root / "**" / "*.parquet"))
    dup_violations = [v for v in report.violations if v.check == "duplicate observations"]
    assert len(dup_violations) == 1
    assert "4 extra rows" in dup_violations[0].detail
    # Highest multiplicity (4) appears first in the sample regardless of partition order.
    assert dup_violations[0].detail.index(", 4)") < dup_violations[0].detail.index(", 2)")
    temp_tables = {row[0] for row in duck.execute("SHOW TABLES").fetchall()}
    assert "_dup_check_hashes" not in temp_tables


def test_departure_date_mismatch_against_departure_planned_is_rejected(
    tmp_path: Path, build, bronze_glob: str, duck
) -> None:
    """A row whose departure_date disagrees with Berlin(departure_planned) fails ROW_CHECKS."""
    built: Built = build()
    target_root = tmp_path / "silver-dep-mismatch"
    for source_file in built.target.glob("departure_year=*/departure_month=*/*.parquet"):
        rel = source_file.relative_to(built.target)
        dest = target_root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        table = pq.read_table(source_file)
        rows = table.to_pylist()
        if "departure_month=11" in str(rel):
            rows[0]["departure_date"] = rows[0]["departure_date"].replace(day=1)
        pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), dest)

    report = quality.check(duck, bronze_glob=bronze_glob, silver_glob=str(target_root / "**" / "*.parquet"))
    assert "departure_date does not match departure_planned" in names(list(report.violations))
