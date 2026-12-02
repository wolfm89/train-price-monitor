"""Statistical methods and per-cell evaluation-block scoring tests."""

import json
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path

import duckdb
import numpy as np
import pyarrow.parquet as pq
import pytest

from tests.test_eval_blocks import _backtest_config, _block, _nav_rows
from tests.test_training_pipeline import _config, _row, _rows, _write_silver
from tpm_analytics.training.backtest import (
    FoldResult,
    _pooled_cell_metrics,
    _threshold_cells,
    _threshold_floor_tradeoff,
    _threshold_hold_rate,
    _valid_operating_cells,
    load_panel,
    run_backtest,
)
from tpm_analytics.training.cli import main
from tpm_analytics.training.config import FoldConfig, load_config
from tpm_analytics.training.dataset import SourceSpec, build_dataset
from tpm_analytics.training.features import feature_spec
from tpm_analytics.training.model import (
    ModelError,
    TabularData,
    _calibration_stats,
    _cell_threshold,
    _decision_row,
)
from tpm_analytics.training.scoring import (
    build_threshold_table,
    resolve_block_artifact,
    score_eval_block,
    validate_block_for_scoring,
)
from tpm_analytics.training.statistics import (
    anova_binary_icc,
    cluster_cell_threshold,
    feature_varies_within_cluster,
    paired_lift_ci,
    student_t_ci,
    within_cluster_permutation,
)


def test_cluster_threshold_rejects_row_clustered_mutant_and_matches_independent_case() -> None:
    # 1. Row-clustered mutant: 200 rows across 5 dates where outcomes are identical within each date
    #    (4 all-positive dates, 1 all-negative date -> precision 0.80, ICC = 1.0, n_eff = 5).
    y_clustered = np.array([1] * 40 * 4 + [0] * 40, dtype=np.int8)
    scores_clustered = np.full(200, 0.85, dtype=np.float64)
    dates_clustered = np.repeat([f"2026-07-0{d}" for d in range(1, 6)], 40)

    nominal = _cell_threshold(y_clustered, scores_clustered, floor=0.70, min_alerts=30)
    clustered = cluster_cell_threshold(y_clustered, scores_clustered, dates_clustered, floor=0.70, min_alerts=30)
    assert nominal["qualified"] is True
    assert clustered["qualified"] is False
    assert anova_binary_icc(y_clustered, dates_clustered) == pytest.approx(1.0)

    # 2. Single-cluster mutant: 100 positives on 1 date -> rejected (< min_alert_clusters=2).
    one_date = cluster_cell_threshold(
        np.ones(100, dtype=np.int8),
        np.full(100, 0.9),
        np.array(["2026-07-01"] * 100),
        floor=0.70,
        min_alerts=30,
    )
    assert one_date["qualified"] is False

    # 3. Independent across 20 dates (identical positive rate 0.85 in every date -> ICC = 0, deff = 1.0).
    y_ind = np.tile(np.array([1] * 17 + [0] * 3, dtype=np.int8), 20)
    scores_ind = np.full(len(y_ind), 0.85, dtype=np.float64)
    dates_ind = np.repeat([f"2026-07-{d:02d}" for d in range(1, 21)], 20)
    independent = cluster_cell_threshold(y_ind, scores_ind, dates_ind, floor=0.70, min_alerts=30)
    assert independent["qualified"] is True
    assert independent["deff"] == pytest.approx(1.0)
    assert independent["n_eff"] == pytest.approx(400.0)
    assert independent["alert_clusters"] == 20
    assert independent["wilson_lower"] >= 0.70


