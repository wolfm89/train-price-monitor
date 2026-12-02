"""Per-cell evaluation-block scoring path for labelled forward and development blocks.

Scores a labelled Parquet produced by ``--eval-block`` using the frozen forward-fold model,
calibrator, climatology and a frozen one-value-per-cell threshold table. Never feeds any block
row into training, selection, calibration or threshold fitting, verifies input hashes and
Parquet bounds against the canonical reserved registry, and refuses reserved blocks unless
``--allow-reserved`` (and ``--evaluate-test`` via the CLI) are passed.
"""

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from tpm_analytics.silver._duck import sql_string
from tpm_analytics.training.backtest import (
    Recipe,
    _band_seed,
    _bss_paired_ci,
    _dates,
    _file_sha256,
    _snapshot_strings,
    _text,
    fit_forward_fold,
    forward_fold,
)
from tpm_analytics.training.blocks import (
    DEFAULT_BLOCKS_PATH,
    EvalBlock,
    load_blocks,
    parse_blocks,
    validate_block_disjointness,
    validate_training_isolation,
)
from tpm_analytics.training.config import ConfigError, TrainingConfig
from tpm_analytics.training.dataset import _lock_sha256, _package_versions
from tpm_analytics.training.eval_block import dataset_code_hash
from tpm_analytics.training.features import BOOLEAN, CATEGORICAL, FeatureSpec
from tpm_analytics.training.labels import breach
from tpm_analytics.training.model import (
    Array,
    ModelError,
    TabularData,
    _bootstrap,
    _calibration_stats,
    _compact_category,
    _compact_text,
    _decision_row,
    _filled,
    _filled64,
    _hours,
    _metrics,
    _ttd_array,
)

POST_CALIBRATION_CUTOFF = np.datetime64("2026-09-28T00:00:00", "ms")
_MISSING_CATEGORY = b"__missing__"


@dataclass(frozen=True)
class LoadedEvalBlock:
    """Scored subset of a labelled evaluation block plus full-block censoring accounting."""

    data: TabularData
    censoring: dict[str, Any]
    feature_missingness: dict[str, float]
    history_crosses_source: Array
    history_first_era: Array
    source_era: Array


def _normalise_block_dict(raw: dict[str, Any]) -> dict[str, Any]:
    """Convert ``+00:00`` timestamps from ``EvalBlock.to_dict()`` back to ``Z`` for ``parse_blocks``."""
    out = dict(raw)
    for key in ("observed_start", "observed_end"):
        val = out.get(key)
        if isinstance(val, str) and val.endswith("+00:00"):
            out[key] = val[:-6] + "Z"
    qa = out.get("qa")
    if isinstance(qa, dict):
        qa_copy = dict(qa)
        ext = qa_copy.get("extend_until")
        if isinstance(ext, str) and ext.endswith("+00:00"):
            qa_copy["extend_until"] = ext[:-6] + "Z"
        out["qa"] = qa_copy
    return out


def resolve_block_artifact(path: Path) -> tuple[Path, Path]:
    """Locate ``(parquet_path, manifest_path)`` from a block output directory or Parquet path."""
    resolved = path.resolve()
    if resolved.is_dir():
        manifest_path = resolved / "eval_block_manifest.json"
        if not manifest_path.is_file():
            raise ModelError(f"eval_block_manifest.json not found in {resolved}")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        rel = manifest.get("path")
        if not isinstance(rel, str) or not rel:
            raise ModelError(f"eval_block_manifest.json in {resolved} has no Parquet path")
        parquet_path = (resolved / rel).resolve()
        if not parquet_path.is_file():
            raise ModelError(f"evaluation block Parquet not found: {parquet_path}")
        return parquet_path, manifest_path

    if not resolved.is_file():
        raise ModelError(f"evaluation block path not found: {resolved}")
    for candidate in (
        resolved.parent / "eval_block_manifest.json",
        resolved.parent.parent / "eval_block_manifest.json",
    ):
        if candidate.is_file():
            return resolved, candidate
    raise ModelError(f"eval_block_manifest.json not found next to {resolved}")


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _check_parquet_reserved_overlap(parquet_path: Path, canonical_reserved: tuple[EvalBlock, ...]) -> None:
    """Inspect outcome-free bounds of the Parquet so a forged manifest cannot bypass ``--allow-reserved``."""
    if not canonical_reserved:
        return
    connection = duckdb.connect()
    try:
        row = connection.execute(
            f"""
            SELECT
                min(snapshot_at),
                max(snapshot_at),
                min(departure_date),
                max(departure_date),
                list(DISTINCT coalesce(schema_version, 1)),
                list(DISTINCT source_profile)
            FROM read_parquet('{sql_string(parquet_path.as_posix())}')
            """
        ).fetchone()
    finally:
        connection.close()
    if row is None or row[0] is None or row[1] is None:
        return
    snap_min = _as_utc(row[0])
    snap_max = _as_utc(row[1])
    dep_min, dep_max = row[2], row[3]
    schemas = {int(s) for s in (row[4] or ())}
    profiles = {str(p) for p in (row[5] or ()) if p is not None}
    for res in canonical_reserved:
        if res.schema_version not in schemas:
            continue
        if res.source_profile is not None and profiles and res.source_profile not in profiles:
            continue
        if snap_max < res.observed_start or snap_min >= res.exclusion_end():
            continue
        if dep_min is not None and res.departure_end is not None and dep_min > res.departure_end:
            continue
        if dep_max is not None and res.departure_start is not None and dep_max < res.departure_start:
            continue
        raise ModelError(
            f"evaluation block Parquet overlaps canonical reserved block {res.name}; "
            "pass --allow-reserved only for the final scored run"
        )


