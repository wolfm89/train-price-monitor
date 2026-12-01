"""Run the bronze → silver transform with DuckDB.

The transform is one deterministic SQL statement (``sql/silver.sql``); this module supplies the
session settings, resolves the input glob, and exposes the result as a :class:`BuildStats`.

A build writes into a hidden sibling directory, verifies it, and only then renames it into place.
A rejected build therefore never leaves a plausible-looking target behind, and a retry into the
same path is possible as long as no earlier build succeeded there.
"""

import argparse
import contextlib
import json
import logging
import shutil
import sys
import time
from collections.abc import Sequence
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import cast
from uuid import uuid4

import duckdb

from tpm_analytics.silver import constants, quality
from tpm_analytics.silver._duck import (
    DEFAULT_MAX_TEMP_SIZE,
    DEFAULT_MEMORY_LIMIT,
    DEFAULT_THREADS,
    S3Secret,
    asset_dir,
    connect,
    metadata_cache,
    peak_rss_mib,
    read_parquet,
    scalar,
    sql_string,
)
from tpm_analytics.silver.models import BuildStats

LOGGER = logging.getLogger(__name__)

# Columns introduced by schema v2. A corpus that predates v2 has none of them, and union_by_name
# cannot invent a column that exists in no file, so the source expression adds them as typed NULLs.
V2_COLUMN_DEFAULTS: frozendict[str, str] = frozendict(
    {
        "train_numbers": "CAST(NULL AS VARCHAR)",
        "load_factor_ordinal": "CAST(NULL AS INTEGER)",
        "journey_id": "CAST(NULL AS VARCHAR)",
        "schema_version": "CAST(NULL AS INTEGER)",
        "source_profile": "CAST(NULL AS VARCHAR)",
        "query_mode": "CAST(NULL AS VARCHAR)",
    }
)


class EmptyCorpusError(ValueError):
    """Raised when the source glob matches no rows at all."""


class UnsupportedLocationError(ValueError):
    """Raised for an S3 or other URI, which this build does not support yet."""


def local_path(value: str | Path, *, role: str) -> Path:
    """Reject URIs so a future S3 caller cannot silently write into a local ``s3:/`` directory."""
    text = str(value)
    if "://" in text:
        raise UnsupportedLocationError(
            f"{role} {text!r} is a URI; silver builds only support local paths until the S3 writer lands"
        )
    return Path(text)


def bronze_source(connection: duckdb.DuckDBPyConnection, bronze_glob: str | Sequence[str]) -> str:
    """Return a table expression over the bronze glob that always has the full v2 schema."""
    source = read_parquet(bronze_glob)
    columns = {row[0] for row in connection.execute(f"DESCRIBE SELECT * FROM {source}").fetchall()}
    missing = {name: expression for name, expression in V2_COLUMN_DEFAULTS.items() if name not in columns}
    if not missing:
        return source
    projection = ", ".join(f"{expression} AS {name}" for name, expression in missing.items())
    return f"(SELECT *, {projection} FROM {source})"


def render_sql(
    sql_path: Path,
    *,
    bronze_source_sql: str,
    stations_path: Path,
    target: Path,
    dedupe_keys_sql: str | None = None,
) -> str:
    """Substitute the placeholders in ``silver.sql``."""
    dedupe_key = ", ".join(constants.DEDUPE_KEY)
    default_dedupe_keys = f"SELECT hash({dedupe_key}) AS key_hash FROM normalised GROUP BY ALL HAVING count(*) > 1"
    replacements = {
        "{{BRONZE_SOURCE}}": bronze_source_sql,
        "{{STATIONS_PATH}}": sql_string(stations_path.as_posix()),
        "{{TARGET}}": sql_string(target.as_posix()),
        "{{TIMETABLE_BOUNDARY}}": constants.TIMETABLE_BOUNDARY,
        "{{TIMETABLE_PREVIOUS}}": constants.TIMETABLE_PREVIOUS,
        "{{TIMETABLE_CURRENT}}": constants.TIMETABLE_CURRENT,
        "{{DENSE_ERA_CUTOFF}}": constants.DENSE_ERA_CUTOFF,
        "{{OBSERVATION_ERA_CUTOFF}}": constants.OBSERVATION_ERA_CUTOFF,
        "{{QUARANTINE_PREDICATE}}": constants.QUARANTINE_PREDICATE,
        "{{DEDUPE_KEY}}": dedupe_key,
        "{{DEDUPE_KEYS_SOURCE}}": dedupe_keys_sql or default_dedupe_keys,
    }
    sql = sql_path.read_text(encoding="utf-8")
    for placeholder, value in replacements.items():
        sql = sql.replace(placeholder, value)
    return sql


