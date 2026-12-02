"""Evaluation-block SQL helpers, outcome-free QA gate and artifact writer.

An evaluation block builds a fixed population of later snapshots with the training feature spec,
chains and next-day labels, then stops. This module owns the block-specific filters, the day-level
QA gate (which reads scrape timestamps only, never fares or labels) and the manifest writer so
``dataset.py`` stays focused on the shared panel views.
"""

import hashlib
import itertools
import json
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from datetime import time as dt_time
from pathlib import Path
from typing import Any

import duckdb

from tpm_analytics import calendar
from tpm_analytics.silver._duck import sql_string
from tpm_analytics.training.blocks import MATURITY_HOURS, EvalBlock
from tpm_analytics.training.chains import ChainStats
from tpm_analytics.training.config import TrainingConfig
from tpm_analytics.training.features import FeatureSpec, column_roles

BLOCK_AUDIT_COLUMNS = (
    "schema_version",
    "source_profile",
    "source_era",
    "history_crosses_source",
    "history_first_era",
)
QA_METRIC_DEFINITION = (
    "distinct silver (route_id, departure_date, observed_at) per UTC day with observed_at < departure_planned"
)


def dataset_code_hash() -> str:
    """SHA-256 of the training dataset code, calendar data and lockfile."""
    root = Path(__file__).resolve().parents[1]
    excluded = {
        "backtest.py",
        "cli.py",
        "model.py",
        "protocol.py",
        "report.py",
        "scoring.py",
        "selection.py",
        "statistics.py",
        "study.py",
        "__init__.py",
    }
    files = sorted(path for path in (root / "training").glob("*.py") if path.name not in excluded)
    files.extend((root / "calendar.py", root / "silver" / "_duck.py"))
    files.append(root / "data" / "calendar.json")
    lock = root.parent.parent / "uv.lock"
    if lock.is_file():
        files.append(lock)
    digest = hashlib.sha256()
    for path in files:
        digest.update(path.relative_to(root.parent.parent).as_posix().encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _scalar(connection: duckdb.DuckDBPyConnection, query: str) -> int:
    row = connection.execute(query).fetchone()
    if row is None or row[0] is None:
        return 0
    return int(row[0])


def _dict_rows(connection: duckdb.DuckDBPyConnection, query: str) -> list[dict[str, Any]]:
    cursor = connection.execute(query)
    names = [column[0] for column in cursor.description or ()]
    return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def utc_sql(value: datetime) -> str:
    """Render a UTC datetime as a naive timestamp literal matching ``observed_at``."""
    return value.astimezone(UTC).replace(tzinfo=None).isoformat(sep=" ")


def effective_maturity_hours(check_max_hours: int) -> int:
    """Upper horizon needed for all next-day and diagnostic check windows (at least 28 h)."""
    return max(MATURITY_HOURS, check_max_hours)


def effective_label_end(block: EvalBlock, observed_end: datetime, check_max_hours: int) -> datetime:
    """Earliest UTC timestamp by which every snapshot in the block has a mature check window."""
    maturity = observed_end + timedelta(hours=effective_maturity_hours(check_max_hours))
    if block.departure_end is not None:
        departure_cap = datetime.combine(block.departure_end + timedelta(days=1), dt_time.min, tzinfo=UTC)
        return min(maturity, departure_cap)
    return maturity


def block_snapshot_predicate(block: EvalBlock, *, observed_end: datetime | None = None) -> str:
    """SQL predicate for the rows a block takes as snapshots: its population, not its history."""
    end = observed_end or block.observed_end
    clauses = [
        f"observed_at >= TIMESTAMP '{utc_sql(block.observed_start)}'",
        f"observed_at < TIMESTAMP '{utc_sql(end)}'",
        f"coalesce(schema_version, 1) = {block.schema_version}",
    ]
    if block.source_profile is not None:
        clauses.append(f"source_profile = '{block.source_profile}'")
    if block.departure_start is not None:
        clauses.append(f"departure_date >= DATE '{block.departure_start.isoformat()}'")
    if block.departure_end is not None:
        clauses.append(f"departure_date <= DATE '{block.departure_end.isoformat()}'")
    return "(" + " AND ".join(clauses) + ")"


def block_exclusion_predicate(block: EvalBlock) -> str:
    """SQL predicate for the rows other builds must exclude (covers any QA extension window)."""
    return block_snapshot_predicate(block, observed_end=block.exclusion_end())


def block_departure_range(
    block: EvalBlock, max_hours_to_departure: int, *, observed_end: datetime | None = None
) -> tuple[date, date]:
    """Departure dates that can hold a block snapshot inside the label domain (with a day of slack)."""
    end = observed_end or block.observed_end
    low = block.departure_start or block.observed_start.date()
    high = block.departure_end or ((end + timedelta(hours=max_hours_to_departure)).date() + timedelta(days=1))
    return low, high


def block_source_filter(
    block: EvalBlock,
    excluded_blocks: tuple[EvalBlock, ...],
    label_max_hours: int,
    check_max_hours: int,
    *,
    observed_end: datetime | None = None,
) -> str:
    """Rows a block build may read: its departures, nothing after label maturity, no reserved rows.

    History is every earlier row of the same departures, in any era. Rows observed after
    ``observed_end + maturity`` are never read, and the snapshot population (through any QA
    extension window) of every excluded reserved block is excluded.
    """
    end = observed_end or block.observed_end
    low, high = block_departure_range(block, label_max_hours, observed_end=end)
    maturity = end + timedelta(hours=effective_maturity_hours(check_max_hours))
    exclusions = "".join(f" AND NOT {block_exclusion_predicate(other)}" for other in excluded_blocks)
    return (
        f"departure_date BETWEEN DATE '{low.isoformat()}' AND DATE '{high.isoformat()}' "
        f"AND observed_at < TIMESTAMP '{utc_sql(maturity)}'{exclusions}"
    )


def source_max_observed_at(connection: duckdb.DuckDBPyConnection, source_sql: str, block: EvalBlock) -> datetime | None:
    """Latest ``observed_at`` in the source matching the block's schema and source profile."""
    clauses = ["observed_at < departure_planned", f"coalesce(schema_version, 1) = {block.schema_version}"]
    if block.source_profile is not None:
        clauses.append(f"source_profile = '{block.source_profile}'")
    row = connection.execute(f"SELECT max(observed_at) FROM {source_sql} WHERE {' AND '.join(clauses)}").fetchone()
    if row is None or row[0] is None:
        return None
    return _as_utc(row[0])


def count_excluded_source_rows(
    connection: duckdb.DuckDBPyConnection,
    source_sql: str,
    block: EvalBlock,
    excluded_blocks: tuple[EvalBlock, ...],
    label_max_hours: int,
    check_max_hours: int,
    *,
    observed_end: datetime,
) -> int:
    """Count rows before label maturity of this block's departures that an exclusion would drop."""
    if not excluded_blocks:
        return 0
    low, high = block_departure_range(block, label_max_hours, observed_end=observed_end)
    maturity = observed_end + timedelta(hours=effective_maturity_hours(check_max_hours))
    excluded_any = " OR ".join(block_exclusion_predicate(other) for other in excluded_blocks)
    return _scalar(
        connection,
        f"""
        SELECT count(*) FROM {source_sql}
        WHERE departure_date BETWEEN DATE '{low.isoformat()}' AND DATE '{high.isoformat()}'
          AND observed_at < TIMESTAMP '{utc_sql(maturity)}'
          AND observed_at < departure_planned
          AND ({excluded_any})
        """,
    )


def check_block_era(
    connection: duckdb.DuckDBPyConnection,
    source_sql: str,
    block: EvalBlock,
    excluded_blocks: tuple[EvalBlock, ...],
    label_max_hours: int,
    check_max_hours: int,
    *,
    observed_end: datetime,
    error_type: type[Exception] = RuntimeError,
) -> None:
    """Every row in the block's snapshot and check-target windows must belong to its era."""
    low, high = block_departure_range(block, label_max_hours, observed_end=observed_end)
    maturity = observed_end + timedelta(hours=effective_maturity_hours(check_max_hours))
    exclusions = "".join(f" AND NOT {block_exclusion_predicate(other)}" for other in excluded_blocks)
    in_window = (
        f"observed_at >= TIMESTAMP '{utc_sql(block.observed_start)}' "
        f"AND observed_at < TIMESTAMP '{utc_sql(maturity)}' "
        f"AND departure_date BETWEEN DATE '{low.isoformat()}' AND DATE '{high.isoformat()}' "
        f"AND observed_at < departure_planned{exclusions}"
    )
    wrong_era = (
        "coalesce(schema_version, 1) <> 2 OR journey_id IS NULL"
        if block.schema_version == 2
        else "coalesce(schema_version, 1) <> 1 OR journey_id IS NOT NULL"
    )
    era_rows = _scalar(connection, f"SELECT count(*) FROM {source_sql} WHERE {in_window} AND ({wrong_era})")
    if era_rows:
        raise error_type(
            f"{era_rows} rows in block {block.name} are not schema {block.schema_version}; "
            "a block takes snapshots and checks from one era only"
        )
    if block.source_profile is not None:
        source_rows = _scalar(
            connection,
            f"SELECT count(*) FROM {source_sql} WHERE {in_window} "
            f"AND source_profile IS DISTINCT FROM '{block.source_profile}'",
        )
        if source_rows:
            raise error_type(f"{source_rows} rows in block {block.name} are not from source {block.source_profile}")


@dataclass(frozen=True)
class BlockQAResult:
    """Outcome-free daily scrape QA, effective window end and label-maturity status."""

    effective_observed_end: datetime
    effective_label_end: datetime
    source_max_observed_at: datetime | None
    labels_complete: bool
    daily: list[dict[str, Any]]
    qa: dict[str, Any] | None


def _utc_days(start: datetime, end: datetime) -> list[tuple[date, datetime, datetime]]:
    """Every UTC calendar day intersecting ``[start, end)`` with its clamped active interval."""
    start_utc = _as_utc(start)
    end_utc = _as_utc(end)
    cursor = start_utc.date()
    last = (end_utc - timedelta(microseconds=1)).date()
    days: list[tuple[date, datetime, datetime]] = []
    while cursor <= last:
        day_start = max(start_utc, datetime.combine(cursor, dt_time.min, tzinfo=UTC))
        day_end = min(end_utc, datetime.combine(cursor + timedelta(days=1), dt_time.min, tzinfo=UTC))
        days.append((cursor, day_start, day_end))
        cursor += timedelta(days=1)
    return days


def evaluate_block_qa(
    connection: duckdb.DuckDBPyConnection,
    source_sql: str,
    block: EvalBlock,
    *,
    check_max_hours: int = MATURITY_HOURS,
) -> BlockQAResult:
    """Evaluate per-day scrape coverage and window extension without reading any fare or label."""
    block.validate()
    window_limit = block.exclusion_end()
    predicate = block_snapshot_predicate(block, observed_end=window_limit)
    rows = connection.execute(
        f"""
        WITH scrapes AS (
            SELECT DISTINCT route_id, departure_date, observed_at
            FROM {source_sql}
            WHERE {predicate} AND observed_at < departure_planned
        )
        SELECT CAST(observed_at AS DATE) AS day, observed_at, count(*) AS targets
        FROM scrapes
        GROUP BY 1, 2
        ORDER BY 1, 2
        """
    ).fetchall()
    by_day: dict[date, int] = {}
    all_instants: list[datetime] = []
    for day_val, observed_at, targets in rows:
        ts = _as_utc(observed_at)
        by_day[day_val] = by_day.get(day_val, 0) + int(targets)
        all_instants.append(ts)

    src_max = source_max_observed_at(connection, source_sql, block)
    # Continuous gap intervals across [observed_start, window_limit) so outages spanning UTC midnight
    # are measured at their full duration instead of being halved at 00:00 UTC.
    anchors = [_as_utc(block.observed_start), *all_instants, _as_utc(window_limit)]
    gaps = list(itertools.pairwise(anchors))
    uncovered_tail = src_max is None or src_max < _as_utc(window_limit)

    daily: list[dict[str, Any]] = []
    for day_val, day_start, day_end in _utc_days(block.observed_start, window_limit):
        scrapes = by_day.get(day_val, 0)
        max_gap_h = 0.0
        for gap_start, gap_end in gaps:
            if gap_start < day_end and gap_end > day_start:
                if uncovered_tail and gap_end == _as_utc(window_limit):
                    effective_gap = (day_end - max(gap_start, day_start)).total_seconds() / 3600.0
                else:
                    effective_gap = (gap_end - gap_start).total_seconds() / 3600.0
                if effective_gap > max_gap_h:
                    max_gap_h = effective_gap
        covered = src_max is not None and src_max >= day_end
        window = "nominal" if day_start < block.observed_end else "extension"
        item: dict[str, Any] = {
            "day": day_val.isoformat(),
            "start": day_start.isoformat(),
            "end": day_end.isoformat(),
            "window": window,
            "covered": covered,
            "target_scrapes": scrapes,
            "max_gap_hours": round(max_gap_h, 3),
        }
        if block.qa is not None:
            item["passes"] = bool(
                scrapes >= block.qa.min_target_scrapes_per_day and max_gap_h <= block.qa.max_outage_hours
            )
        daily.append(item)

    if block.qa is None:
        effective_end = block.observed_end
        for item in daily:
            item["included"] = True
        qa_summary: dict[str, Any] | None = None
    else:
        nominal = [item for item in daily if item["window"] == "nominal"]
        extension = [item for item in daily if item["window"] == "extension"]
        active = list(nominal)
        effective_end = block.observed_end
        # Each failing covered day extends effective_observed_end by one day (up to extend_until)
        # until passing_days reaches len(nominal); uncovered future days never trigger speculative extensions.
        while extension:
            passing_now = sum(1 for item in active if item["passes"])
            failing_covered_now = sum(1 for item in active if item["covered"] and not item["passes"])
            if passing_now >= len(nominal) or len(active) >= len(nominal) + failing_covered_now:
                break
            extra = extension.pop(0)
            active.append(extra)
            effective_end = datetime.fromisoformat(extra["end"])
        included_days = {item["day"] for item in active}
        for item in daily:
            item["included"] = item["day"] in included_days
        passing_days = sum(1 for item in active if item["passes"])
        covered_days = sum(1 for item in active if item["covered"])
        failing_covered_days = sum(1 for item in active if item["covered"] and not item["passes"])
        uncovered_days = len(active) - covered_days
        failing_days = len(active) - passing_days
        extended_days = len(active) - len(nominal)
        window_covered = src_max is not None and src_max >= effective_end
        qa_summary = {
            "metric_definition": QA_METRIC_DEFINITION,
            "nominal_days": len(nominal),
            "active_days": len(active),
            "extended_days": extended_days,
            "covered_days": covered_days,
            "uncovered_days": uncovered_days,
            "passing_days": passing_days,
            "failing_covered_days": failing_covered_days,
            "failing_days": failing_days,
            "min_passing_days": block.qa.min_passing_days,
            "effective_observed_end": effective_end.isoformat(),
            "window_covered": window_covered,
            "passes": bool(passing_days >= block.qa.min_passing_days and window_covered),
        }

    label_end = effective_label_end(block, effective_end, check_max_hours)
    labels_complete = src_max is not None and src_max >= label_end
    return BlockQAResult(
        effective_observed_end=effective_end,
        effective_label_end=label_end,
        source_max_observed_at=src_max,
        labels_complete=labels_complete,
        daily=daily,
        qa=qa_summary,
    )


def block_summary(
    connection: duckdb.DuckDBPyConnection,
    block: EvalBlock,
    label_hours: tuple[int, int],
    *,
    sampled: bool = False,
    error_type: type[Exception] = RuntimeError,
) -> dict[str, Any]:
    """Counts every block reports; outcome statistics only for development blocks.

    The floors count eligible rows inside the block's evaluation domain only, and every band that
    starts inside it must reach the per-band floor; a band with no rows fails.
    """
    totals = connection.execute(
        """
        SELECT
            count(*),
            count(*) FILTER (WHERE eligible),
            count(*) FILTER (WHERE label_observed),
            count(DISTINCT series_key),
            count(DISTINCT (route_id, departure_date)),
            count(DISTINCT departure_date),
            avg(CASE WHEN history_crosses_source THEN 1.0 ELSE 0.0 END),
            min(snapshot_at),
            max(snapshot_at)
        FROM sampled
        """
    ).fetchone()
    if totals is None:
        raise error_type("block summary returned no row")
    bands = _dict_rows(
        connection,
        """
        SELECT
            ttd_band AS band,
            count(*) AS rows,
            count(*) FILTER (WHERE eligible) AS eligible,
            count(*) FILTER (WHERE label_observed) AS labelled,
            count(DISTINCT departure_date) FILTER (WHERE eligible) AS departure_dates,
            avg(CASE WHEN history_crosses_source THEN 1.0 ELSE 0.0 END) AS history_crosses_source_share
        FROM sampled
        GROUP BY 1
        ORDER BY 1
        """,
    )
    summary: dict[str, Any] = {
        "rows": int(totals[0]),
        "eligible": int(totals[1]),
        "labelled": int(totals[2]),
        "series": int(totals[3]),
        "route_days": int(totals[4]),
        "departure_dates": int(totals[5]),
        "history_crosses_source_share": None if totals[6] is None else float(totals[6]),
        "history_first_eras": _dict_rows(
            connection,
            "SELECT history_first_era, count(*) AS rows FROM sampled GROUP BY 1 ORDER BY 1 NULLS FIRST",
        ),
        "snapshot_bounds": [str(totals[7]), str(totals[8])],
        "bands": bands,
        "source_profiles": _dict_rows(
            connection,
            "SELECT source_profile, source_era, count(*) AS rows FROM sampled GROUP BY 1, 2 ORDER BY 1, 2",
        ),
    }
    low_hours, high_hours = block.evaluation_hours(*label_hours)
    domain_bands = block.evaluation_bands(*label_hours)
    in_domain = f"hours_to_departure >= {low_hours} AND hours_to_departure <= {high_hours}"
    domain_eligible = _scalar(connection, f"SELECT count(*) FROM sampled WHERE eligible AND {in_domain}")
    domain_dates = {
        str(band): int(dates)
        for band, dates in connection.execute(
            f"SELECT ttd_band, count(DISTINCT departure_date) FROM sampled WHERE eligible AND {in_domain} GROUP BY 1"
        ).fetchall()
    }
    dates_per_band = {band: domain_dates.get(band, 0) for band in domain_bands}
    summary["evaluation_domain"] = {
        "hours_to_departure": [low_hours, high_hours],
        "bands": list(domain_bands),
        "eligible": domain_eligible,
        "eligible_departure_dates_per_band": dates_per_band,
    }
    floors: dict[str, Any] = {}
    if block.min_eligible_snapshots is not None:
        floors["eligible"] = {
            "minimum": block.min_eligible_snapshots,
            "value": domain_eligible,
            "sampled": sampled,
            "passes": domain_eligible >= block.min_eligible_snapshots,
        }
    if block.min_departure_dates_per_band is not None:
        floors["departure_dates_per_band"] = {
            "minimum": block.min_departure_dates_per_band,
            "sampled": sampled,
            "passes": bool(dates_per_band)
            and all(dates >= block.min_departure_dates_per_band for dates in dates_per_band.values()),
        }
    summary["floors"] = floors
    if block.role != "development":
        summary["outcomes"] = "withheld: reserved block"
        return summary
    summary["censoring"] = _dict_rows(
        connection,
        """
        SELECT
            ttd_band AS band,
            count(*) AS rows,
            count(*) FILTER (WHERE eligible) AS eligible,
            count(*) FILTER (WHERE label_observed) AS labelled,
            count(*) FILTER (WHERE censor_reason = 'no_check') AS no_check,
            count(*) FILTER (WHERE censor_reason = 'not_listed') AS not_listed,
            count(*) FILTER (WHERE censor_reason = 'fare_lost') AS fare_lost,
            count(*) FILTER (WHERE censor_reason = 'unpriced_snapshot') AS unpriced_snapshot,
            avg(breached_next_day) FILTER (WHERE label_observed) AS prevalence,
            avg(breached_within_24h) FILTER (WHERE eligible AND NOT label_observed AND breached_within_24h IS NOT NULL)
                AS censored_within_day_rate,
            avg(breached_within_24h) FILTER (WHERE label_observed AND breached_within_24h IS NOT NULL)
                AS labelled_within_day_rate,
            quantile_cont(history_depth_h, 0.1) AS history_depth_p10_h,
            median(history_depth_h) AS history_depth_median_h
        FROM sampled
        GROUP BY 1
        ORDER BY 1
        """,
    )
    reclassified = connection.execute(
        """
        SELECT
            count(*) FILTER (WHERE censor_reason = 'fare_lost'),
            count(*) FILTER (WHERE censor_reason IN ('fare_lost', 'not_listed')),
            count(*) FILTER (WHERE eligible)
        FROM sampled
        """
    ).fetchone()
    if reclassified is not None:
        fare_lost, unlisted, eligible = (int(value) for value in reclassified)
        summary["listing_fallback"] = {
            "fare_lost": fare_lost,
            "fare_lost_or_not_listed": unlisted,
            "share_of_unlisted": None if unlisted == 0 else fare_lost / unlisted,
            "share_of_eligible": None if eligible == 0 else fare_lost / eligible,
        }
    return summary


@dataclass(frozen=True)
class BlockBuildContext:
    """Inputs and provenance shared between ``build_dataset`` and ``write_eval_block_artifacts``."""

    block: EvalBlock
    excluded_blocks: tuple[EvalBlock, ...]
    qa_result: BlockQAResult
    excluded_source_rows: int
    block_sample_rate: float
    block_threshold: int
    blocks_sha256: str | None
    columns: tuple[str, ...]
    spec: FeatureSpec
    calendar_set: str
    strict_chains: bool
    chain_stats: ChainStats
    config: TrainingConfig
    source_label: str
    source_build_id: str | None
    source_manifest_sha256: str | None
    source_rows: int
    source_inventory: list[dict[str, Any]]
    run_id: str
    provenance: dict[str, Any]
    git_end: tuple[str | None, bool | None, tuple[str, ...]]
    uv_lock_sha256: str | None
    started: float
    temp_peak_bytes: int
    temp_sampled: bool
    peak_rss_kb: int
    threads: int | None
    cli_argv: tuple[str, ...] | None
    duckdb_settings: dict[str, Any]
    content_digest: dict[str, Any]


def write_eval_block_artifacts(
    connection: duckdb.DuckDBPyConnection,
    ctx: BlockBuildContext,
    out_dir: Path,
    *,
    error_type: type[Exception] = RuntimeError,
) -> tuple[int, dict[str, Any]]:
    """Write ``eval_block/<name>.parquet``, column roles and manifest; return ``(rows, manifest)``."""
    block = ctx.block
    rows = _scalar(connection, "SELECT count(*) FROM sampled")
    if rows == 0:
        raise error_type(f"block {block.name} has no snapshots; check the window and the source build")
    effective_sample_rate = ctx.block_threshold / 10000.0
    label_hours = (ctx.config.label.min_hours_to_departure, ctx.config.label.max_hours_to_departure)
    summary = block_summary(
        connection,
        block,
        label_hours,
        sampled=effective_sample_rate < 1.0,
        error_type=error_type,
    )
    block_dir = out_dir / "eval_block"
    block_dir.mkdir(parents=True, exist_ok=True)
    target = block_dir / f"{block.name}.parquet"
    connection.execute(
        f"COPY (SELECT {', '.join(ctx.columns)} FROM sampled "
        f"ORDER BY series_key, snapshot_at, bin_regime, bin_index) "
        f"TO '{sql_string(target.as_posix())}' (FORMAT parquet, COMPRESSION zstd)"
    )
    roles_payload = column_roles(ctx.spec)
    roles_payload["audit"] = [*roles_payload["audit"], *BLOCK_AUDIT_COLUMNS]
    roles_payload["block"] = block.name
    roles_bytes = (json.dumps(roles_payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    roles_path = out_dir / "eval_block_column_roles.json"
    roles_path.write_bytes(roles_bytes)

    low, high = block_departure_range(
        block,
        ctx.config.label.max_hours_to_departure,
        observed_end=ctx.qa_result.effective_observed_end,
    )
    low_hours, high_hours = block.evaluation_hours(*label_hours)
    domain_bands = block.evaluation_bands(*label_hours)
    warnings: list[str] = []
    if ctx.source_build_id is None:
        warnings.append("source is a glob, not a pointer; build id is unknown")
    if not ctx.qa_result.labels_complete:
        warnings.append("source does not cover the full maturity cutoff; tail snapshots are censored as no_check")
    if effective_sample_rate < 1.0:
        warnings.append(
            f"block built on a route-day sample ({effective_sample_rate:.4f}); size floors reflect the sample"
        )
    if not ctx.chain_stats.strict and (ctx.chain_stats.ambiguous_predecessors or ctx.chain_stats.ambiguous_successors):
        warnings.append(
            "ambiguous chain candidates: "
            f"{ctx.chain_stats.ambiguous_predecessors} predecessors / "
            f"{ctx.chain_stats.ambiguous_successors} successors"
        )
    if not ctx.source_inventory:
        warnings.append("source inventory is empty; the scanned file set is not localisable")
    git_sha_end, git_dirty_end, git_untracked_end = ctx.git_end
    if (git_sha_end, git_dirty_end, list(git_untracked_end)) != (
        ctx.provenance.get("git_sha"),
        ctx.provenance.get("git_dirty"),
        ctx.provenance.get("git_untracked"),
    ):
        warnings.append("git state changed during the run; the manifest keeps the start state")

    manifest: dict[str, Any] = {
        "manifest_version": 1,
        "eval_block": block.name,
        "role": block.role,
        "block": block.to_dict(),
        "block_sha256": block.canonical_sha256(),
        "blocks_file_sha256": ctx.blocks_sha256,
        "excluded_blocks": [other.name for other in ctx.excluded_blocks],
        "excluded_source_rows": ctx.excluded_source_rows,
        "effective_observed_end": ctx.qa_result.effective_observed_end.isoformat(),
        "effective_label_end": ctx.qa_result.effective_label_end.isoformat(),
        "source_max_observed_at": (
            None if ctx.qa_result.source_max_observed_at is None else ctx.qa_result.source_max_observed_at.isoformat()
        ),
        "labels_complete": ctx.qa_result.labels_complete,
        "block_sample_rate": ctx.block_sample_rate,
        "sampler": {
            "kind": "route_day_sha256",
            "seed": ctx.config.sample.seed,
            "requested_sample_rate": ctx.block_sample_rate,
            "effective_sample_rate": effective_sample_rate,
            "threshold_of_10000": ctx.block_threshold,
        },
        "resample": {
            "outer_bin_hours": ctx.config.resample.outer_bin_hours,
            "outer_threshold_hours": ctx.config.resample.outer_threshold_hours,
            "inner_bin_hours": ctx.config.resample.inner_bin_hours,
        },
        "scoring_population": {
            "label_column": "label_observed",
            "hours_to_departure": [low_hours, high_hours],
            "bands": list(domain_bands),
            "label_domain_hours": [label_hours[0], label_hours[1]],
        },
        "departure_range": [low.isoformat(), high.isoformat()],
        "maturity_cutoff": ctx.qa_result.effective_label_end.isoformat(),
        "run_id": ctx.run_id,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source": ctx.source_label,
        "source_rows": ctx.source_rows,
        "source_inventory": ctx.source_inventory,
        "silver_build_id": ctx.source_build_id,
        "silver_manifest_sha256": ctx.source_manifest_sha256,
        **ctx.provenance,
        "git_sha_end": git_sha_end,
        "git_dirty_end": git_dirty_end,
        "git_untracked_end": list(git_untracked_end),
        "uv_lock_sha256": ctx.uv_lock_sha256,
        "dataset_code_sha256": dataset_code_hash(),
        "config_sha256": ctx.config.hash(),
        "calendar_version": calendar.dataset_version(),
        "calendar_feature_set": ctx.calendar_set,
        "strict_chains": ctx.strict_chains,
        "feature_spec_sha256": hashlib.sha256(json.dumps(list(ctx.spec.names)).encode()).hexdigest(),
        "features": list(ctx.spec.names),
        "columns": list(ctx.columns),
        "column_roles": roles_path.name,
        "column_roles_sha256": hashlib.sha256(roles_bytes).hexdigest(),
        "chains": ctx.chain_stats.to_dict(),
        "summary": summary,
        "qa": ctx.qa_result.qa,
        "daily_quality": ctx.qa_result.daily,
        "warnings": warnings,
        "content_digest": ctx.content_digest,
        "path": f"eval_block/{target.name}",
        "bytes": target.stat().st_size,
        "artifact_sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
        "runtime_seconds": round(time.perf_counter() - ctx.started, 3),
        "peak_rss_kb": ctx.peak_rss_kb,
        "duckdb_temp_peak_bytes": ctx.temp_peak_bytes,
        "duckdb_temp_sampled": ctx.temp_sampled,
        "threads": ctx.threads,
        "cli_argv": list(ctx.cli_argv or ()),
        "duckdb_settings": ctx.duckdb_settings,
    }
    (out_dir / "eval_block_manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8"
    )
    return rows, manifest


def write_block_qa_report(
    out_dir: Path,
    *,
    block: EvalBlock,
    qa_result: BlockQAResult,
    blocks_sha256: str | None,
    source_label: str,
    source_build_id: str | None,
    source_manifest_sha256: str | None,
    run_id: str,
    provenance: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Write ``block_qa.json`` for ``--block-qa``; contains zero outcome or fare data."""
    ready_to_build = bool(qa_result.labels_complete and (qa_result.qa is None or qa_result.qa["passes"]))
    payload: dict[str, Any] = {
        "eval_block": block.name,
        "role": block.role,
        "block": block.to_dict(),
        "block_sha256": block.canonical_sha256(),
        "blocks_file_sha256": blocks_sha256,
        "run_id": run_id,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source": source_label,
        "silver_build_id": source_build_id,
        "silver_manifest_sha256": source_manifest_sha256,
        **(provenance or {}),
        "source_max_observed_at": (
            None if qa_result.source_max_observed_at is None else qa_result.source_max_observed_at.isoformat()
        ),
        "effective_observed_end": qa_result.effective_observed_end.isoformat(),
        "effective_label_end": qa_result.effective_label_end.isoformat(),
        "labels_complete": qa_result.labels_complete,
        "ready_to_build": ready_to_build,
        "qa": qa_result.qa,
        "daily_quality": qa_result.daily,
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "block_qa.json").write_text(
        json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8"
    )
    return payload
