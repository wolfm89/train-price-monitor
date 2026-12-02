"""Labelled evaluation blocks built by ``--eval-block`` and checked by ``--block-qa``."""

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from tests.test_training_pipeline import _config, _row, _rows, _write_silver
from tpm_analytics.training.blocks import EvalBlock, parse_blocks
from tpm_analytics.training.cli import main
from tpm_analytics.training.config import ConfigError, load_config
from tpm_analytics.training.dataset import BLOCK_AUDIT_COLUMNS, DatasetError, SourceSpec, build_dataset

DEPARTURE = datetime(2026, 11, 27, 10, 0)
SNAPSHOT = datetime(2026, 11, 24, 12, 0)
CHECK = datetime(2026, 11, 25, 12, 0)


def _nav(
    observed_at: datetime,
    train: str,
    fare: float | None,
    *,
    departure: datetime = DEPARTURE,
    route: str = "nav",
) -> dict[str, object]:
    row = _row(
        observed_at=observed_at,
        departure=departure,
        route=route,
        train=train,
        fare=0.0,
        schema_version=2,
        source_profile="dbnav",
        journey_id=f"j-{route}-{train}-{observed_at:%d%H%M}",
    )
    row["fare_lowest_eur"] = fare
    return row


def _web(observed_at: datetime, train: str, fare: float, *, departure: datetime = DEPARTURE) -> dict[str, object]:
    return _row(
        observed_at=observed_at,
        departure=departure,
        route="nav",
        train=train,
        fare=fare,
        schema_version=2,
        source_profile="dbweb",
        journey_id=f"j-{train}-{observed_at:%d%H%M}",
    )


def _v1(observed_at: datetime, train: str, fare: float, *, departure: datetime = DEPARTURE) -> dict[str, object]:
    return _row(observed_at=observed_at, departure=departure, route="nav", train=train, fare=fare)


def _nav_rows() -> list[dict[str, object]]:
    """One route-day across all three source eras.

    ``ICE 1`` keeps its itinerary key from v1 through v2-nav (earliest era: ``v1``).
    ``IC 9`` starts in v2-web and disappears at the check (earliest era: ``v2-web``).
    The regional train is ``4524`` on the web API and ``RE5`` on the Navigator API, so it starts a
    new series in v2-nav (no prior history); at the check it is listed without a fare.
    """
    return [
        _v1(datetime(2026, 11, 10, 12, 0), "ICE 1", 50.0),
        _v1(datetime(2026, 11, 12, 12, 0), "ICE 1", 50.0),
        _web(datetime(2026, 11, 15, 12, 0), "ICE 1", 52.0),
        _web(datetime(2026, 11, 20, 12, 0), "ICE 1", 52.0),
        _web(datetime(2026, 11, 20, 12, 0), "IC 9", 38.0),
        _web(datetime(2026, 11, 20, 12, 0), "4524", 30.0),
        _nav(SNAPSHOT, "ICE 1", 55.0),
        _nav(SNAPSHOT, "RE5", 30.0),
        _nav(SNAPSHOT, "IC 9", 40.0),
        _nav(CHECK, "ICE 1", 60.0),
        _nav(CHECK, "RE5", None),
        # After the maturity cutoff (block end + 28 h): proves labels_complete without being read as a check.
        _nav(datetime(2026, 11, 26, 12, 0), "ICE 1", 99.0),
    ]


def _block(**overrides: object) -> EvalBlock:
    raw: dict[str, object] = {
        "name": "nav-test",
        "role": "development",
        "registered_at": "2026-12-01",
        "purpose": "test",
        "model_fold": None,
        "schema_version": 2,
        "source_profile": "dbnav",
        "observed_start": "2026-11-23T16:29:00Z",
        "observed_end": "2026-11-25T00:00:00Z",
    }
    raw.update(overrides)
    return parse_blocks({"version": 1, "blocks": [raw]})[str(raw["name"])]


def _backtest_config(tmp_path: Path) -> Path:
    path = _config(tmp_path)
    raw = json.loads(path.read_text())
    raw["protocol"] = json.loads((Path(__file__).resolve().parents[1] / "config" / "training.json").read_text())[
        "protocol"
    ]
    path.write_text(json.dumps(raw), encoding="utf-8")
    return path