def _synthetic_fold(
    name: str,
    *,
    qualified: bool,
    threshold: float,
    cal_dates: list[str],
    test_probs: np.ndarray,
    test_y: np.ndarray,
    band_hours: float = 48.0,
) -> FoldResult:
    n = len(test_y)
    dates = np.array([f"2026-08-{(i % 5) + 1:02d}" for i in range(n)])
    snaps = np.array([np.datetime64("2026-08-01T10:00:00", "ms") + np.timedelta64(i, "h") for i in range(n)])
    test = TabularData(
        features={"hours_to_departure": np.full(n, band_hours, dtype=np.float64)},
        y=test_y.astype(np.int8),
        departure_date=dates,
        route_day=np.array([f"r|{d}" for d in dates]),
        headroom=np.full(n, 5, dtype=np.int16),
        price=np.full(n, 50.0, dtype=np.float64),
        check_price=np.where(test_y == 1, 60.0, 48.0).astype(np.float64),
        future_max=np.where(test_y == 1, 60.0, 48.0).astype(np.float64),
        future_observations=np.full(n, 2, dtype=np.int32),
        series=np.array([f"s-{i}" for i in range(n)]),
        snapshot_at=snaps,
        observation_week=np.full(n, "2026-W31"),
        price_cents=np.full(n, 5000, dtype=np.int64),
        check_price_cents=np.where(test_y == 1, 6000, 4800).astype(np.int64),
        chain=np.array([f"c-{i}" for i in range(n)]),
        observation_era=np.full(n, "dense"),
    )
    entry = {
        "headroom_pct": 5,
        "ttd_band": "1-3d",
        "threshold": threshold if qualified else None,
        "alerts": 40 if qualified else 0,
        "precision": 0.85 if qualified else None,
        "recall": 0.50 if qualified else None,
        "wilson_lower": 0.72 if qualified else None,
        "qualified": qualified,
        "rows": 100,
        "positives": 50,
        "calibration_dates": len(cal_dates),
        "calibration_date_values": cal_dates,
        "alert_clusters": len(cal_dates) if qualified else 0,
        "deff": 1.8 if qualified else None,
        "icc": 0.15 if qualified else None,
        "nominal": {
            "threshold": threshold,
            "alerts": 50,
            "precision": 0.82,
            "recall": 0.6,
            "wilson_lower": 0.71,
            "qualified": True,
        },
        "floor_candidates": {
            "30": {
                "threshold": threshold if qualified else None,
                "alerts": 40 if qualified else 0,
                "precision": 0.85 if qualified else None,
                "recall": 0.50 if qualified else None,
                "qualified": qualified,
                "positives": 50,
                "calibration_dates": len(cal_dates),
                "calibration_date_values": cal_dates,
            },
            "50": {
                "threshold": None,
                "alerts": 0,
                "precision": None,
                "recall": None,
                "qualified": False,
                "positives": 50,
                "calibration_dates": len(cal_dates),
                "calibration_date_values": cal_dates,
            },
            "100": {
                "threshold": None,
                "alerts": 0,
                "precision": None,
                "recall": None,
                "qualified": False,
                "positives": 50,
                "calibration_dates": len(cal_dates),
                "calibration_date_values": cal_dates,
            },
        },
    }
    return FoldResult(
        fold=FoldConfig(date(2026, 7, 27), "evaluation", name),
        test=test,
        calibrated=test_probs,
        raw=test_probs,
        climatology=np.full(n, 0.5),
        threshold=threshold,
        threshold_met=qualified,
        train_rate=0.5,
        metrics={},
        bss_climatology=0.1,
        bss_train=0.1,
        probabilities={h: test_probs for h in (1, 5, 10, 20, 30)},
        raw_probabilities={h: test_probs for h in (1, 5, 10, 20, 30)},
        climate={h: np.full(n, 0.5) for h in (1, 5, 10, 20, 30)},
        labels={h: test_y.astype(np.int8) for h in (1, 5, 10, 20, 30)},
        cell_thresholds={(5, "1-3d"): entry},
    )


