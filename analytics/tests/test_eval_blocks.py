"""Labelled evaluation blocks built by ``--eval-block``."""

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import pyarrow.parquet as pq
import pytest

from tests.test_training_pipeline import _config, _row, _rows, _write_silver
from tpm_analytics.training.blocks import EvalBlock, parse_blocks
from tpm_analytics.training.cli import main
from tpm_analytics.training.config import load_config
from tpm_analytics.training.dataset import BLOCK_AUDIT_COLUMNS, DatasetError, SourceSpec, build_dataset

DEPARTURE = datetime(2026, 11, 27, 10, 0)
SNAPSHOT = datetime(2026, 11, 24, 12, 0)
CHECK = datetime(2026, 11, 25, 12, 0)


def _nav(observed_at: datetime, train: str, fare: float | None) -> dict[str, object]:
    row = _row(
        observed_at=observed_at,
        departure=DEPARTURE,
        route="nav",
        train=train,
        fare=0.0,
        schema_version=2,
        source_profile="dbnav",
        journey_id=f"j-{train}-{observed_at:%d%H%M}",
    )
    row["fare_lowest_eur"] = fare
    return row


def _web(observed_at: datetime, train: str, fare: float) -> dict[str, object]:
    return _row(
        observed_at=observed_at,
        departure=DEPARTURE,
        route="nav",
        train=train,
        fare=fare,
        schema_version=2,
        source_profile="dbweb",
        journey_id=f"j-{train}-{observed_at:%d%H%M}",
    )


def _v1(observed_at: datetime, train: str, fare: float) -> dict[str, object]:
    return _row(observed_at=observed_at, departure=DEPARTURE, route="nav", train=train, fare=fare)