def _build_block(
    tmp_path: Path,
    rows: list[dict[str, object]],
    block: EvalBlock,
    excluded: tuple[EvalBlock, ...] = (),
    *,
    block_sample_rate: float = 1.0,
    run_name: str = "run",
    allow_reserved: bool | None = None,
) -> tuple[Path, dict[str, Any]]:
    source = tmp_path / f"{run_name}-silver.parquet"
    _write_silver(source, rows)
    connection = duckdb.connect()
    try:
        stats = build_dataset(
            connection,
            SourceSpec(glob=str(source), label="test", build_id="test", manifest_sha256=None),
            load_config(_config(tmp_path)),
            tmp_path / run_name,
            run_id="block",
            block=block,
            excluded_blocks=excluded,
            block_sample_rate=block_sample_rate,
            blocks_sha256="test",
            reserved_blocks=(),
            allow_reserved=(block.role == "reserved") if allow_reserved is None else allow_reserved,
        )
    finally:
        connection.close()
    assert stats.splits == ()
    manifest = json.loads((tmp_path / run_name / "eval_block_manifest.json").read_text())
    return tmp_path / run_name / "eval_block" / f"{block.name}.parquet", manifest


def _rows_for(path: Path) -> list[dict[str, Any]]:
    return pq.read_table(path).to_pylist()


def _dense_day_rows(
    day: datetime, *, interval_hours: int = 1, route_count: int = 2, departure_offset_days: int = 4
) -> list[dict[str, Any]]:
    """Generate scrapes across one UTC day with a given cadence and route count."""
    departure = day + timedelta(days=departure_offset_days, hours=12)
    rows: list[dict[str, Any]] = []
    hour = 0
    while hour < 24:
        ts = day + timedelta(hours=hour, minutes=15)
        for route_idx in range(route_count):
            rows.append(_nav(ts, "ICE 1", 50.0 + hour, departure=departure, route=f"r{route_idx}"))
        hour += interval_hours
    return rows


def test_v2_block_uses_cross_era_history_and_records_provenance(tmp_path: Path) -> None:
    path, manifest = _build_block(tmp_path, _nav_rows(), _block())
    rows = _rows_for(path)

    assert len(rows) == 3
    assert {row["split"] for row in rows} == {"nav-test"}
    assert {row["source_profile"] for row in rows} == {"dbnav"}
    assert {row["schema_version"] for row in rows} == {2}
    assert {row["snapshot_at"] for row in rows} == {SNAPSHOT}
    assert set(BLOCK_AUDIT_COLUMNS) <= set(rows[0])

    ice = next(row for row in rows if row["price_eur"] == 55.0)
    assert ice["label_observed"] is True
    assert ice["censor_reason"] is None
    assert ice["check_price_eur"] == 60.0
    # The itinerary key survives the schema cutover, so v1 rows are part of the history.
    assert ice["history_depth_h"] == pytest.approx(14 * 24)
    assert ice["history_crosses_source"] is True
    assert ice["history_first_era"] == "v1"
    assert ice["source_era"] == "v2-nav"

    regional = next(row for row in rows if row["price_eur"] == 30.0)
    assert regional["censor_reason"] == "fare_lost"
    assert regional["fare_lost"] is True
    assert regional["label_observed"] is False
    assert regional["history_crosses_source"] is False
    assert regional["history_first_era"] is None

    vanished = next(row for row in rows if row["price_eur"] == 40.0)
    assert vanished["censor_reason"] == "not_listed"
    assert vanished["history_crosses_source"] is True
    assert vanished["history_first_era"] == "v2-web"

    summary = manifest["summary"]
    assert summary["rows"] == 3
    assert summary["eligible"] == 3
    assert summary["labelled"] == 1
    assert summary["listing_fallback"]["fare_lost"] == 1
    assert summary["listing_fallback"]["share_of_unlisted"] == pytest.approx(0.5)
    assert summary["censoring"]

    # Provenance parity with block scoring.
    assert manifest["manifest_version"] == 1
    assert manifest["role"] == "development"
    assert manifest["labels_complete"] is True
    assert manifest["effective_observed_end"].startswith("2026-11-25T00:00:00")
    assert manifest["effective_label_end"].startswith("2026-11-26T04:00:00")
    assert manifest["maturity_cutoff"] == manifest["effective_label_end"]
    assert manifest["excluded_source_rows"] == 0
    assert manifest["dataset_code_sha256"]
    assert manifest["uv_lock_sha256"]
    assert manifest["calendar_version"]
    assert manifest["calendar_feature_set"] == "full"
    assert manifest["strict_chains"] is False
    assert manifest["resample"]["inner_bin_hours"] == 1
    assert manifest["sampler"]["effective_sample_rate"] == 1.0
    assert manifest["scoring_population"]["label_column"] == "label_observed"
    assert manifest["block_sha256"]
    assert manifest["artifact_sha256"]
    assert manifest["content_digest"]["rows"] == 3
    # Every UTC day intersecting [11-23 16:29, 11-25 00:00) is emitted, including zero-scrape days.
    assert [item["day"] for item in manifest["daily_quality"]] == ["2026-11-23", "2026-11-24"]
    assert manifest["daily_quality"][0]["target_scrapes"] == 0
    assert manifest["daily_quality"][1]["target_scrapes"] == 1

    roles = json.loads((tmp_path / "run" / "eval_block_column_roles.json").read_text())
    assert set(BLOCK_AUDIT_COLUMNS) <= set(roles["audit"])
    assert not set(BLOCK_AUDIT_COLUMNS) & set(roles["features"])