def test_min_fold_and_min_date_rules_reject_7_date_and_2_of_4_cells(tmp_path: Path) -> None:
    config = load_config(_config(tmp_path))
    probs = np.array([0.9] * 40 + [0.1] * 20, dtype=np.float64)
    y = np.array([1] * 36 + [0] * 4 + [0] * 20, dtype=np.int8)

    # 7-date cell across all 4 qualifying folds -> rejected by min_dates=10.
    seven_dates = [f"2026-07-{d:02d}" for d in range(1, 8)]
    folds_7 = tuple(
        _synthetic_fold(f"f{i}", qualified=True, threshold=0.5, cal_dates=seven_dates, test_probs=probs, test_y=y)
        for i in range(4)
    )
    rows_7 = _threshold_cells(folds_7, config, floor=0.70, min_alerts=30)
    cell_7 = next(r for r in rows_7 if (r["headroom_pct"], r["ttd_band"]) == (5, "1-3d"))
    assert cell_7["operating_point"] is False
    assert cell_7["rejection_reason"] == "insufficient_dates"
    assert cell_7["test_alerts"] == 0
    assert cell_7["lost_vs_nominal_any_fold"] is True

    # 2 of 4 qualifying folds with 12 dates -> rejected by min_fold_fraction=0.75 (requires 3/4).
    twelve_dates = [f"2026-07-{d:02d}" for d in range(1, 13)]
    folds_2of4 = tuple(
        _synthetic_fold(f"f{i}", qualified=(i < 2), threshold=0.5, cal_dates=twelve_dates, test_probs=probs, test_y=y)
        for i in range(4)
    )
    rows_2of4 = _threshold_cells(folds_2of4, config, floor=0.70, min_alerts=30)
    cell_2of4 = next(r for r in rows_2of4 if (r["headroom_pct"], r["ttd_band"]) == (5, "1-3d"))
    assert cell_2of4["operating_point"] is False
    assert cell_2of4["rejection_reason"] == "insufficient_folds"
    assert cell_2of4["required_folds"] == 3
    assert cell_2of4["test_alerts"] == 0

    # 3 of 4 qualifying folds with 12 dates -> passes and counts as substantive (>=100 alerts, >=5% recall).
    folds_3of4 = tuple(
        _synthetic_fold(f"f{i}", qualified=(i < 3), threshold=0.5, cal_dates=twelve_dates, test_probs=probs, test_y=y)
        for i in range(4)
    )
    rows_3of4 = _threshold_cells(folds_3of4, config, floor=0.70, min_alerts=30)
    cell_3of4 = next(r for r in rows_3of4 if (r["headroom_pct"], r["ttd_band"]) == (5, "1-3d"))
    assert cell_3of4["operating_point"] is True
    assert cell_3of4["test_alerts"] == 120
    assert cell_3of4["floor_met"] is True
    hold = _threshold_hold_rate(rows_3of4)
    assert hold["substantive_cells"] == 1
    assert hold["substantive_hold_rate"] == pytest.approx(1.0)
    assert hold["thin_cells"] == 0

    # Non-qualifying fold dates must not count toward min_dates:
    # 3 qualifying folds with 8 dates + 1 non-qualifying fold with 4 new dates -> still only 8 dates -> rejected.
    eight_dates = [f"2026-07-{d:02d}" for d in range(1, 9)]
    four_extra = [f"2026-07-{d:02d}" for d in range(9, 13)]
    folds_nq = (
        *(
            _synthetic_fold(f"q{i}", qualified=True, threshold=0.5, cal_dates=eight_dates, test_probs=probs, test_y=y)
            for i in range(3)
        ),
        _synthetic_fold("nq", qualified=False, threshold=0.5, cal_dates=four_extra, test_probs=probs, test_y=y),
    )
    rows_nq = _threshold_cells(folds_nq, config, floor=0.70, min_alerts=30)
    cell_nq = next(r for r in rows_nq if (r["headroom_pct"], r["ttd_band"]) == (5, "1-3d"))
    assert cell_nq["calibration_dates"] == 8
    assert cell_nq["operating_point"] is False

    # Pooled cell metrics respect valid_cells and distinguish active-threshold coverage (3/4 = 0.75)
    # from operating-cell snapshot share (1.0).
    pooled_valid = _pooled_cell_metrics(folds_3of4, config, valid_cells=_valid_operating_cells(rows_3of4))
    assert pooled_valid["cell_threshold_alerts"] == 120
    assert pooled_valid["assigned_headroom_alert_share"] == pytest.approx(120 / 240)
    assert pooled_valid["covered_snapshot_share"] == pytest.approx(0.75)
    assert pooled_valid["operating_cell_snapshot_share"] == pytest.approx(1.0)
    assert pooled_valid["coverage_by_band"]["1-3d"]["covered_share"] == pytest.approx(0.75)

    pooled_rejected = _pooled_cell_metrics(folds_2of4, config, valid_cells=_valid_operating_cells(rows_2of4))
    assert pooled_rejected["cell_threshold_alerts"] == 0
    assert pooled_rejected["covered_snapshot_share"] == pytest.approx(0.0)

    # Floor trade-off on development folds reports cells lost as min_alerts increases from 30 -> 50 -> 100.
    tradeoff = _threshold_floor_tradeoff(folds_3of4, config, floor=0.70)
    by_min = {row["min_alerts"]: row for row in tradeoff}
    assert by_min[30]["operating_cells"] == 1
    assert by_min[50]["operating_cells"] == 0
    assert by_min[50]["cells_lost_vs_lowest_floor"] == 1