def validate_block_for_scoring(
    parquet_path: Path,
    manifest_path: Path,
    spec: FeatureSpec,
    *,
    allow_reserved: bool,
    config: TrainingConfig | None = None,
    canonical_blocks: dict[str, EvalBlock] | None = None,
    expected_fold: str = "forward-0914",
    model_schema_version: int = 1,
) -> tuple[dict[str, Any], EvalBlock]:
    """Verify input integrity, contract parity, model/cohort pairing and reserved guards."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    block_name = str(manifest.get("eval_block", ""))
    role = str(manifest.get("role", ""))
    block_raw = manifest.get("block")
    if not block_name or not isinstance(block_raw, dict):
        raise ModelError(f"malformed eval_block_manifest.json: {manifest_path}")
    if block_raw.get("name") != block_name:
        raise ModelError(f"manifest eval_block {block_name!r} disagrees with block.name {block_raw.get('name')!r}")

    try:
        parsed_block = parse_blocks({"version": 1, "blocks": [_normalise_block_dict(block_raw)]})[block_name]
    except ConfigError as error:
        raise ModelError(f"block {block_name} definition in manifest is invalid: {error}") from error

    # Verify manifest block hash matches the parsed block definition.
    recorded_block_sha = manifest.get("block_sha256")
    computed_block_sha = parsed_block.canonical_sha256()
    if recorded_block_sha is not None and recorded_block_sha != computed_block_sha:
        raise ModelError(
            f"block {block_name} block_sha256 mismatch: manifest has {recorded_block_sha}, "
            f"computed {computed_block_sha}"
        )

    # Verify input Parquet hash before reading any outcomes.
    recorded_sha = manifest.get("artifact_sha256")
    actual_sha = _file_sha256(parquet_path)
    if not recorded_sha or actual_sha != recorded_sha:
        raise ModelError(f"block {block_name} input hash mismatch: manifest has {recorded_sha}, file is {actual_sha}")

    expected_spec_sha = hashlib.sha256(json.dumps(list(spec.names)).encode("utf-8")).hexdigest()
    if manifest.get("feature_spec_sha256") != expected_spec_sha:
        raise ModelError(f"block {block_name} was built with a different feature specification")

    if config is not None:
        try:
            validate_training_isolation((parsed_block,), config)
        except ConfigError as error:
            raise ModelError(f"block {block_name} violates training isolation: {error}") from error
        block_cal = manifest.get("calendar_feature_set")
        if block_cal is not None and block_cal != config.calendar.feature_set:
            raise ModelError(
                f"block {block_name} calendar_feature_set {block_cal!r} != config {config.calendar.feature_set!r}"
            )
        block_resample = manifest.get("resample")
        if isinstance(block_resample, dict):
            expected_resample = {
                "outer_bin_hours": config.resample.outer_bin_hours,
                "outer_threshold_hours": config.resample.outer_threshold_hours,
                "inner_bin_hours": config.resample.inner_bin_hours,
            }
            if block_resample != expected_resample:
                raise ModelError(f"block {block_name} resample settings do not match the training config")
        expected_hours = list(
            parsed_block.evaluation_hours(config.label.min_hours_to_departure, config.label.max_hours_to_departure)
        )
        pop_hours = manifest.get("scoring_population", {}).get("hours_to_departure")
        if pop_hours is not None and list(pop_hours) != expected_hours:
            raise ModelError(
                f"block {block_name} scoring_population hours {pop_hours} != block domain {expected_hours}"
            )

    # Reject scoring a v2-trained model on a schema-1 cohort.
    if model_schema_version == 2 and parsed_block.schema_version == 1:
        raise ModelError(f"cannot score a v2-trained model on schema-1 block {block_name}")

    if parsed_block.model_fold is not None and parsed_block.model_fold != expected_fold:
        raise ModelError(f"block {block_name} expects model fold {parsed_block.model_fold!r}, got {expected_fold!r}")

    # Enforce reserved-block guard against manifest role, parsed block role, canonical registry and Parquet bounds.
    canonical = load_blocks(DEFAULT_BLOCKS_PATH) if canonical_blocks is None else canonical_blocks
    canonical_reserved = tuple(item for item in canonical.values() if item.role == "reserved")
    canonical_entry = canonical.get(block_name)
    is_reserved = (
        role == "reserved"
        or parsed_block.role == "reserved"
        or (canonical_entry is not None and canonical_entry.role == "reserved")
    )
    if not is_reserved:
        try:
            validate_block_disjointness((parsed_block,), canonical_reserved)
        except ConfigError as error:
            raise ModelError(f"block {block_name} overlaps a canonical reserved block: {error}") from error
        if not allow_reserved:
            _check_parquet_reserved_overlap(parquet_path, canonical_reserved)
    else:
        if not allow_reserved:
            raise ModelError(
                f"block {block_name} is reserved: scoring it reads outcomes that must stay unread "
                "until the final scored run; pass --allow-reserved only for that run"
            )
        if canonical_entry is not None and canonical_entry.canonical_sha256() != computed_block_sha:
            raise ModelError(f"reserved block {block_name} definition does not match the canonical registry hash")
        if not manifest.get("labels_complete", False):
            raise ModelError(f"reserved block {block_name} does not have complete label maturity")
        qa_required = (canonical_entry.qa is not None if canonical_entry is not None else False) or (
            parsed_block.qa is not None
        )
        qa = manifest.get("qa")
        if qa_required and (not isinstance(qa, dict) or not qa.get("passes", False)):
            raise ModelError(f"reserved block {block_name} did not pass its required QA gate; cannot score")
        if qa is not None and not qa.get("passes", False):
            raise ModelError(f"reserved block {block_name} failed its QA gate; cannot score")
        sample_rate = float(
            manifest.get("sampler", {}).get("effective_sample_rate", manifest.get("block_sample_rate", 1.0))
        )
        if sample_rate < 1.0:
            raise ModelError(f"reserved block {block_name} was built on a sample ({sample_rate}); require 1.0")

    return manifest, parsed_block


def build_threshold_table(
    threshold_cells: list[dict[str, Any]],
    *,
    source_role: str,
    floor: float,
) -> dict[str, Any]:
    """Freeze one per-cell threshold table from backtest ``threshold_cells`` and hash it."""
    entries: list[dict[str, Any]] = []
    for cell in sorted(threshold_cells, key=lambda row: (int(row["headroom_pct"]), str(row["ttd_band"]))):
        operating = bool(cell.get("operating_point", False))
        median_threshold = cell.get("median_threshold")
        if median_threshold is None and operating and cell.get("thresholds"):
            median_threshold = float(np.median(cell["thresholds"]))
        entries.append(
            {
                "headroom_pct": int(cell["headroom_pct"]),
                "ttd_band": str(cell["ttd_band"]),
                "operating_point": operating,
                "threshold": float(median_threshold) if operating and median_threshold is not None else None,
                "qualifying_folds": int(cell.get("qualifying_folds", 0)),
                "required_folds": int(cell.get("required_folds", 1)),
                "folds": int(cell.get("folds", 0)),
                "calibration_dates": int(cell.get("calibration_dates", 0)),
                "deff_median": cell.get("deff_median"),
            }
        )
    payload = {
        "source_role": source_role,
        "aggregation": "median_of_qualifying_folds",
        "floor": float(floor),
        "cells": entries,
    }
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    return {**payload, "sha256": digest}


def _block_hold_rate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Block-level substantive and thin hold-rate summary (omits backtest-only nominal diff counters)."""
    with_point = [row for row in rows if row["operating_point"]]
    met = [row for row in with_point if row["floor_met"]]
    substantive = [row for row in with_point if row["test_alerts"] >= 100 and (row["test_recall"] or 0.0) >= 0.05]
    substantive_met = [row for row in substantive if row["floor_met"]]
    thin = [row for row in with_point if row not in substantive]
    thin_met = [row for row in thin if row["floor_met"]]
    return {
        "cells": len(rows),
        "with_operating_point": len(with_point),
        "test_floor_met": len(met),
        "hold_rate": (len(met) / len(with_point)) if with_point else None,
        "substantive_cells": len(substantive),
        "substantive_test_floor_met": len(substantive_met),
        "substantive_hold_rate": (len(substantive_met) / len(substantive)) if substantive else None,
        "thin_cells": len(thin),
        "thin_test_floor_met": len(thin_met),
        "thin_hold_rate": (len(thin_met) / len(thin)) if thin else None,
    }