def _nav_rows() -> list[dict[str, object]]:
    """One route-day across all three source eras.

    ``ICE 1`` keeps its itinerary key from v1 through v2-nav. The regional train is ``4524`` on the
    web API and ``RE5`` on the Navigator API, so it starts a new series; at the check it is listed
    without a fare. ``IC 9`` disappears at the check.
    """
    return [
        _v1(datetime(2026, 11, 10, 12, 0), "ICE 1", 50.0),
        _v1(datetime(2026, 11, 12, 12, 0), "ICE 1", 50.0),
        _web(datetime(2026, 11, 15, 12, 0), "ICE 1", 52.0),
        _web(datetime(2026, 11, 20, 12, 0), "ICE 1", 52.0),
        _web(datetime(2026, 11, 20, 12, 0), "4524", 30.0),
        _nav(SNAPSHOT, "ICE 1", 55.0),
        _nav(SNAPSHOT, "RE5", 30.0),
        _nav(SNAPSHOT, "IC 9", 40.0),
        _nav(CHECK, "ICE 1", 60.0),
        _nav(CHECK, "RE5", None),
        # After the maturity cutoff (block end + 28 h): never read.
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


def _build_block(
    tmp_path: Path,
    rows: list[dict[str, object]],
    block: EvalBlock,
    excluded: tuple[EvalBlock, ...] = (),
) -> tuple[Path, dict[str, Any]]:
    source = tmp_path / "silver.parquet"
    _write_silver(source, rows)
    connection = duckdb.connect()
    try:
        stats = build_dataset(
            connection,
            SourceSpec(glob=str(source), label="test", build_id="test", manifest_sha256=None),
            load_config(_config(tmp_path)),
            tmp_path / "run",
            run_id="block",
            block=block,
            excluded_blocks=excluded,
            blocks_sha256="test",
        )
    finally:
        connection.close()
    assert stats.splits == ()
    manifest = json.loads((tmp_path / "run" / "eval_block_manifest.json").read_text())
    return tmp_path / "run" / "eval_block" / f"{block.name}.parquet", manifest


def _rows_for(path: Path) -> list[dict[str, Any]]:
    return pq.read_table(path).to_pylist()


def test_v2_block_uses_cross_era_history_and_block_snapshots(tmp_path: Path) -> None:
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
    assert ice["source_era"] == "v2-nav"

    regional = next(row for row in rows if row["price_eur"] == 30.0)
    assert regional["censor_reason"] == "fare_lost"
    assert regional["fare_lost"] is True
    assert regional["label_observed"] is False
    assert regional["history_crosses_source"] is False

    vanished = next(row for row in rows if row["price_eur"] == 40.0)
    assert vanished["censor_reason"] == "not_listed"

    summary = manifest["summary"]
    assert summary["rows"] == 3
    assert summary["eligible"] == 3
    assert summary["labelled"] == 1
    assert summary["listing_fallback"]["fare_lost"] == 1
    assert summary["listing_fallback"]["share_of_unlisted"] == pytest.approx(0.5)
    assert summary["censoring"]
    assert manifest["role"] == "development"
    assert manifest["maturity_cutoff"].startswith("2026-11-26T04:00")
    assert manifest["artifact_sha256"]
    assert manifest["content_digest"]["rows"] == 3
    assert [item["day"] for item in manifest["daily_quality"]] == ["2026-11-24"]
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


def test_development_block_never_reads_a_reserved_population(tmp_path: Path) -> None:
    reserved = _block(
        name="nav-reserved",
        role="reserved",
        model_fold="forward-0914",
        observed_start="2026-11-25T00:00:00Z",
        observed_end="2026-11-26T00:00:00Z",
    )
    path, manifest = _build_block(tmp_path, _nav_rows(), _block(), excluded=(reserved,))
    rows = _rows_for(path)
    # The check scrape at 11-25 12:00 belongs to the reserved block, so no row can see it.
    assert {row["censor_reason"] for row in rows} == {"no_check"}
    assert all(row["check_price_eur"] is None for row in rows)
    assert manifest["excluded_blocks"] == ["nav-reserved"]


def test_reserved_block_manifest_withholds_outcomes(tmp_path: Path) -> None:
    reserved = _block(name="nav-reserved", role="reserved", model_fold="forward-0914", min_eligible_snapshots=1)
    _, manifest = _build_block(tmp_path, _nav_rows(), reserved)
    summary = manifest["summary"]
    assert summary["outcomes"] == "withheld: reserved block"
    assert "censoring" not in summary
    assert "listing_fallback" not in summary
    assert summary["floors"]["eligible"] == {"minimum": 1, "value": 3, "passes": True}
    assert {"rows", "eligible", "labelled"} <= set(summary)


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
    # The 7-14d snapshot is eligible but outside the 24-168 h evaluation domain.
    assert summary["eligible"] == 4
    domain = summary["evaluation_domain"]
    assert domain["hours_to_departure"] == [24, 168]
    assert domain["bands"] == ["1-3d", "3-5d", "5-7d"]
    assert domain["eligible"] == 3
    assert domain["eligible_departure_dates_per_band"] == {"1-3d": 1, "3-5d": 0, "5-7d": 0}
    assert summary["floors"]["eligible"] == {"minimum": 4, "value": 3, "passes": False}
    # A domain band without rows fails the floor instead of passing vacuously.
    assert summary["floors"]["departure_dates_per_band"] == {"minimum": 1, "passes": False}
    assert manifest["block"]["max_hours_to_departure"] == 168
    assert manifest["block"]["amendments"] == []


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (_v1(SNAPSHOT, "ICE 5", 45.0), "not schema 2"),
        (_web(SNAPSHOT, "ICE 6", 45.0), "not from source dbnav"),
    ],
)
def test_block_rejects_rows_from_another_era_in_its_window(
    tmp_path: Path, extra: dict[str, object], message: str
) -> None:
    with pytest.raises(DatasetError, match=message):
        _build_block(tmp_path, [*_nav_rows(), extra], _block())