def test_paired_lift_ci_and_per_chain_decision_units_and_sign_convention() -> None:
    # Fixture: two snapshots of chain A (both alert: +10, -5), two of chain B (second alerts: +2, +8),
    # two of chain C (neither alerts: +2, +8), across 4 departure dates.
    chains = np.array(
        [b"M\xc3\xbcnchen-A", b"M\xc3\xbcnchen-A", b"K\xc3\xb6ln-B", b"K\xc3\xb6ln-B", b"C", b"C", b"D", b"D"]
    )
    snaps = np.array(
        [
            np.datetime64("2026-08-01T10:00", "ms"),
            np.datetime64("2026-08-01T11:00", "ms"),
            np.datetime64("2026-08-02T10:00", "ms"),
            np.datetime64("2026-08-02T11:00", "ms"),
            np.datetime64("2026-08-03T10:00", "ms"),
            np.datetime64("2026-08-03T11:00", "ms"),
            np.datetime64("2026-08-04T10:00", "ms"),
            np.datetime64("2026-08-04T11:00", "ms"),
        ]
    )
    dates = np.array(
        ["2026-08-05", "2026-08-05", "2026-08-06", "2026-08-06", "2026-08-07", "2026-08-07", "2026-08-08", "2026-08-08"]
    )
    prices = np.full(8, 50.0)
    savings = np.array([10.0, -5.0, 2.0, 8.0, 2.0, 8.0, -4.0, -6.0])
    alerts = np.array([True, True, False, True, False, False, False, False])
    labels = np.array([1, 0, 0, 1, 0, 1, 0, 0], dtype=np.int8)

    row = _decision_row(
        band="1-3d",
        headroom_pct=5,
        price=prices,
        saving=savings,
        alert=alerts,
        groups=dates,
        replicates=200,
        seed=7,
        labels=labels,
        chain_id=chains,
        snapshot_at=snaps,
    )
    # Per-row vs per-chain: chain A takes first alert (+10), B takes first alert (+8),
    # C and D never alert (0). Baseline cost of waiting is alert-independent chain mean:
    # A=(10-5)/2=2.5, B=(2+8)/2=5.0, C=(2+8)/2=5.0, D=(-4-6)/2=-5.0 -> mean=1.875.
    assert row["rows"] == 8
    assert row["chain_count"] == 4
    assert row["chain_alert_count"] == 2
    assert row["rows_per_chain"] == pytest.approx(2.0)
    assert row["saving_vs_always_wait_eur"] == pytest.approx((10.0 - 5.0 + 8.0) / 8.0)
    assert row["chain_saving_vs_wait_eur"] == pytest.approx((10.0 + 8.0 + 0.0 + 0.0) / 4.0)
    assert row["chain_cost_of_waiting_eur"] == pytest.approx((2.5 + 5.0 + 5.0 - 5.0) / 4.0)
    assert row["chain_saving_vs_wait_eur"] - row["chain_saving_vs_book_eur"] == pytest.approx(
        row["chain_cost_of_waiting_eur"]
    )
    assert row["oracles_descriptive"] is True
    assert row["perfect_breach_vs_wait_eur"] > 0.0
    assert row["perfect_timing_vs_book_eur"] > 0.0
    assert len(row["ci_lift_vs_random_eur"]) == 2
    assert row["ci_lift_vs_random_eur"][0] <= row["lift_vs_random_eur"] <= row["ci_lift_vs_random_eur"][1]
    assert len(row["ci_chain_lift_vs_random_eur"]) == 2

    # Zero-skill i.i.d. random alerts on rising within-band savings must NOT create spurious
    # positive chain lift or shift chain_cost_of_waiting_eur.
    rng = np.random.default_rng(123)
    n_chains, k_snaps = 200, 8
    rand_chains = np.repeat([f"ch-{i}" for i in range(n_chains)], k_snaps)
    rand_snaps = np.tile(
        np.array([np.datetime64("2026-08-01T00:00", "ms") + np.timedelta64(t, "h") for t in range(k_snaps)]),
        n_chains,
    )
    rand_dates = np.repeat([f"2026-08-{(i % 20) + 1:02d}" for i in range(n_chains)], k_snaps)
    rand_prices = np.full(n_chains * k_snaps, 50.0)
    rand_savings = np.tile(np.linspace(0.2, 2.0, k_snaps), n_chains)
    r_low = _decision_row(
        band="14-30d",
        headroom_pct=5,
        price=rand_prices,
        saving=rand_savings,
        alert=rng.random(n_chains * k_snaps) < 0.08,
        groups=rand_dates,
        replicates=200,
        seed=9,
        chain_id=rand_chains,
        snapshot_at=rand_snaps,
    )
    r_high = _decision_row(
        band="14-30d",
        headroom_pct=5,
        price=rand_prices,
        saving=rand_savings,
        alert=rng.random(n_chains * k_snaps) < 0.30,
        groups=rand_dates,
        replicates=200,
        seed=9,
        chain_id=rand_chains,
        snapshot_at=rand_snaps,
    )
    assert r_low["chain_cost_of_waiting_eur"] == pytest.approx(r_high["chain_cost_of_waiting_eur"])
    # Under rising savings, first-alert t_a occurs on average *earlier* than the band midpoint,
    # so random alerts never produce a false positive lift CI.
    assert r_low["ci_chain_lift_vs_random_eur"][0] <= 0.0

    # Single cluster (G=1) returns empty CI list [] instead of a degenerate [x, x].
    assert (
        paired_lift_ci(
            np.array([10.0, -5.0]),
            np.array([True, False]),
            np.array(["2026-08-01", "2026-08-01"]),
            replicates=50,
            seed=1,
        )
        == []
    )

    # Strong positive lift yields a strictly positive paired CI.
    strong_dates = np.repeat([f"2026-08-{d:02d}" for d in range(1, 13)], 4)
    strong_saving = np.tile(np.array([20.0, 20.0, -10.0, -10.0]), 12)
    strong_alert = np.tile(np.array([True, True, False, False]), 12)
    ci = paired_lift_ci(strong_saving, strong_alert, strong_dates, replicates=400, seed=1)
    assert ci[0] > 0.0