def test_block_window_is_half_open(tmp_path: Path) -> None:
    rows = [
        *_nav_rows(),
        _nav(datetime(2026, 11, 23, 16, 29), "ICE 2", 70.0),
        _nav(datetime(2026, 11, 25, 0, 0), "ICE 2", 71.0),
    ]
    path, _ = _build_block(tmp_path, rows, _block())
    snapshots = {(row["price_eur"], row["snapshot_at"]) for row in _rows_for(path)}
    assert (70.0, datetime(2026, 11, 23, 16, 29)) in snapshots
    assert all(snapshot_at < datetime(2026, 11, 25) for _, snapshot_at in snapshots)


def test_reserved_exclusion_covers_extension_window_and_rejects_history_collision(tmp_path: Path) -> None:
    # Reserved block covers 11-26..11-27 with extension to 11-29; dev block ends 11-24 20:00 (>=28 h earlier).
    reserved = _block(
        name="nav-reserved",
        role="reserved",
        model_fold="forward-0914",
        observed_start="2026-11-26T00:00:00Z",
        observed_end="2026-11-27T00:00:00Z",
        qa={
            "min_target_scrapes_per_day": 1,
            "max_outage_hours": 24,
            "min_passing_days": 1,
            "extend_until": "2026-11-29T00:00:00Z",
        },
    )
    dev = _block(observed_start="2026-11-23T16:29:00Z", observed_end="2026-11-24T20:00:00Z")
    path, manifest = _build_block(tmp_path, _nav_rows(), dev, excluded=(reserved,), run_name="clean")
    rows = _rows_for(path)
    ice = next(row for row in rows if row["price_eur"] == 55.0)
    assert ice["label_observed"] is True
    assert ice["check_price_eur"] == 60.0
    assert manifest["excluded_blocks"] == ["nav-reserved"]
    assert manifest["excluded_source_rows"] == 0

    # Direct build_dataset refuses a reserved block without allow_reserved=True.
    with pytest.raises(DatasetError, match="allow_reserved=True"):
        _build_block(tmp_path, _nav_rows(), reserved, run_name="direct-no-allow", allow_reserved=False)

    # A later development block whose history (prior scrapes of its departures) falls inside reserved fails loudly.
    after_dep = datetime(2026, 12, 2, 10, 0)
    after_rows = [
        _nav(datetime(2026, 11, 27, 12, 0), "ICE 8", 50.0, departure=after_dep),
        _nav(datetime(2026, 11, 29, 12, 0), "ICE 8", 55.0, departure=after_dep),
        _nav(datetime(2026, 11, 30, 12, 0), "ICE 8", 60.0, departure=after_dep),
    ]
    after_block = _block(name="nav-after", observed_start="2026-11-29T00:00:00Z", observed_end="2026-11-30T00:00:00Z")
    with pytest.raises(DatasetError, match="source rows before label maturity"):
        _build_block(tmp_path, after_rows, after_block, excluded=(reserved,), run_name="history-collision")


def test_reserved_block_manifest_withholds_outcomes_and_enforces_maturity(tmp_path: Path) -> None:
    reserved = _block(name="nav-reserved", role="reserved", model_fold="forward-0914", min_eligible_snapshots=1)
    _, manifest = _build_block(tmp_path, _nav_rows(), reserved, run_name="mature")
    summary = manifest["summary"]
    assert summary["outcomes"] == "withheld: reserved block"
    assert "censoring" not in summary
    assert "listing_fallback" not in summary
    assert summary["floors"]["eligible"] == {"minimum": 1, "value": 3, "sampled": False, "passes": True}
    assert {"rows", "eligible", "labelled"} <= set(summary)

    # Drop the post-maturity row so source ends before observed_end + 28 h: reserved fails, development warns.
    immature_rows = [row for row in _nav_rows() if row["observed_at"] != datetime(2026, 11, 26, 12, 0)]
    with pytest.raises(DatasetError, match="not mature yet"):
        _build_block(tmp_path, immature_rows, reserved, run_name="immature-res")

    _, dev_manifest = _build_block(tmp_path, immature_rows, _block(), run_name="immature-dev")
    assert dev_manifest["labels_complete"] is False
    assert any("maturity cutoff" in item for item in dev_manifest["warnings"])