def test_v1_block_labels_later_v1_departures(tmp_path: Path) -> None:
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
    block = _block(
        name="v1-test",
        schema_version=1,
        source_profile="dbweb",
        observed_start="2026-09-28T00:00:00Z",
        observed_end="2026-10-03T00:00:00Z",
        departure_start="2026-10-01",
        departure_end="2026-10-12",
    )
    path, manifest = _build_block(tmp_path, rows, block)
    built = _rows_for(path)
    assert built
    assert {row["schema_version"] for row in built} == {1}
    assert all(row["snapshot_at"] < datetime(2026, 10, 3) for row in built)
    assert manifest["summary"]["labelled"] >= 1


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
                # The block's temp tables must not change a later split build on the same connection.
                build_dataset(connection, spec, config, tmp_path / "block", run_id="block", block=_block())
            build_dataset(connection, spec, config, tmp_path / name, run_id=name)
        finally:
            connection.close()
        manifest = json.loads((tmp_path / name / "dataset_manifest.json").read_text())
        digests.append(
            [
                (item["split"], item["sha256"], item["rows"], item["sum64"], item["xor64"])
                for item in manifest["dataset_files"]
            ]
        )
    assert digests[0] == digests[1]
    assert all(rows > 0 for _, _, rows, _, _ in digests[0])


def test_cli_refuses_reserved_blocks_and_conflicting_modes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    source = tmp_path / "silver.parquet"
    _write_silver(source, _nav_rows())
    config = _config(tmp_path)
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
                        "model_fold": None,
                        "schema_version": 2,
                        "source_profile": "dbnav",
                        "observed_start": "2026-11-25T00:00:00Z",
                        "observed_end": "2026-11-26T00:00:00Z",
                    }
                ],
            }
        )
    )
    base = ["--config", str(config), "--source", str(source), "--blocks", str(blocks)]
    # A reserved block must name its model fold; the registry is rejected before any build.
    assert main([*base, "--eval-block", "nav-reserved", "--out", str(tmp_path / "a")]) == 2
    assert "must name the model fold" in capsys.readouterr().err

    payload = json.loads(blocks.read_text())
    payload["blocks"][0]["model_fold"] = "forward-0914"
    payload["blocks"].append(
        {
            **payload["blocks"][0],
            "name": "nav-dev",
            "role": "development",
            "observed_start": "2026-11-23T16:29:00Z",
            "observed_end": "2026-11-25T00:00:00Z",
        }
    )
    blocks.write_text(json.dumps(payload))
    raw = json.loads(config.read_text())
    raw["protocol"] = json.loads((Path(__file__).resolve().parents[1] / "config" / "training.json").read_text())[
        "protocol"
    ]
    config.write_text(json.dumps(raw))

    assert main([*base, "--eval-block", "nav-reserved", "--out", str(tmp_path / "b")]) == 2
    assert "is reserved" in capsys.readouterr().err
    assert main([*base, "--eval-block", "nav-dev", "--evaluate-test", "--out", str(tmp_path / "c")]) == 2
    assert "--evaluate-test" in capsys.readouterr().err
    assert main([*base, "--eval-block", "nav-dev", "--forward", "--out", str(tmp_path / "d")]) == 2
    assert "--forward" in capsys.readouterr().err
    assert main([*base, "--eval-block", "missing", "--out", str(tmp_path / "e")]) == 2
    assert "unknown evaluation block" in capsys.readouterr().err
    assert main([*base, "--allow-reserved", "--out", str(tmp_path / "f")]) == 2
    assert "require --eval-block" in capsys.readouterr().err

    assert main([*base, "--eval-block", "nav-dev", "--out", str(tmp_path / "g")]) == 0
    capsys.readouterr()
    manifest = json.loads((tmp_path / "g" / "eval_block_manifest.json").read_text())
    assert manifest["eval_block"] == "nav-dev"
    assert manifest["excluded_blocks"] == ["nav-reserved"]
    assert manifest["blocks_file_sha256"]
    assert not (tmp_path / "g" / "dataset").exists()
    # The reserved block owns the 11-25 check scrape, so the development build cannot label.
    assert manifest["summary"]["labelled"] == 0