def _build_dedupe_keys(
    connection: duckdb.DuckDBPyConnection,
    valid_source_sql: str,
    observed_months: Sequence[datetime],
    *,
    has_null_observed: bool,
    count_exact: bool,
) -> int:
    """Materialise ``_silver_dedupe_keys`` one observed month at a time and count exact duplicates.

    ``observed_at`` is part of ``DEDUPE_KEY``, so identical rows always fall in the same calendar
    month. Scanning one month at a time bounds peak RAM to a single month (zero spill) instead of
    building a corpus-wide 100M+ row hash aggregate, and row-group pruning keeps each file read
    to the month(s) it actually overlaps.
    """
    key_exprs = [
        "COALESCE(NULLIF(train_numbers, ''), train_number)" if name == "train_numbers" else name
        for name in constants.DEDUPE_KEY
    ]
    key_hash_sql = f"hash({', '.join(key_exprs)})"
    key_select_sql = ", ".join(
        "COALESCE(NULLIF(train_numbers, ''), train_number) AS train_numbers" if name == "train_numbers" else name
        for name in constants.DEDUPE_KEY
    )

    slices = [
        f"observed_at >= TIMESTAMP '{month.isoformat(sep=' ')}' "
        f"AND observed_at < TIMESTAMP '{month.isoformat(sep=' ')}' + INTERVAL 1 MONTH"
        for month in observed_months
    ]
    if has_null_observed:
        slices.append("observed_at IS NULL")

    connection.execute("CREATE OR REPLACE TEMP TABLE _silver_dedupe_keys_raw (key_hash UBIGINT)")
    expected_duplicates = 0
    try:
        for where_clause in slices:
            connection.execute(
                "CREATE OR REPLACE TEMP TABLE _month_dup_hashes AS "
                f"SELECT {key_hash_sql} AS key_hash FROM {valid_source_sql} "
                f"WHERE {where_clause} GROUP BY 1 HAVING count(*) > 1"
            )
            if scalar(connection, "SELECT count(*) FROM _month_dup_hashes") == 0:
                continue
            connection.execute("INSERT INTO _silver_dedupe_keys_raw SELECT key_hash FROM _month_dup_hashes")
            if count_exact:
                expected_duplicates += scalar(
                    connection,
                    "SELECT coalesce(sum(n - 1), 0) FROM ("
                    f"SELECT {key_select_sql}, count(*) AS n FROM {valid_source_sql} s "
                    f"SEMI JOIN _month_dup_hashes d ON {key_hash_sql} = d.key_hash "
                    f"WHERE {where_clause} GROUP BY ALL HAVING count(*) > 1)",
                )
        connection.execute(
            "CREATE OR REPLACE TEMP TABLE _silver_dedupe_keys AS SELECT DISTINCT key_hash FROM _silver_dedupe_keys_raw"
        )
    finally:
        with contextlib.suppress(duckdb.Error):
            connection.execute("DROP TABLE IF EXISTS _month_dup_hashes")
        with contextlib.suppress(duckdb.Error):
            connection.execute("DROP TABLE IF EXISTS _silver_dedupe_keys_raw")
    return expected_duplicates