def load_eval_block(
    parquet_path: Path,
    spec: FeatureSpec,
    *,
    hours_range: tuple[float, float],
    upper_inclusive: bool = True,
) -> LoadedEvalBlock:
    """Load a labelled evaluation block, verifying integer-cent labels and separating censored rows."""
    low_h, high_h = hours_range
    upper_op = "<=" if upper_inclusive else "<"
    in_dom = f"hours_to_departure >= {low_h} AND hours_to_departure {upper_op} {high_h}"
    audit_extra = ("history_crosses_source", "history_first_era", "source_era")
    needed = tuple(
        dict.fromkeys(
            (
                *spec.names,
                "series_key",
                "chain_id",
                "route_id",
                "snapshot_at",
                "departure_date",
                "bin_regime",
                "bin_index",
                "headroom_pct",
                "price_eur",
                "price_cents",
                "check_price_eur",
                "check_price_cents",
                "check_price_2024_eur",
                "future_max_fare_24h",
                "future_observations",
                "label_window_end",
                "observation_era",
                "observation_week",
                "eligible",
                "label_observed",
                "censor_reason",
                "breached_next_day",
                *audit_extra,
            )
        )
    )
    connection = duckdb.connect()
    try:
        available = {
            row[0]
            for row in connection.execute(
                f"DESCRIBE SELECT * FROM read_parquet('{sql_string(parquet_path.as_posix())}')"
            ).fetchall()
        }
        missing = set(needed) - available
        if missing:
            raise ModelError(f"evaluation block Parquet is missing columns: {sorted(missing)}")

        censor_row = connection.execute(
            f"""
            SELECT
                count(*) AS total_rows,
                count(*) FILTER (WHERE {in_dom}) AS domain_rows,
                count(*) FILTER (WHERE {in_dom} AND eligible) AS eligible_rows,
                count(*) FILTER (WHERE {in_dom} AND label_observed) AS labelled_rows,
                count(*) FILTER (WHERE {in_dom} AND censor_reason = 'no_check') AS no_check,
                count(*) FILTER (WHERE {in_dom} AND censor_reason = 'not_listed') AS not_listed,
                count(*) FILTER (WHERE {in_dom} AND censor_reason = 'fare_lost') AS fare_lost,
                count(*) FILTER (WHERE {in_dom} AND censor_reason = 'unpriced_snapshot') AS unpriced_snapshot
            FROM read_parquet('{sql_string(parquet_path.as_posix())}')
            """
        ).fetchone()
        if censor_row is None:
            raise ModelError("block censoring summary returned no row")

        rows = connection.execute(
            f"SELECT {', '.join(needed)} FROM read_parquet('{sql_string(parquet_path.as_posix())}') "
            f"WHERE label_observed AND {in_dom} "
            "ORDER BY series_key, snapshot_at, bin_regime, bin_index"
        ).fetchnumpy()
    finally:
        connection.close()

    censoring = {
        "total_rows": int(censor_row[0]),
        "domain_rows": int(censor_row[1]),
        "eligible_rows": int(censor_row[2]),
        "labelled_rows": int(censor_row[3]),
        "no_check": int(censor_row[4]),
        "not_listed": int(censor_row[5]),
        "fare_lost": int(censor_row[6]),
        "unpriced_snapshot": int(censor_row[7]),
        "hours_to_departure": [low_h, high_h],
        "upper_inclusive": upper_inclusive,
    }
    count = len(rows["series_key"])
    if count == 0:
        raise ModelError("evaluation block has no labelled rows inside the evaluation domain")

    price_cents = np.asarray(rows["price_cents"], dtype=np.int64)
    check_price_cents = np.asarray(rows["check_price_cents"], dtype=np.int64)
    headroom_arr = np.asarray(rows["headroom_pct"], dtype=np.int16)
    actual_y = np.asarray(rows["breached_next_day"], dtype=np.int8)
    if np.any(price_cents <= 0) or np.any(check_price_cents <= 0):
        raise ModelError("evaluation block has non-positive or missing integer-cent fares on labelled rows")
    expected_y = breach(price_cents, check_price_cents, headroom_arr)
    if not np.array_equal(expected_y, actual_y):
        raise ModelError("evaluation block breached_next_day disagrees with integer-cent breach rule")

    features: dict[str, Array] = {}
    missingness: dict[str, float] = {}
    for feature in spec.features:
        values = rows[feature.name]
        if feature.kind == CATEGORICAL:
            compacted = _compact_category(values)
            features[feature.name] = compacted
            missingness[feature.name] = round(float(np.mean(compacted == _MISSING_CATEGORY)), 6)
        elif feature.kind == BOOLEAN:
            arr = _filled(values, 0.0)
            features[feature.name] = arr
            missingness[feature.name] = 0.0
        else:
            arr = _filled(values, np.nan)
            features[feature.name] = arr
            missingness[feature.name] = round(float(np.mean(~np.isfinite(arr))), 6)

    route_text = _text(_compact_text(rows["route_id"]))
    dep_text = _dates(np.asarray(rows["departure_date"]))
    route_day = _compact_text(np.array([f"{r}|{d}" for r, d in zip(route_text, dep_text, strict=True)]))
    data = TabularData(
        features=features,
        y=actual_y,
        departure_date=np.asarray(rows["departure_date"]),
        route_day=route_day,
        headroom=headroom_arr,
        price=_filled64(rows["price_eur"], np.nan),
        check_price=_filled64(rows["check_price_eur"], np.nan),
        future_max=_filled64(rows["future_max_fare_24h"], np.nan),
        future_observations=_filled(rows["future_observations"], 0.0).astype(np.int32),
        series=_compact_text(rows["series_key"]),
        snapshot_at=np.asarray(rows["snapshot_at"]),
        observation_week=_compact_category(rows["observation_week"]),
        price_cents=price_cents,
        check_price_cents=check_price_cents,
        check_price_2024=_filled64(rows["check_price_2024_eur"], np.nan),
        label_window_end=np.asarray(rows["label_window_end"]),
        chain=_compact_text(rows["chain_id"]),
        observation_era=_compact_category(rows["observation_era"]),
    )
    history_crosses = np.asarray(rows["history_crosses_source"], dtype=bool)
    history_first_raw = _text(_compact_category(rows["history_first_era"]))
    history_first = np.array(["none" if val in {"", "__missing__"} else val for val in history_first_raw], dtype=object)
    source_era = np.array(_text(_compact_category(rows["source_era"])), dtype=object)
    return LoadedEvalBlock(
        data=data,
        censoring=censoring,
        feature_missingness=missingness,
        history_crosses_source=history_crosses,
        history_first_era=history_first,
        source_era=source_era,
    )