def test_block_floors_count_the_evaluation_domain_only(tmp_path: Path) -> None:
    far = datetime(2026, 12, 5, 10, 0)
    rows = [
        *_nav_rows(),
        *(
            _row(
                observed_at=observed_at,
                departure=far,
                route="nav",
                train="ICE 7",
                fare=80.0,
                schema_version=2,
                source_profile="dbnav",
                journey_id=f"j-far-{observed_at:%d}",
            )
            for observed_at in (SNAPSHOT, CHECK)
        ),
    ]
    block = _block(
        name="nav-reserved",
        role="reserved",
        model_fold="forward-0914",
        min_eligible_snapshots=4,
        min_departure_dates_per_band=1,
        max_hours_to_departure=168,
    )
    _, manifest = _build_block(tmp_path, rows, block)
    summary = manifest["summary"]
    assert summary["eligible"] == 4
    domain = summary["evaluation_domain"]
    assert domain["hours_to_departure"] == [24, 168]
    assert domain["bands"] == ["1-3d", "3-5d", "5-7d"]
    assert domain["eligible"] == 3
    assert domain["eligible_departure_dates_per_band"] == {"1-3d": 1, "3-5d": 0, "5-7d": 0}
    assert summary["floors"]["eligible"] == {"minimum": 4, "value": 3, "sampled": False, "passes": False}
    assert summary["floors"]["departure_dates_per_band"] == {"minimum": 1, "sampled": False, "passes": False}
    assert manifest["block"]["max_hours_to_departure"] == 168
    assert manifest["block"]["amendments"] == []


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (_v1(SNAPSHOT, "ICE 5", 45.0), "not schema 2"),
        (_web(SNAPSHOT, "ICE 6", 45.0), "not from source dbnav"),
        # Wrong-era row inside the [observed_end, observed_end + 28 h) check-target tail is also caught.
        (_web(CHECK, "ICE 7", 45.0), "not from source dbnav"),
    ],
)
def test_block_rejects_rows_from_another_era_in_window_or_check_tail(
    tmp_path: Path, extra: dict[str, object], message: str
) -> None:
    with pytest.raises(DatasetError, match=message):
        _build_block(tmp_path, [*_nav_rows(), extra], _block())


def test_empty_block_raises_clear_error(tmp_path: Path) -> None:
    empty = _block(observed_start="2026-11-28T00:00:00Z", observed_end="2026-11-29T00:00:00Z")
    with pytest.raises(DatasetError, match="has no snapshots"):
        _build_block(tmp_path, _nav_rows(), empty)


def test_block_sample_rate_is_deterministic_and_records_effective_rate(tmp_path: Path) -> None:
    rows = [
        *_dense_day_rows(datetime(2026, 11, 24), interval_hours=6, route_count=10, departure_offset_days=4),
        *_dense_day_rows(datetime(2026, 11, 25), interval_hours=6, route_count=10, departure_offset_days=3),
    ]
    block = _block(observed_start="2026-11-24T00:00:00Z", observed_end="2026-11-25T00:00:00Z", min_eligible_snapshots=1)
    _, first = _build_block(tmp_path, rows, block, block_sample_rate=0.5, run_name="sample-a")
    _, second = _build_block(tmp_path, rows, block, block_sample_rate=0.5, run_name="sample-b")
    assert first["content_digest"] == second["content_digest"]
    assert first["sampler"]["requested_sample_rate"] == 0.5
    assert first["sampler"]["effective_sample_rate"] == 0.5
    assert first["summary"]["floors"]["eligible"]["sampled"] is True

    # A rate below 1e-4 quantises to 1/10000 and records the true effective rate.
    _, quantised = _build_block(tmp_path, rows, block, block_sample_rate=0.50004, run_name="sample-quant")
    assert quantised["sampler"]["requested_sample_rate"] == 0.50004
    assert quantised["sampler"]["effective_sample_rate"] == 0.5
    assert quantised["sampler"]["threshold_of_10000"] == 5000
    assert quantised["content_digest"] == first["content_digest"]