def parse_copy_stats(
    column_names: Sequence[str],
    written: Sequence[Sequence[object]],
) -> tuple[int, int]:
    """Read rows and partition count from a ``COPY … RETURN_STATS`` result.

    Parsed by column name: the result is a seven-column internal contract and a future release
    could insert a column without notice.
    """
    try:
        count_at = column_names.index("count")
        partition_at = column_names.index("partition_keys")
    except ValueError as error:
        raise RuntimeError(f"unexpected COPY RETURN_STATS columns: {column_names}") from error
    rows_out = sum(int(cast("int | str", row[count_at])) for row in written)
    partitions = len({tuple(sorted(cast("dict[str, object]", row[partition_at]).items())) for row in written})
    return rows_out, partitions


def run_build(
    source: str | Sequence[str],
    target: str | Path,
    *,
    sql_path: Path | None = None,
    stations_path: Path | None = None,
    temp_directory: Path | None = None,
    threads: int = DEFAULT_THREADS,
    memory_limit: str = DEFAULT_MEMORY_LIMIT,
    max_temp_size: str = DEFAULT_MAX_TEMP_SIZE,
    verify: bool = True,
    s3: S3Secret | None = None,
) -> BuildStats:
    """Build silver from ``source`` into the new directory ``target``."""
    started = time.perf_counter()
    if isinstance(source, str) and "://" in source and not (source.startswith("s3://") and s3 is not None):
        raise UnsupportedLocationError(
            f"source {source!r} is a URI; pass S3 credentials to read from s3:// or use a local path"
        )
    if not isinstance(source, str):
        if not source:
            raise EmptyCorpusError("no source files given")
        for item in source:
            if "://" in item and not (item.startswith("s3://") and s3 is not None):
                raise UnsupportedLocationError(f"source file {item!r} is a URI; pass S3 credentials to read from s3://")
    sql_path = Path(sql_path) if sql_path is not None else asset_dir("sql") / "silver.sql"
    stations_path = Path(stations_path) if stations_path is not None else asset_dir("data") / "stations.json"
    final_target = local_path(target, role="target")
    if final_target.exists():
        raise FileExistsError(f"target {final_target} already exists; silver builds never overwrite")

    # Write to a hidden sibling first: a rejected build must not leave a target that looks usable.
    partial = final_target.parent / f".{final_target.name}.partial-{uuid4().hex[:8]}"
    owns_temp_dir = temp_directory is None
    temp_dir = temp_directory if temp_directory is not None else final_target.parent / f".duckdb-tmp-{uuid4().hex[:8]}"
    temp_dir.mkdir(parents=True, exist_ok=True)

    connection: duckdb.DuckDBPyConnection | None = None
    try:
        connection = connect(
            temp_directory=temp_dir,
            threads=threads,
            memory_limit=memory_limit,
            max_temp_size=max_temp_size,
            secret=s3,
        )
        with metadata_cache(connection):
            source_sql = bronze_source(connection, source)
            scan_started = time.perf_counter()
            # One scan: count(*), quarantine count and the distinct observed months for month-by-month
            # deduplication, so we never run a corpus-wide 100M+ row hash aggregate.
            counts = connection.execute(
                "SELECT "
                "count(*), "
                f"count(*) FILTER (WHERE COALESCE({constants.QUARANTINE_PREDICATE}, FALSE)), "
                "list(DISTINCT date_trunc('month', observed_at) ORDER BY date_trunc('month', observed_at)) "
                f"FILTER (WHERE NOT COALESCE({constants.QUARANTINE_PREDICATE}, FALSE) AND observed_at IS NOT NULL), "
                "coalesce(bool_or(observed_at IS NULL) "
                f"FILTER (WHERE NOT COALESCE({constants.QUARANTINE_PREDICATE}, FALSE)), FALSE) "
                f"FROM {source_sql}"
            ).fetchone()
            if counts is None:
                raise RuntimeError("source count returned no row")
            rows_in, quarantined_rows = int(counts[0]), int(counts[1])
            observed_months = tuple(counts[2] or ())
            has_null_observed = bool(counts[3])
            scan_seconds = round(time.perf_counter() - scan_started, 3)
            if rows_in == 0:
                raise EmptyCorpusError(f"source {source!r} matched no rows")
            valid_rows_in = rows_in - quarantined_rows
            LOGGER.info(
                "build scan rows_in=%s quarantined=%s months=%s scan_seconds=%s peak_rss_mb=%s",
                rows_in,
                quarantined_rows,
                len(observed_months),
                scan_seconds,
                peak_rss_mib(),
            )
            if valid_rows_in == 0:
                raise quality.QualityError(
                    [
                        quality.Violation(
                            "no rows left after quarantine",
                            f"{quarantined_rows} of {rows_in} rows quarantined",
                        )
                    ]
                )
            if verify and (violation := quality.quarantine_violation(quarantined_rows)) is not None:
                raise quality.QualityError([violation])
            valid_source_sql = (
                f"(SELECT * FROM {source_sql} WHERE NOT COALESCE({constants.QUARANTINE_PREDICATE}, FALSE))"
            )
            dedupe_started = time.perf_counter()
            expected_duplicates = _build_dedupe_keys(
                connection,
                valid_source_sql,
                observed_months,
                has_null_observed=has_null_observed,
                count_exact=verify,
            )
            dedupe_seconds = round(time.perf_counter() - dedupe_started, 3)
            LOGGER.info(
                "build dedupe slices=%s expected_duplicates=%s dedupe_seconds=%s peak_rss_mb=%s",
                len(observed_months) + int(has_null_observed),
                expected_duplicates,
                dedupe_seconds,
                peak_rss_mib(),
            )
            copy_started = time.perf_counter()
            try:
                result = connection.execute(
                    render_sql(
                        sql_path,
                        bronze_source_sql=source_sql,
                        stations_path=stations_path,
                        target=partial,
                        dedupe_keys_sql="SELECT key_hash FROM _silver_dedupe_keys",
                    )
                )
                column_names = [column[0] for column in (result.description or [])]
                written = result.fetchall()
            finally:
                with contextlib.suppress(duckdb.Error):
                    connection.execute("DROP TABLE IF EXISTS _silver_dedupe_keys")
            copy_seconds = round(time.perf_counter() - copy_started, 3)
        rows_out, partitions = parse_copy_stats(column_names, written)
        if rows_out > valid_rows_in:
            raise quality.QualityError(
                [
                    quality.Violation(
                        "row accounting",
                        f"{rows_out} written from {valid_rows_in} eligible rows",
                    )
                ]
            )
        duplicates_removed = valid_rows_in - rows_out
        LOGGER.info(
            "build copy rows_out=%s duplicates_removed=%s partitions=%s copy_seconds=%s peak_rss_mb=%s",
            rows_out,
            duplicates_removed,
            partitions,
            copy_seconds,
            peak_rss_mib(),
        )
        silver_glob = str(partial / "**" / "*.parquet")
        allowed = max(constants.MAX_DUPLICATE_ABSOLUTE, int(valid_rows_in * constants.MAX_DUPLICATE_SHARE))
        if verify and duplicates_removed > allowed:
            raise quality.QualityError(
                [
                    quality.Violation(
                        "too many duplicates removed",
                        f"{duplicates_removed} of {valid_rows_in} eligible rows; the dedupe key may be too coarse",
                    )
                ]
            )
        if verify and expected_duplicates != duplicates_removed:
            raise quality.QualityError(
                [
                    quality.Violation(
                        "removed rows != duplicate rows",
                        f"{duplicates_removed} removed, {expected_duplicates} duplicates in bronze",
                    )
                ]
            )
        if verify:
            quality_started = time.perf_counter()
            report = quality.check(
                connection,
                bronze_glob=source,
                silver_glob=silver_glob,
                bronze_rows=rows_in,
                expected_rows=rows_out,
                quarantined_rows=quarantined_rows,
            )
            quality_seconds = round(time.perf_counter() - quality_started, 3)
            violations = list(report.violations)
            if report.rows != rows_out:
                violations.append(quality.Violation("writer count != gate count", f"{rows_out} != {report.rows}"))
            on_disk = len(list(partial.glob("departure_year=*/departure_month=*")))
            if on_disk != partitions:
                violations.append(quality.Violation("partition count != directories", f"{partitions} != {on_disk}"))
            peak_rss_mb = peak_rss_mib()
            LOGGER.info(
                "build quality violations=%s quality_seconds=%s peak_rss_mb=%s",
                len(violations),
                quality_seconds,
                peak_rss_mb,
            )
            quality.raise_for_violations(violations)
            LOGGER.info(
                "build verified rows_out=%s duplicates_removed=%s quarantined_rows=%s partitions=%s "
                "dedupe_seconds=%s copy_seconds=%s quality_seconds=%s peak_rss_mb=%s",
                rows_out,
                duplicates_removed,
                quarantined_rows,
                partitions,
                dedupe_seconds,
                copy_seconds,
                quality_seconds,
                peak_rss_mb,
            )
        # Close the engine before touching the directory tree: Windows keeps a handle on open files.
        connection.close()
        connection = None
        partial.rename(final_target)
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    finally:
        if connection is not None:
            connection.close()
        if owns_temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)

    return BuildStats(
        source=source if isinstance(source, str) else f"{len(source)} files",
        source_files=() if isinstance(source, str) else tuple(source),
        target=str(final_target),
        rows_in=rows_in,
        rows_out=rows_out,
        duplicates_removed=duplicates_removed,
        quarantined_rows=quarantined_rows,
        partitions=partitions,
        duration_seconds=round(time.perf_counter() - started, 3),
        verified=verify,
    )