def _subset_metrics(
    data: TabularData,
    calibrated: Array,
    climatology: Array,
    thresholds: Array,
    mask: Array,
    *,
    replicates: int,
    seed: int,
    bins: int,
) -> dict[str, Any]:
    """Summary skill and alert metrics on one boolean subset of scored rows."""
    n = int(mask.sum())
    if n == 0:
        return {"rows": 0}
    y = data.y[mask]
    probs = calibrated[mask]
    clim = climatology[mask]
    groups = data.departure_date[mask]
    metrics: dict[str, Any] = _metrics(y, probs)
    ref = float(np.mean((y - clim) ** 2))
    metrics["bss_climatology"] = 1.0 - float(metrics["brier"] or 0.0) / ref if ref > 0 else None
    metrics["ci_bss_climatology"] = _bss_paired_ci(y, probs, clim, groups, replicates, seed)
    metrics["rows"] = n
    metrics["positives"] = int(np.sum(y))
    metrics["prevalence"] = float(np.mean(y))
    metrics["departures"] = len(np.unique(groups))
    metrics["calibration"] = _calibration_stats(y, probs, bins)
    thresh = thresholds[mask]
    covered = np.isfinite(thresh)
    alert = covered & (probs >= thresh)
    alerts = int(alert.sum())
    tp = int(np.sum(alert & (y == 1)))
    positives = int(np.sum(y))
    metrics["covered_snapshot_share"] = float(covered.mean())
    metrics["assigned_headroom_alert_share"] = float(alert.mean())
    metrics["cell_threshold_alerts"] = alerts
    metrics["cell_threshold_precision"] = (tp / alerts) if alerts else None
    metrics["cell_threshold_recall"] = (tp / positives) if positives else None
    return metrics