def test_v1_block_labels_later_v1_departures_and_caps_maturity_at_departure_end(tmp_path: Path) -> None:
    departure = datetime(2026, 10, 5, 10, 0)
    rows = [
        _row(
            observed_at=departure - timedelta(days=days),
            departure=departure,
            route="v1r",
            train="ICE 3",
            fare=40.0 + days,
        )
        for days in range(2, 8)
    ]
    # Add a late v1 row on 2026-10-13 00:00 so departure_end + 1d is covered even though observed_end + 28 h is not.
    rows.append(
        _row(
            observed_at=datetime(2026, 10, 13, 0, 0),
            departure=datetime(2026, 10, 14, 10, 0),
            route="v1r",
            train="ICE 4",
            fare=50.0,
        )
    )
    block = _block(
        name="v1-test",
        role="reserved",
        model_fold="forward-0914",
        schema_version=1,
        source_profile="dbweb",
        observed_start="2026-09-28T00:00:00Z",
        observed_end="2026-10-13T18:00:00Z",
        departure_start="2026-10-01",
        departure_end="2026-10-12",
    )
    path, manifest = _build_block(tmp_path, rows, block)
    built = _rows_for(path)
    assert len(built) == 6
    assert {row["schema_version"] for row in built} == {1}
    assert manifest["effective_label_end"] == "2026-10-13T00:00:00+00:00"
    assert manifest["labels_complete"] is True
    assert manifest["summary"]["labelled"] == 5