def test_within_date_permutation_skips_date_constant_features_and_preserves_clusters() -> None:
    dates = np.array(["2026-07-01"] * 4 + ["2026-07-02"] * 4 + ["2026-07-03"] * 4)
    date_constant = np.array([2] * 4 + [3] * 4 + [4] * 4)
    varying = np.array([10.0, 20.0, 30.0, 40.0] * 3)
    assert feature_varies_within_cluster(date_constant, dates) is False
    assert feature_varies_within_cluster(varying, dates) is True

    rng = np.random.default_rng(42)
    order = within_cluster_permutation(dates, rng)
    # Within-date permutation never swaps rows across dates.
    assert np.array_equal(dates[order], dates)
    assert np.array_equal(date_constant[order], date_constant)

    ci = student_t_ci(np.array([0.01, 0.02, 0.03, 0.02, 0.025]))
    assert ci is not None
    assert ci[0] < 0.021 < ci[1]
    assert student_t_ci(np.array([0.01])) is None


def test_calibration_stats_reports_bin_counts_prevalence_and_no_exact_zero_one() -> None:
    y = np.array([0, 0, 1, 0, 1, 1, 0, 1, 1, 1] * 5, dtype=np.int8)
    probs = np.linspace(0.05, 0.95, len(y))
    stats = _calibration_stats(y, probs, bins=5)
    assert stats["ece_descriptive"] is True
    assert stats["prevalence"] == pytest.approx(float(np.mean(y)))
    assert sum(stats["bin_counts"]) == len(y)
    assert stats["bins_used"] == len(stats["bin_counts"])
    assert 0.0 < stats["min_probability"] <= stats["max_probability"] < 1.0