def score_eval_block(
    out_dir: Path,
    panel: TabularData,
    config: TrainingConfig,
    recipe: Recipe,
    spec: FeatureSpec,
    block_path: Path,
    *,
    threshold_cells: list[dict[str, Any]],
    threshold_source_role: str,
    allow_reserved: bool = False,
    canonical_blocks: dict[str, EvalBlock] | None = None,
    training_silver_build_id: str | None = None,
    cli_argv: tuple[str, ...] | None = None,
    threads: int | None = None,
) -> dict[str, Any]:
    """Score one labelled evaluation block with the frozen forward fold and per-cell thresholds."""
    if not threshold_cells:
        raise ModelError("cannot score an evaluation block with an empty threshold table")
    parquet_path, manifest_path = resolve_block_artifact(block_path)
    manifest, parsed_block = validate_block_for_scoring(
        parquet_path,
        manifest_path,
        spec,
        allow_reserved=allow_reserved,
        config=config,
        canonical_blocks=canonical_blocks,
        expected_fold=forward_fold(config.protocol).name,
    )
    scorer, fold = fit_forward_fold(panel, config, recipe, spec)
    threshold_table = build_threshold_table(
        threshold_cells,
        source_role=threshold_source_role,
        floor=recipe.threshold_floor,
    )
    threshold_map: dict[tuple[int, str], float | None] = {
        (int(entry["headroom_pct"]), str(entry["ttd_band"])): (
            float(entry["threshold"]) if entry["operating_point"] and entry["threshold"] is not None else None
        )
        for entry in threshold_table["cells"]
    }

    low_h, high_h = parsed_block.evaluation_hours(
        config.label.min_hours_to_departure, config.label.max_hours_to_departure
    )
    domain_bands = parsed_block.evaluation_bands(
        config.label.min_hours_to_departure, config.label.max_hours_to_departure
    )
    upper_inclusive = high_h >= config.label.max_hours_to_departure
    loaded = load_eval_block(
        parquet_path,
        spec,
        hours_range=(float(low_h), float(high_h)),
        upper_inclusive=upper_inclusive,
    )
    data = loaded.data
    hours = _hours(data)
    bands = _ttd_array(data)
    matrix = scorer.model.transform(data)
    raw = scorer.model.predict_matrix(matrix)
    calibrated = scorer.calibrator.predict(raw, hours=hours, headroom=data.headroom)
    if not np.all(np.isfinite(calibrated)):
        raise ModelError("block scoring produced non-finite probabilities")
    if float(np.min(calibrated)) <= 0.0 or float(np.max(calibrated)) >= 1.0:
        raise ModelError("calibrated probabilities must stay strictly inside (0, 1)")
    climatology = scorer.climatology.predict(data)

    # Assigned-headroom per-cell thresholds.
    row_thresholds = np.full(len(data), np.nan, dtype=np.float64)
    for (headroom, band), value in threshold_map.items():
        if value is None or band not in domain_bands:
            continue
        mask = (data.headroom == headroom) & (bands == band)
        row_thresholds[mask] = value
    covered = np.isfinite(row_thresholds)
    row_alerts = covered & (calibrated >= row_thresholds)

    # Per-headroom calibrated scores, labels and climatology.
    probs_by_h: dict[int, Array] = {}
    clim_by_h: dict[int, Array] = {}
    labels_by_h: dict[int, Array] = {}
    for headroom in config.label.headroom_pct:
        raw_h = scorer.model.predict_matrix(scorer.model.with_headroom(matrix, headroom))
        probs_by_h[headroom] = scorer.calibrator.predict(
            raw_h, hours=hours, headroom=np.full(len(data), headroom, dtype=np.int16)
        )
        clim_by_h[headroom] = scorer.climatology.predict(data, headroom=headroom)
        labels_by_h[headroom] = breach(data.price_cents, data.check_price_cents, headroom)

    replicates = config.report.bootstrap_replicates
    metric_reps = config.report.metric_bootstrap_replicates
    bins = config.report.calibration_bins

    pooled = _subset_metrics(
        data,
        calibrated,
        climatology,
        row_thresholds,
        np.ones(len(data), dtype=bool),
        replicates=replicates,
        seed=config.seed,
        bins=bins,
    )
    pooled["bootstrap"] = _bootstrap(data.y, calibrated, data.departure_date, replicates, config.seed)
    coverage_by_band: dict[str, dict[str, Any]] = {}
    for band in domain_bands:
        band_mask = bands == band
        if not band_mask.any():
            continue
        n_band = int(band_mask.sum())
        cov_band = int((band_mask & covered).sum())
        al_band = int((band_mask & row_alerts).sum())
        coverage_by_band[band] = {
            "rows": n_band,
            "covered_rows": cov_band,
            "covered_share": cov_band / n_band,
            "alerts": al_band,
            "alert_share": al_band / n_band,
        }
    pooled["coverage_by_band"] = coverage_by_band

    headroom_rows: list[dict[str, Any]] = []
    headroom_ttd: list[dict[str, Any]] = []
    calibration_cells: list[dict[str, Any]] = []
    block_threshold_cells: list[dict[str, Any]] = []
    decision_value: list[dict[str, Any]] = []

    check = np.asarray(data.check_price, dtype=np.float64)
    price = np.asarray(data.price, dtype=np.float64)
    identity_text = np.array(_text(data.chain if data.chain is not None else data.series), dtype=object)

    for headroom in config.label.headroom_pct:
        y_h = labels_by_h[headroom]
        p_h = probs_by_h[headroom]
        c_h = clim_by_h[headroom]
        m_h: dict[str, Any] = _metrics(y_h, p_h)
        ref_h = float(np.mean((y_h - c_h) ** 2))
        m_h["headroom_pct"] = headroom
        m_h["rows"] = len(y_h)
        m_h["positives"] = int(np.sum(y_h))
        m_h["bss_climatology"] = 1.0 - float(m_h["brier"] or 0.0) / ref_h if ref_h > 0 else None
        m_h["ci_bss_climatology"] = _bss_paired_ci(
            y_h, p_h, c_h, data.departure_date, replicates, config.seed + headroom
        )
        headroom_rows.append(m_h)

        for band in domain_bands:
            band_mask = bands == band
            n_band = int(band_mask.sum())
            if n_band == 0:
                continue
            y_b = y_h[band_mask]
            p_b = p_h[band_mask]
            c_b = c_h[band_mask]
            g_b = data.departure_date[band_mask]
            m_b: dict[str, Any] = _metrics(y_b, p_b)
            ref_b = float(np.mean((y_b - c_b) ** 2))
            m_b["headroom_pct"] = headroom
            m_b["ttd_band"] = band
            m_b["rows"] = n_band
            m_b["positives"] = int(np.sum(y_b))
            m_b["departures"] = len(np.unique(g_b))
            m_b["bss_climatology"] = 1.0 - float(m_b["brier"] or 0.0) / ref_b if ref_b > 0 else None
            m_b["ci_bss_climatology"] = _bss_paired_ci(
                y_b, p_b, c_b, g_b, replicates, _band_seed(config.seed, headroom, band)
            )
            headroom_ttd.append(m_b)

            cal_stats = _calibration_stats(y_b, p_b, bins)
            calibration_cells.append(
                {
                    "headroom_pct": headroom,
                    "ttd_band": band,
                    "rows": n_band,
                    **cal_stats,
                }
            )

            threshold = threshold_map.get((headroom, band))
            operating = threshold is not None
            alert_b = (p_b >= threshold) if threshold is not None else np.zeros(n_band, dtype=bool)
            alerts_b = int(alert_b.sum())
            tp_b = int(np.sum(alert_b & (y_b == 1)))
            pos_b = int(np.sum(y_b))
            prec_b = (tp_b / alerts_b) if alerts_b else None
            rec_b = (tp_b / pos_b) if pos_b else None
            block_threshold_cells.append(
                {
                    "headroom_pct": headroom,
                    "ttd_band": band,
                    "operating_point": operating,
                    "threshold": threshold,
                    "test_rows": n_band,
                    "test_alerts": alerts_b,
                    "test_alert_share": alerts_b / n_band,
                    "test_precision": prec_b,
                    "test_recall": rec_b,
                    "test_positives": pos_b,
                    "floor_met": bool(
                        operating
                        and prec_b is not None
                        and prec_b >= recipe.threshold_floor
                        and alerts_b >= recipe.threshold_min_alerts
                    ),
                }
            )

            dv_mask = band_mask & np.isfinite(check) & np.isfinite(price) & (price > 0)
            if dv_mask.any():
                dv_alert = (
                    (p_h[dv_mask] >= threshold) if threshold is not None else np.zeros(int(dv_mask.sum()), dtype=bool)
                )
                dv_row = _decision_row(
                    band=band,
                    headroom_pct=headroom,
                    price=price[dv_mask],
                    saving=check[dv_mask] - price[dv_mask],
                    alert=dv_alert,
                    groups=data.departure_date[dv_mask],
                    replicates=metric_reps,
                    seed=_band_seed(config.seed + 50, headroom, band),
                    labels=y_h[dv_mask],
                    chain_id=identity_text[dv_mask],
                    snapshot_at=data.snapshot_at[dv_mask],
                )
                dv_row["operating_point"] = operating
                decision_value.append(dv_row)

    # Audit breakdowns: cross-source history (v2 blocks) and post-calibration window (>= 09-28).
    audit_breakdowns: dict[str, Any] = {}
    cross_true = loaded.history_crosses_source
    cross_false = ~cross_true
    if cross_true.any() or cross_false.any():
        audit_breakdowns["history_crosses_source"] = {
            "true": _subset_metrics(
                data,
                calibrated,
                climatology,
                row_thresholds,
                cross_true,
                replicates=metric_reps,
                seed=config.seed + 7,
                bins=bins,
            ),
            "false": _subset_metrics(
                data,
                calibrated,
                climatology,
                row_thresholds,
                cross_false,
                replicates=metric_reps,
                seed=config.seed + 8,
                bins=bins,
            ),
        }
    era_breakdown: dict[str, Any] = {}
    for era_val in sorted(set(loaded.history_first_era.tolist())):
        era_mask = loaded.history_first_era == era_val
        era_breakdown[str(era_val)] = _subset_metrics(
            data,
            calibrated,
            climatology,
            row_thresholds,
            era_mask,
            replicates=metric_reps,
            seed=config.seed + 9,
            bins=bins,
        )
    audit_breakdowns["history_first_era"] = era_breakdown

    snap_dt = np.asarray(data.snapshot_at, dtype="datetime64[ms]")
    post_cal_mask = snap_dt >= POST_CALIBRATION_CUTOFF
    if post_cal_mask.any() and (~post_cal_mask).any():
        post_by_band = {
            band: _subset_metrics(
                data,
                calibrated,
                climatology,
                row_thresholds,
                post_cal_mask & (bands == band),
                replicates=replicates,
                seed=_band_seed(config.seed + 13, 0, band),
                bins=bins,
            )
            for band in domain_bands
            if (post_cal_mask & (bands == band)).any()
        }
        audit_breakdowns["post_calibration_window"] = {
            "cutoff": "2026-09-28T00:00:00Z",
            "metrics": _subset_metrics(
                data,
                calibrated,
                climatology,
                row_thresholds,
                post_cal_mask,
                replicates=replicates,
                seed=config.seed + 11,
                bins=bins,
            ),
            "by_band": post_by_band,
        }

    # Write predictions Parquet in canonical order.
    predictions_path = out_dir / "forward_predictions.parquet"
    snapshot_text = (
        _text(data.snapshot_at)
        if np.issubdtype(data.snapshot_at.dtype, np.datetime64)
        else _snapshot_strings(data.snapshot_at)
    )
    departure_text = (
        _dates(data.departure_date)
        if np.issubdtype(data.departure_date.dtype, np.datetime64)
        else np.asarray(data.departure_date, dtype=str).tolist()
    )
    pred_table = pa.table(
        {
            "eval_block": [parsed_block.name] * len(data),
            "fold": [fold.name] * len(data),
            "series_key": _text(data.series),
            "chain_id": identity_text.tolist(),
            "snapshot_at": snapshot_text,
            "departure_date": departure_text,
            "ttd_band": bands,
            "headroom_pct": data.headroom.astype(np.int16),
            "score": calibrated.astype(np.float64),
            "threshold": row_thresholds.astype(np.float64),
            "alert": row_alerts.astype(bool),
            "y": data.y.astype(np.int8),
        }
    )
    pq.write_table(pred_table, predictions_path, compression="zstd")
    predictions_sha256 = _file_sha256(predictions_path)

    block_sample_rate = float(
        manifest.get("sampler", {}).get("effective_sample_rate", manifest.get("block_sample_rate", 1.0))
    )
    payload: dict[str, Any] = {
        "eval_block": parsed_block.name,
        "role": parsed_block.role,
        "fold": fold.name,
        "production_estimand": "v1_model_on_v2_nav" if parsed_block.schema_version == 2 else "v1_model_on_v1_forward",
        "forward_evidence": {
            "cohort": parsed_block.name,
            "schema_version": parsed_block.schema_version,
            "source_profile": parsed_block.source_profile,
            "role": parsed_block.role,
            "untouched_outcomes": parsed_block.role == "reserved",
            "evaluation_hours": [low_h, high_h],
            "evaluation_bands": list(domain_bands),
            "block_sample_rate": block_sample_rate,
        },
        "input_path": str(parquet_path),
        "input_sha256": _file_sha256(parquet_path),
        "manifest_path": str(manifest_path),
        "manifest_sha256": _file_sha256(manifest_path),
        "block_sha256": parsed_block.canonical_sha256(),
        "block_dataset_code_sha256": manifest.get("dataset_code_sha256"),
        "dataset_code_sha256": dataset_code_hash(),
        "silver_build_id": manifest.get("silver_build_id"),
        "training_silver_build_id": training_silver_build_id,
        "uv_lock_sha256": _lock_sha256(),
        "package_versions": _package_versions(),
        "cli_argv": list(cli_argv or ()),
        "threads": threads,
        "recipe_sha256": recipe.sha256(),
        "threshold_table": threshold_table,
        "threshold_table_sha256": threshold_table["sha256"],
        "threshold_source_role": threshold_source_role,
        "forward_refit": {
            "fold": fold.name,
            "train_rows": scorer.train_rows,
            "train_positives": scorer.train_positives,
            "calibrate_rows": scorer.calibrate_rows,
            "calibrate_positives": scorer.calibrate_positives,
        },
        "censoring": loaded.censoring,
        "rows": len(data),
        "feature_missingness": loaded.feature_missingness,
        "pooled": pooled,
        "headroom": headroom_rows,
        "headroom_ttd": headroom_ttd,
        "calibration_cells": calibration_cells,
        "threshold_cells": block_threshold_cells,
        "threshold_hold_rate": _block_hold_rate(block_threshold_cells),
        "decision_value": decision_value,
        "audit_breakdowns": audit_breakdowns,
        "predictions": predictions_path.name,
        "predictions_sha256": predictions_sha256,
    }
    (out_dir / "forward_eval.json").write_text(
        json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8"
    )
    return payload