def test_qa_gate_catches_gaps_and_extends_window(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # Nominal window: 11-24..11-26 (2 days). Day 11-24 passes; day 11-25 has a 5 h interior outage (fails).
    # Extension day 11-26 passes, so effective_observed_end extends to 11-27.
    day_24 = _dense_day_rows(datetime(2026, 11, 24), interval_hours=1, route_count=2, departure_offset_days=5)
    day_25_gapped = [
        row
        for row in _dense_day_rows(datetime(2026, 11, 25), interval_hours=1, route_count=2, departure_offset_days=4)
        if not (datetime(2026, 11, 25, 4, 0) <= row["observed_at"] < datetime(2026, 11, 25, 8, 0))
    ]
    day_26 = _dense_day_rows(datetime(2026, 11, 26), interval_hours=1, route_count=2, departure_offset_days=4)
    day_27 = _dense_day_rows(datetime(2026, 11, 27), interval_hours=1, route_count=2, departure_offset_days=4)
    day_28_maturity = [_nav(datetime(2026, 11, 28, 6, 0), "ICE 1", 70.0, departure=datetime(2026, 12, 1, 12, 0))]
    source = tmp_path / "qa-silver.parquet"
    _write_silver(source, [*day_24, *day_25_gapped, *day_26, *day_27, *day_28_maturity])

    blocks = tmp_path / "blocks.json"
    blocks.write_text(
        json.dumps(
            {
                "version": 1,
                "blocks": [
                    {
                        "name": "nav-qa-res",
                        "role": "reserved",
                        "registered_at": "2026-12-01",
                        "purpose": "qa extension test",
                        "model_fold": "forward-0914",
                        "schema_version": 2,
                        "source_profile": "dbnav",
                        "observed_start": "2026-11-24T00:00:00Z",
                        "observed_end": "2026-11-26T00:00:00Z",
                        "qa": {
                            "min_target_scrapes_per_day": 40,
                            "max_outage_hours": 2,
                            "min_passing_days": 2,
                            "extend_until": "2026-11-28T00:00:00Z",
                        },
                    }
                ],
            }
        )
    )
    config = _backtest_config(tmp_path)
    base = ["--config", str(config), "--source", str(source), "--blocks", str(blocks)]

    # --block-qa works on a reserved block WITHOUT --allow-reserved and emits every day.
    assert main([*base, "--block-qa", "nav-qa-res", "--out", str(tmp_path / "qa-out")]) == 0
    capsys.readouterr()
    qa_report = json.loads((tmp_path / "qa-out" / "block_qa.json").read_text())
    assert qa_report["qa"]["passing_days"] == 2
    assert qa_report["qa"]["failing_days"] == 1
    assert qa_report["qa"]["failing_covered_days"] == 1
    assert qa_report["qa"]["covered_days"] == 3
    assert qa_report["qa"]["uncovered_days"] == 0
    assert qa_report["qa"]["extended_days"] == 1
    assert qa_report["qa"]["effective_observed_end"] == "2026-11-27T00:00:00+00:00"
    assert qa_report["qa"]["passes"] is True
    assert qa_report["labels_complete"] is True
    assert qa_report["ready_to_build"] is True
    assert "git_sha" in qa_report
    by_day = {item["day"]: item for item in qa_report["daily_quality"]}
    assert by_day["2026-11-24"]["passes"] is True
    assert by_day["2026-11-25"]["passes"] is False
    assert by_day["2026-11-25"]["max_gap_hours"] > 4.0
    assert by_day["2026-11-26"]["included"] is True
    assert by_day["2026-11-27"]["included"] is False

    # Mid-window check: with only 11-24 (pass) and 11-25 (fail) covered and 11-26..11-27 uncovered,
    # only 1 extension day is owed (does not jump to extend_until=11-28).
    mid_source = tmp_path / "qa-mid.parquet"
    _write_silver(
        mid_source,
        [
            *day_24,
            *day_25_gapped,
            _nav(datetime(2026, 11, 26, 1, 0), "ICE 1", 60.0, departure=datetime(2026, 11, 30, 12, 0)),
        ],
    )
    assert (
        main(
            [
                "--config",
                str(config),
                "--source",
                str(mid_source),
                "--blocks",
                str(blocks),
                "--block-qa",
                "nav-qa-res",
                "--out",
                str(tmp_path / "qa-mid-out"),
            ]
        )
        == 0
    )
    capsys.readouterr()
    mid_qa = json.loads((tmp_path / "qa-mid-out" / "block_qa.json").read_text())
    assert mid_qa["qa"]["extended_days"] == 1
    assert mid_qa["qa"]["effective_observed_end"] == "2026-11-27T00:00:00+00:00"
    assert mid_qa["qa"]["covered_days"] == 2
    assert mid_qa["qa"]["uncovered_days"] == 1
    assert mid_qa["qa"]["failing_covered_days"] == 1
    assert mid_qa["qa"]["passes"] is False
    assert mid_qa["ready_to_build"] is False

    # Cross-midnight 3.5 h outage (22:15 -> 01:45 UTC) must not evade the 2 h outage limit.
    xm_24 = [
        row
        for row in _dense_day_rows(datetime(2026, 11, 24), interval_hours=1, route_count=2, departure_offset_days=5)
        if row["observed_at"] <= datetime(2026, 11, 24, 22, 15)
    ]
    xm_25 = [
        row
        for row in _dense_day_rows(datetime(2026, 11, 25), interval_hours=1, route_count=2, departure_offset_days=4)
        if row["observed_at"] >= datetime(2026, 11, 25, 1, 45)
    ]
    xm_source = tmp_path / "qa-midnight.parquet"
    _write_silver(xm_source, [*xm_24, *xm_25, *day_26, *day_27, *day_28_maturity])
    assert (
        main(
            [
                "--config",
                str(config),
                "--source",
                str(xm_source),
                "--blocks",
                str(blocks),
                "--block-qa",
                "nav-qa-res",
                "--out",
                str(tmp_path / "qa-xm-out"),
            ]
        )
        == 0
    )
    capsys.readouterr()
    xm_qa = json.loads((tmp_path / "qa-xm-out" / "block_qa.json").read_text())
    xm_days = {item["day"]: item for item in xm_qa["daily_quality"]}
    assert xm_days["2026-11-24"]["max_gap_hours"] >= 3.5
    assert xm_days["2026-11-25"]["max_gap_hours"] >= 3.5
    assert xm_days["2026-11-24"]["passes"] is False
    assert xm_days["2026-11-25"]["passes"] is False
    assert xm_qa["qa"]["extended_days"] == 2

    # Building the reserved block with --allow-reserved uses the extended effective_observed_end (includes 11-26).
    assert main([*base, "--eval-block", "nav-qa-res", "--allow-reserved", "--out", str(tmp_path / "built")]) == 0
    capsys.readouterr()
    manifest = json.loads((tmp_path / "built" / "eval_block_manifest.json").read_text())
    assert manifest["effective_observed_end"] == "2026-11-27T00:00:00+00:00"
    assert manifest["summary"]["outcomes"] == "withheld: reserved block"
    built_rows = _rows_for(tmp_path / "built" / "eval_block" / "nav-qa-res.parquet")
    assert any(row["snapshot_at"].date().isoformat() == "2026-11-26" for row in built_rows)

    # A reserved block that fails its min_passing_days gate is refused rather than materialised.
    fail_blocks = tmp_path / "blocks-fail.json"
    payload = json.loads(blocks.read_text())
    payload["blocks"][0]["qa"]["min_passing_days"] = 3
    payload["blocks"][0]["qa"]["extend_until"] = "2026-11-27T00:00:00Z"
    fail_blocks.write_text(json.dumps(payload))
    assert (
        main(
            [
                "--config",
                str(config),
                "--source",
                str(source),
                "--blocks",
                str(fail_blocks),
                "--eval-block",
                "nav-qa-res",
                "--allow-reserved",
                "--out",
                str(tmp_path / "fail-built"),
            ]
        )
        == 2
    )
    assert "failed its QA gate" in capsys.readouterr().err


def test_block_build_leaves_the_training_splits_untouched(tmp_path: Path) -> None:
    source = tmp_path / "silver.parquet"
    _write_silver(source, [*_rows(), *_nav_rows()])
    spec = SourceSpec(glob=str(source), label="test", build_id="test", manifest_sha256=None)
    config = load_config(_config(tmp_path))
    digests = []
    for name, with_block in (("fresh", False), ("after-block", True)):
        connection = duckdb.connect()
        try:
            if with_block:
                build_dataset(connection, spec, config, tmp_path / "block", run_id="block", block=_block())
            build_dataset(connection, spec, config, tmp_path / name, run_id=name)
        finally:
            connection.close()
        manifest = json.loads((tmp_path / name / "dataset_manifest.json").read_text())
        assert manifest["dataset_code_sha256"]
        digests.append(
            [
                (item["split"], item["sha256"], item["rows"], item["sum64"], item["xor64"])
                for item in manifest["dataset_files"]
            ]
        )
    assert digests[0] == digests[1]
    assert all(rows > 0 for _, _, rows, _, _ in digests[0])
    block_manifest = json.loads((tmp_path / "block" / "eval_block_manifest.json").read_text())
    train_manifest = json.loads((tmp_path / "after-block" / "dataset_manifest.json").read_text())
    assert block_manifest["dataset_code_sha256"] == train_manifest["dataset_code_sha256"]


def test_cli_guards_training_forward_and_custom_blocks(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    source = tmp_path / "silver.parquet"
    _write_silver(source, _nav_rows())
    config = _backtest_config(tmp_path)

    # Training with test_end inside v1-forward is refused.
    bad_train = tmp_path / "bad-train.json"
    raw = json.loads(config.read_text())
    raw["splits"]["test_end"] = "2026-10-15"
    bad_train.write_text(json.dumps(raw))
    assert main(["--config", str(bad_train), "--source", str(source), "--profile", "--out", str(tmp_path / "t1")]) == 2
    assert "after the training test_end" in capsys.readouterr().err

    # Default --forward and --score-forward overlap v1-forward and are refused without --allow-reserved.
    assert main(["--config", str(config), "--source", str(source), "--forward", "--out", str(tmp_path / "f1")]) == 2
    assert "overlaps reserved block v1-forward" in capsys.readouterr().err

    # --score-forward inspects the Parquet's own departure dates (even on default config) and fails fast if missing.
    fwd_file = tmp_path / "fwd.parquet"
    pq.write_table(pa.Table.from_pylist([{"departure_date": datetime(2026, 10, 5).date()}]), fwd_file)
    assert (
        main(
            [
                "--config",
                str(config),
                "--source",
                str(source),
                "--score-forward",
                str(fwd_file),
                "--out",
                str(tmp_path / "f2"),
            ]
        )
        == 2
    )
    assert "2026-10-05..2026-10-05 overlaps reserved block v1-forward" in capsys.readouterr().err

    assert (
        main(
            [
                "--config",
                str(config),
                "--source",
                str(source),
                "--score-forward",
                str(tmp_path / "missing-fwd.parquet"),
                "--allow-reserved",
                "--out",
                str(tmp_path / "f3"),
            ]
        )
        == 2
    )
    assert "forward file not found" in capsys.readouterr().err

    # A safe September forward Parquet is NOT falsely rejected by default config's protocol.forward dates.
    safe_fwd = tmp_path / "safe-fwd.parquet"
    pq.write_table(pa.Table.from_pylist([{"departure_date": datetime(2026, 9, 20).date()}]), safe_fwd)
    assert (
        main(
            [
                "--config",
                str(config),
                "--source",
                str(tmp_path / "missing-source.parquet"),
                "--score-forward",
                str(safe_fwd),
                "--out",
                str(tmp_path / "f4"),
            ]
        )
        == 2
    )
    assert "overlaps reserved block" not in capsys.readouterr().err

    # Custom --blocks that omits nav-1202 still cannot build a development block over its window.
    sneaky_blocks = tmp_path / "sneaky.json"
    sneaky_blocks.write_text(
        json.dumps(
            {
                "version": 1,
                "blocks": [
                    {
                        "name": "nav-sneaky",
                        "role": "development",
                        "registered_at": "2026-12-01",
                        "purpose": "bypass attempt",
                        "model_fold": "forward-0914",
                        "schema_version": 2,
                        "source_profile": "dbnav",
                        "observed_start": "2026-12-02T00:00:00Z",
                        "observed_end": "2026-12-10T00:00:00Z",
                    }
                ],
            }
        )
    )
    assert (
        main(
            [
                "--config",
                str(config),
                "--source",
                str(source),
                "--blocks",
                str(sneaky_blocks),
                "--eval-block",
                "nav-sneaky",
                "--out",
                str(tmp_path / "s1"),
            ]
        )
        == 2
    )
    assert "nav-1202" in capsys.readouterr().err

    # Valid custom registry: separated by >= 28 h from reserved block.
    blocks = tmp_path / "blocks.json"
    blocks.write_text(
        json.dumps(
            {
                "version": 1,
                "blocks": [
                    {
                        "name": "nav-reserved",
                        "role": "reserved",
                        "registered_at": "2026-12-01",
                        "purpose": "test",
                        "model_fold": "forward-0914",
                        "schema_version": 2,
                        "source_profile": "dbnav",
                        "observed_start": "2026-11-26T04:00:00Z",
                        "observed_end": "2026-11-27T00:00:00Z",
                    },
                    {
                        "name": "nav-dev",
                        "role": "development",
                        "registered_at": "2026-12-01",
                        "purpose": "test",
                        "model_fold": "forward-0914",
                        "schema_version": 2,
                        "source_profile": "dbnav",
                        "observed_start": "2026-11-23T16:29:00Z",
                        "observed_end": "2026-11-25T00:00:00Z",
                    },
                ],
            }
        )
    )
    base = ["--config", str(config), "--source", str(source), "--blocks", str(blocks)]
    assert main([*base, "--eval-block", "nav-reserved", "--out", str(tmp_path / "b")]) == 2
    assert "is reserved" in capsys.readouterr().err
    assert main([*base, "--eval-block", "nav-dev", "--evaluate-test", "--out", str(tmp_path / "c")]) == 2
    assert "--evaluate-test" in capsys.readouterr().err
    assert main([*base, "--eval-block", "nav-dev", "--forward", "--out", str(tmp_path / "d")]) == 2
    assert "--forward" in capsys.readouterr().err
    assert main([*base, "--eval-block", "nav-dev", "--calendar-features", "none", "--out", str(tmp_path / "cal")]) == 2
    assert "--calendar-features" in capsys.readouterr().err
    assert main([*base, "--eval-block", "nav-dev", "--block-qa", "nav-dev", "--out", str(tmp_path / "qa2")]) == 2
    assert "--eval-block" in capsys.readouterr().err
    assert main([*base, "--eval-block", "missing", "--out", str(tmp_path / "e")]) == 2
    assert "unknown evaluation block" in capsys.readouterr().err
    assert main([*base, "--allow-reserved", "--out", str(tmp_path / "f")]) == 2
    assert "require" in capsys.readouterr().err

    assert main([*base, "--eval-block", "nav-dev", "--out", str(tmp_path / "g")]) == 0
    capsys.readouterr()
    manifest = json.loads((tmp_path / "g" / "eval_block_manifest.json").read_text())
    assert manifest["eval_block"] == "nav-dev"
    assert {"nav-reserved", "v1-forward", "nav-1202"} <= set(manifest["excluded_blocks"])
    assert manifest["blocks_file_sha256"]
    assert manifest["summary"]["labelled"] == 1
    assert not (tmp_path / "g" / "dataset").exists()


def test_direct_build_dataset_rejects_overlapping_training_split(tmp_path: Path) -> None:
    source = tmp_path / "silver.parquet"
    _write_silver(source, _rows())
    cfg_path = _config(tmp_path)
    raw = json.loads(cfg_path.read_text())
    raw["splits"]["test_end"] = "2026-10-15"
    cfg_path.write_text(json.dumps(raw))
    connection = duckdb.connect()
    try:
        with pytest.raises(ConfigError, match="after the training test_end"):
            build_dataset(
                connection,
                SourceSpec(glob=str(source), label="test", build_id="test", manifest_sha256=None),
                load_config(cfg_path),
                tmp_path / "bad",
                run_id="bad",
            )
    finally:
        connection.close()