def test_block_scoring_end_to_end_and_guards(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # Build a synthetic training silver + a labelled development block (with labelled, fare_lost & not_listed rows).
    train_source = tmp_path / "train-silver.parquet"
    _write_silver(train_source, _rows())
    cfg_path = _backtest_config(tmp_path)
    raw = json.loads(cfg_path.read_text())
    # Align two development folds + one forward fold inside _rows() (July-August).
    raw["protocol"]["cutoffs"] = [
        {"cutoff": "2026-07-06", "role": "development", "name": "dev-0706"},
        {"cutoff": "2026-07-13", "role": "development", "name": "dev-0713"},
        {"cutoff": "2026-07-20", "role": "forward", "name": "forward-0720"},
    ]
    raw["calendar"]["feature_set"] = "none"
    raw["model"]["candidates"] = ["logistic"]
    raw["calibration"]["methods"] = ["sigmoid"]
    raw["calibration"]["min_positives"] = 1
    raw["report"]["bootstrap_replicates"] = 20
    raw["report"]["metric_bootstrap_replicates"] = 20
    raw["report"]["threshold_precision_floor"] = 0.0
    raw["report"]["threshold_min_alerts"] = 1
    raw["report"]["threshold_min_dates"] = 2
    raw["report"]["min_eligible_rows"] = 0
    raw["report"]["min_split_positives"] = 0
    raw["report"]["min_band_positives"] = 0
    raw["report"]["min_sparse_band_positives"] = 0
    cfg_path.write_text(json.dumps(raw))
    config = load_config(cfg_path)
    spec = feature_spec("none")

    # Build the training panel.
    train_dir = tmp_path / "train-run"
    con = duckdb.connect()
    try:
        build_dataset(
            con,
            SourceSpec(glob=str(train_source), label="train", build_id="train", manifest_sha256=None),
            config,
            train_dir,
            run_id="train",
            reserved_blocks=(),
        )
    finally:
        con.close()

    # Build a labelled development block (v2 nav-dev-style, containing labelled + fare_lost + not_listed rows).
    block_rows = [
        *_nav_rows(),
        # Add extra labelled rows across 3 departure dates so scoring has multiple clusters.
        *[
            _row(
                observed_at=datetime(2026, 11, 24, 12, 0),
                departure=datetime(2026, 11, 26 + d, 10, 0),
                route="nav",
                train=f"ICE {10 + d}",
                fare=50.0,
                schema_version=2,
                source_profile="dbnav",
                journey_id=f"j-extra-{d}-a",
            )
            for d in range(3)
        ],
        *[
            _row(
                observed_at=datetime(2026, 11, 25, 12, 0),
                departure=datetime(2026, 11, 26 + d, 10, 0),
                route="nav",
                train=f"ICE {10 + d}",
                fare=65.0 if d % 2 == 0 else 45.0,
                schema_version=2,
                source_profile="dbnav",
                journey_id=f"j-extra-{d}-b",
            )
            for d in range(3)
        ],
    ]
    block_source = tmp_path / "block-silver.parquet"
    _write_silver(block_source, block_rows)
    dev_block = _block(name="nav-dev-fixture", role="development", model_fold="forward-0720")
    block_dir = tmp_path / "block-out"
    con = duckdb.connect()
    try:
        build_dataset(
            con,
            SourceSpec(glob=str(block_source), label="block", build_id="block-b1", manifest_sha256=None),
            config,
            block_dir,
            run_id="block",
            block=dev_block,
            reserved_blocks=(),
        )
    finally:
        con.close()

    # Run backtest + score the development block with per-cell thresholds.
    panel = load_panel(train_dir, spec)
    result = run_backtest(panel, config, spec, evaluate_test=False)
    assert "threshold_bound" in result.recipe.rule_settings
    # Verify within-date importance skips departure_weekday (date-constant) and reports t-CIs.
    weekday_imp = next(r for r in result.importance if r["kind"] == "feature" and r["name"] == "departure_weekday")
    assert weekday_imp["varies_within_date"] is False
    assert weekday_imp["within_date_delta_log_loss"] is None
    assert weekday_imp["within_date_skipped_reason"] == "date_constant"
    assert weekday_imp["mean_weighting"] == "equal_date_weighted"
    if weekday_imp["ci_delta_log_loss_t"] is not None:
        lo_t, hi_t = weekday_imp["ci_delta_log_loss_t"]
        assert lo_t <= weekday_imp["delta_log_loss"] <= hi_t

    # Build a threshold table with distinct per-cell thresholds (and one disabled cell) to prove per-cell application.
    custom_cells = [
        {
            "headroom_pct": h,
            "ttd_band": b,
            "operating_point": (b == "1-3d"),
            "median_threshold": 0.0000001 if (h == 1 and b == "1-3d") else (0.9999999 if b == "1-3d" else None),
            "qualifying_folds": 2 if b == "1-3d" else 0,
            "required_folds": 2,
            "folds": 2,
            "calibration_dates": 10,
        }
        for h in config.label.headroom_pct
        for b in ("1-3d", "3-5d", "5-7d", "7-14d", "14-30d")
    ]
    eval_out = tmp_path / "score-out"
    eval_out.mkdir()
    scored = score_eval_block(
        eval_out,
        panel,
        config,
        result.recipe,
        spec,
        block_dir,
        threshold_cells=custom_cells,
        threshold_source_role="development",
        allow_reserved=False,
        canonical_blocks={},
    )
    assert scored["eval_block"] == "nav-dev-fixture"
    assert scored["production_estimand"] == "v1_model_on_v2_nav"
    assert scored["input_sha256"]
    assert scored["recipe_sha256"] == result.recipe.sha256()
    assert (
        scored["threshold_table_sha256"]
        == build_threshold_table(custom_cells, source_role="development", floor=0.0)["sha256"]
    )
    # Block hold-rate omits backtest-only nominal diff keys.
    assert "cells_lost_vs_nominal_any_fold" not in scored["threshold_hold_rate"]
    # NULL history_first_era maps to "none", never "__missing__".
    assert "__missing__" not in scored["audit_breakdowns"]["history_first_era"]
    # Censored rows (fare_lost + not_listed) are excluded from scored rows and recorded in censoring.
    assert scored["censoring"]["fare_lost"] == 1
    assert scored["censoring"]["not_listed"] == 1
    assert scored["rows"] == scored["censoring"]["labelled_rows"]
    # Per-cell thresholds: headroom 1 on 1-3d alerts (threshold 0.0000001), headroom 5 on 1-3d never alerts (0.9999999),
    # and 3-5d (operating_point=False) never alerts.
    by_cell = {(c["headroom_pct"], c["ttd_band"]): c for c in scored["threshold_cells"]}
    assert by_cell[(1, "1-3d")]["test_alerts"] > 0
    assert by_cell[(5, "1-3d")]["test_alerts"] == 0
    if (1, "3-5d") in by_cell:
        assert by_cell[(1, "3-5d")]["operating_point"] is False
        assert by_cell[(1, "3-5d")]["test_alerts"] == 0
    assert (eval_out / "forward_eval.json").is_file()
    assert (eval_out / "forward_predictions.parquet").is_file()
    pred_rows = pq.read_table(eval_out / "forward_predictions.parquet").to_pylist()
    assert len(pred_rows) == scored["rows"]
    assert all(0.0 < row["score"] < 1.0 for row in pred_rows)

    # Empty threshold table is refused.
    with pytest.raises(ModelError, match="empty threshold table"):
        score_eval_block(
            eval_out,
            panel,
            config,
            result.recipe,
            spec,
            block_dir,
            threshold_cells=[],
            threshold_source_role="evaluation",
            allow_reserved=False,
            canonical_blocks={},
        )

    # Guard 1: v2-trained model on schema-1 block is refused.
    pq_path, mf_path = resolve_block_artifact(block_dir)
    manifest_orig = json.loads(mf_path.read_text())
    v1_mf = tmp_path / "v1-mf.json"
    v1_block_raw = {
        **manifest_orig["block"],
        "schema_version": 1,
        "source_profile": "dbweb",
        "observed_start": "2026-10-01T00:00:00Z",
        "observed_end": "2026-10-05T00:00:00Z",
    }
    v1_mf.write_text(json.dumps({**manifest_orig, "block": v1_block_raw, "block_sha256": None}))
    with pytest.raises(ModelError, match="v2-trained model on schema-1"):
        validate_block_for_scoring(
            pq_path,
            v1_mf,
            spec,
            allow_reserved=False,
            canonical_blocks={},
            expected_fold="forward-0720",
            model_schema_version=2,
        )

    # Guard 2: reserved block without --allow-reserved is refused; sampled/incomplete reserved is refused.
    res_mf = tmp_path / "res-mf.json"
    res_mf.write_text(json.dumps({**manifest_orig, "role": "reserved"}))
    with pytest.raises(ModelError, match="is reserved"):
        validate_block_for_scoring(
            pq_path, res_mf, spec, allow_reserved=False, canonical_blocks={}, expected_fold="forward-0720"
        )
    sampled_res_mf = tmp_path / "sampled-res-mf.json"
    sampled_res_mf.write_text(
        json.dumps({**manifest_orig, "role": "reserved", "sampler": {"effective_sample_rate": 0.5}})
    )
    with pytest.raises(ModelError, match="built on a sample"):
        validate_block_for_scoring(
            pq_path, sampled_res_mf, spec, allow_reserved=True, canonical_blocks={}, expected_fold="forward-0720"
        )
    immature_res_mf = tmp_path / "immature-res-mf.json"
    immature_res_mf.write_text(json.dumps({**manifest_orig, "role": "reserved", "labels_complete": False}))
    with pytest.raises(ModelError, match="complete label maturity"):
        validate_block_for_scoring(
            pq_path, immature_res_mf, spec, allow_reserved=True, canonical_blocks={}, expected_fold="forward-0720"
        )

    # Guard 3: forged manifest over reserved Parquet bounds is refused.
    fake_canonical = {
        "nav-res": _block(
            name="nav-res",
            role="reserved",
            model_fold="forward-0720",
            observed_start="2026-11-24T00:00:00Z",
            observed_end="2026-11-26T00:00:00Z",
        )
    }
    forged_mf = tmp_path / "forged-mf.json"
    forged_block_raw = {
        **manifest_orig["block"],
        "observed_start": "2026-11-20T00:00:00Z",
        "observed_end": "2026-11-22T00:00:00Z",
    }
    forged_mf.write_text(json.dumps({**manifest_orig, "block": forged_block_raw, "block_sha256": None}))
    with pytest.raises(ModelError, match="Parquet overlaps canonical reserved block nav-res"):
        validate_block_for_scoring(
            pq_path,
            forged_mf,
            spec,
            allow_reserved=False,
            canonical_blocks=fake_canonical,
            expected_fold="forward-0720",
        )

    # Guard 4: tampered Parquet file fails input hash check.
    tampered = tmp_path / "tampered.parquet"
    tampered.write_bytes(pq_path.read_bytes() + b"x")
    with pytest.raises(ModelError, match="input hash mismatch"):
        validate_block_for_scoring(
            tampered, mf_path, spec, allow_reserved=False, canonical_blocks={}, expected_fold="forward-0720"
        )

    # CLI happy path: --score-block on development block runs end-to-end, writes manifest/report/forward_eval.
    cli_out = tmp_path / "cli-ok"
    assert (
        main(
            [
                "--config",
                str(cfg_path),
                "--source",
                str(train_source),
                "--score-block",
                str(block_dir),
                "--out",
                str(cli_out),
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert (cli_out / "forward_eval.json").is_file()
    cli_manifest = json.loads((cli_out / "manifest.json").read_text())
    assert cli_manifest["production_estimand"] == "v1_model_on_v2_nav"
    assert cli_manifest["forward_evidence"]["cohort"] == "nav-dev-fixture"
    assert cli_manifest["predictions_digest"]["sha256"]
    assert cli_manifest["uv_lock_sha256"]
    report_text = (cli_out / "report.md").read_text()
    assert "cluster-adjusted Wilson" in report_text
    assert "Development minimum-alert floor trade-off" in report_text
    assert "Within-date permutation and a date-level interval are future refinements" not in report_text
    assert "Evaluation folds were not scored." in report_text
    for banned in ("beats booking now", "cheapest fare", "best time to buy", "book early"):
        assert banned not in report_text.lower()

    # CLI guards: conflicting flags and static config refused.
    assert (
        main(
            [
                "--config",
                str(cfg_path),
                "--source",
                str(train_source),
                "--score-block",
                str(block_dir),
                "--profile",
                "--out",
                str(tmp_path / "cli-bad"),
            ]
        )
        == 2
    )
    assert "--score-block" in capsys.readouterr().err
    static_cfg = _config(tmp_path)
    assert (
        main(
            [
                "--config",
                str(static_cfg),
                "--source",
                str(train_source),
                "--score-block",
                str(block_dir),
                "--out",
                str(tmp_path / "cli-static"),
            ]
        )
        == 2
    )
    assert "requires a backtest config" in capsys.readouterr().err


def test_load_eval_block_checks_integer_cents_categorical_missingness_and_168h_edge(tmp_path: Path) -> None:
    """NULL categoricals report >0 missingness, 168.0 h is excluded from <168, and bad labels fail."""
    rows = [
        _row(
            observed_at=datetime(2026, 11, 24, 12, 0),
            departure=datetime(2026, 11, 26, 12, 0),
            route="nav",
            train="ICE 1",
            fare=50.0,
            load_factor_ordinal=None,
            schema_version=2,
            source_profile="dbnav",
            journey_id="j-a",
        ),
        _row(
            observed_at=datetime(2026, 11, 25, 12, 0),
            departure=datetime(2026, 11, 26, 12, 0),
            route="nav",
            train="ICE 1",
            fare=60.0,
            load_factor_ordinal=None,
            schema_version=2,
            source_profile="dbnav",
            journey_id="j-a2",
        ),
        # Exact 168.0 h to departure: must be excluded when upper_inclusive=False so no 7-14d row leaks.
        _row(
            observed_at=datetime(2026, 11, 24, 12, 0),
            departure=datetime(2026, 12, 1, 12, 0),
            route="nav",
            train="ICE 2",
            fare=50.0,
            schema_version=2,
            source_profile="dbnav",
            journey_id="j-b",
        ),
        _row(
            observed_at=datetime(2026, 11, 25, 12, 0),
            departure=datetime(2026, 12, 1, 12, 0),
            route="nav",
            train="ICE 2",
            fare=60.0,
            schema_version=2,
            source_profile="dbnav",
            journey_id="j-b2",
        ),
    ]
    source = tmp_path / "edge-silver.parquet"
    _write_silver(source, rows)
    cfg = load_config(_config(tmp_path))
    cfg = replace(cfg, calendar=replace(cfg.calendar, feature_set="none"))
    block = _block(name="nav-edge", role="development", max_hours_to_departure=168)
    out = tmp_path / "edge-block"
    con = duckdb.connect()
    try:
        build_dataset(
            con,
            SourceSpec(glob=str(source), label="edge", build_id="edge", manifest_sha256=None),
            cfg,
            out,
            run_id="edge",
            block=block,
            reserved_blocks=(),
        )
    finally:
        con.close()

    from tpm_analytics.training.scoring import load_eval_block

    pq_path = out / "eval_block" / "nav-edge.parquet"
    spec = feature_spec("none")
    loaded = load_eval_block(pq_path, spec, hours_range=(24.0, 168.0), upper_inclusive=False)
    assert len(loaded.data) == 1
    assert loaded.feature_missingness["load_factor_ordinal"] == pytest.approx(1.0)

    # Flipping breached_next_day fails integer-cent verification.
    table = pq.read_table(pq_path)
    py_rows = table.to_pylist()
    for item in py_rows:
        if item["breached_next_day"] is not None:
            item["breached_next_day"] = 1 - int(item["breached_next_day"])
    corrupted = tmp_path / "corrupted.parquet"
    import pyarrow as pa

    pq.write_table(pa.Table.from_pylist(py_rows, schema=table.schema), corrupted)
    with pytest.raises(ModelError, match="integer-cent breach rule"):
        load_eval_block(corrupted, spec, hours_range=(24.0, 168.0), upper_inclusive=False)