def main(argv: list[str] | None = None) -> int:
    """Run the command-line entry point."""
    parser = argparse.ArgumentParser(
        prog="python -m tpm_analytics.silver.build",
        description="Build the silver layer from a bronze Parquet glob.",
    )
    parser.add_argument("--source", required=True, help="bronze glob, e.g. '/data/prices/**/*.parquet'")
    parser.add_argument("--target", required=True, help="new output directory (must not exist)")
    parser.add_argument("--sql", type=Path, default=None, help="override sql/silver.sql")
    parser.add_argument("--stations", type=Path, default=None, help="override data/stations.json")
    parser.add_argument("--temp-directory", type=Path, default=None, help="DuckDB spill directory")
    parser.add_argument("--threads", type=int, default=DEFAULT_THREADS)
    parser.add_argument("--memory-limit", default=DEFAULT_MEMORY_LIMIT)
    parser.add_argument("--max-temp-size", default=DEFAULT_MAX_TEMP_SIZE)
    parser.add_argument("--no-verify", action="store_true", help="skip the quality gate (debug only)")
    args = parser.parse_args(argv)

    if args.no_verify:
        print("warning: quality gate disabled (--no-verify); this output is not publishable", file=sys.stderr)

    try:
        stats = run_build(
            args.source,
            args.target,
            sql_path=args.sql,
            stations_path=args.stations,
            temp_directory=args.temp_directory,
            threads=args.threads,
            memory_limit=args.memory_limit,
            max_temp_size=args.max_temp_size,
            verify=not args.no_verify,
        )
    except (
        EmptyCorpusError,
        FileExistsError,
        OSError,
        quality.QualityError,
        UnsupportedLocationError,
        duckdb.Error,
    ) as error:
        print(f"error: silver build of {args.source} -> {args.target} failed: {error}", file=sys.stderr)
        return 2

    print(json.dumps(asdict(stats), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
