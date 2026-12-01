"""Pre-registered evaluation blocks."""

import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from tpm_analytics.training.blocks import EvalBlock, load_blocks, parse_blocks, validate_against
from tpm_analytics.training.config import ConfigError, load_config

CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"


def _block(**overrides: object) -> dict[str, object]:
    block: dict[str, object] = {
        "name": "nav-test",
        "role": "development",
        "registered_at": "2026-12-01",
        "purpose": "test",
        "model_fold": "forward-0914",
        "schema_version": 2,
        "source_profile": "dbnav",
        "observed_start": "2026-11-24T00:00:00Z",
        "observed_end": "2026-11-25T00:00:00Z",
    }
    block.update(overrides)
    return block


def _parse(*blocks: dict[str, object]) -> dict[str, EvalBlock]:
    return parse_blocks({"version": 1, "blocks": list(blocks)})


def test_registered_blocks_are_pinned() -> None:
    blocks = load_blocks(CONFIG_DIR / "eval-blocks.json")
    assert set(blocks) == {"v1-forward", "nav-dev", "nav-1202"}

    forward = blocks["v1-forward"]
    assert (forward.role, forward.schema_version, forward.model_fold) == ("reserved", 1, "forward-0914")
    assert forward.observed_start == datetime(2026, 9, 14, tzinfo=UTC)
    assert forward.observed_end == datetime(2026, 11, 13, 18, 15, 49, tzinfo=UTC)
    assert (forward.departure_start, forward.departure_end) == (date(2026, 10, 1), date(2026, 11, 12))
    assert forward.max_hours_to_departure == 168
    assert [(item.amended_at, item.fields) for item in forward.amendments] == [
        (date(2026, 12, 1), ("max_hours_to_departure",))
    ]

    reserved = blocks["nav-1202"]
    assert (reserved.role, reserved.schema_version, reserved.source_profile) == ("reserved", 2, "dbnav")
    assert reserved.registered_at == date(2026, 12, 1)
    assert reserved.observed_start == datetime(2026, 12, 2, tzinfo=UTC)
    assert reserved.observed_end == datetime(2026, 12, 21, tzinfo=UTC)
    assert reserved.qa is not None
    assert reserved.qa.min_target_scrapes_per_day == 1400
    assert reserved.qa.max_outage_hours == 2
    assert reserved.qa.min_passing_days == 14
    assert reserved.qa.extend_until == datetime(2026, 12, 31, tzinfo=UTC)
    assert reserved.min_eligible_snapshots == 100_000
    assert reserved.min_departure_dates_per_band == 10
    # Amended before the window opened: the 8-day MID scrape tier leaves no 20-28 h check beyond 168 h.
    assert reserved.max_hours_to_departure == 168
    assert [(item.amended_at, item.fields) for item in reserved.amendments] == [
        (date(2026, 12, 1), ("max_hours_to_departure",))
    ]
    assert reserved.evaluation_hours(24, 720) == (24, 168)
    assert reserved.evaluation_bands(24, 720) == ("1-3d", "3-5d", "5-7d")

    development = blocks["nav-dev"]
    assert development.role == "development"
    assert development.observed_end == reserved.observed_start
    assert development.max_hours_to_departure is None
    assert development.amendments == ()
    assert development.evaluation_bands(24, 720) == ("1-3d", "3-5d", "5-7d", "7-14d", "14-30d")


def test_registered_blocks_match_the_training_config() -> None:
    blocks = load_blocks(CONFIG_DIR / "eval-blocks.json")
    validate_against(blocks, load_config(CONFIG_DIR / "training.json"))


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"schema_version": 2, "observed_start": "2026-11-13T18:00:00Z"}, "at or after the v2 cutover"),
        (
            {
                "schema_version": 1,
                "source_profile": "dbweb",
                "observed_start": "2026-11-10T00:00:00Z",
                "observed_end": "2026-11-14T00:00:00Z",
            },
            "end at the v2 cutover",
        ),
        ({"observed_end": "2026-11-24T00:00:00Z"}, "before observed_end"),
        ({"observed_start": "2026-11-24T00:00:00"}, "ending in Z"),
        ({"role": "reserved", "model_fold": None}, "must name the model fold"),
        ({"role": "holdout"}, "role must be one of"),
        ({"source_profile": "decodo"}, "source_profile must be one of"),
        ({"name": "Nav_Test"}, "lower-case"),
        ({"registered_at": None}, "registered_at is required"),
        (
            {
                "qa": {
                    "min_target_scrapes_per_day": 1,
                    "max_outage_hours": 2,
                    "min_passing_days": 1,
                    "extend_until": "2026-11-24T12:00:00Z",
                }
            },
            "extend_until must not be before",
        ),
        (
            {"amendments": [{"amended_at": "2026-11-30", "fields": ["observed_end"], "reason": "x"}]},
            "cannot predate the registration",
        ),
        (
            {"amendments": [{"amended_at": "2026-12-01", "fields": ["horizon"], "reason": "x"}]},
            "must name block fields",
        ),
        (
            {"amendments": [{"amended_at": "2026-12-01", "fields": ["max_hours_to_departure"], "reason": " "}]},
            "needs a reason",
        ),
        ({"amendments": [{"fields": ["observed_end"], "reason": "x"}]}, "amended_at is required"),
        ({"amendments": {"fields": []}}, "must be a list"),
        ({"max_hours_to_departure": 0}, "positive integer"),
    ],
)
def test_invalid_blocks_are_rejected(overrides: dict[str, object], message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        _parse(_block(**overrides))


def test_duplicate_blocks_are_rejected() -> None:
    with pytest.raises(ConfigError, match="duplicate"):
        _parse(_block(), _block())


def test_blocks_must_not_overlap_training(tmp_path: Path) -> None:
    config = load_config(CONFIG_DIR / "training.json")
    overlapping = _parse(
        _block(
            name="v1-early",
            schema_version=1,
            source_profile="dbweb",
            observed_start="2026-09-01T00:00:00Z",
            observed_end="2026-10-01T00:00:00Z",
            departure_start="2026-09-20",
            departure_end="2026-10-10",
        )
    )
    with pytest.raises(ConfigError, match="after the training test_end"):
        validate_against(overlapping, config)
    unknown_fold = _parse(_block(model_fold="forward-0101"))
    with pytest.raises(ConfigError, match="not a protocol fold"):
        validate_against(unknown_fold, config)
    for hours in (24, 721):
        with pytest.raises(ConfigError, match="inside the label domain"):
            validate_against(_parse(_block(max_hours_to_departure=hours)), config)


def test_missing_and_malformed_files_raise(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_blocks(tmp_path / "missing.json")
    broken = tmp_path / "broken.json"
    broken.write_text("{", encoding="utf-8")
    with pytest.raises(ConfigError, match="not valid JSON"):
        load_blocks(broken)
    empty = tmp_path / "empty.json"
    empty.write_text(json.dumps({"version": 1, "blocks": []}), encoding="utf-8")
    with pytest.raises(ConfigError, match="at least one block"):
        load_blocks(empty)
