"""Pre-registered evaluation blocks."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from tpm_analytics.training.blocks import (
    EvalBlock,
    effective_exclusions,
    load_blocks,
    parse_blocks,
    validate_against,
    validate_training_isolation,
)
from tpm_analytics.training.config import ConfigError, load_config

CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"
V1_FORWARD_SHA256 = "22b43b828e0f6bab6990aa761211e3d16afde6afef3fd2f1700630892fbb5f6b"
NAV_1202_SHA256 = "ec4578b465d836616702d582982f08813d76a3ca44bcb0ac43cd1635c93cfa20"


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
    assert forward.canonical_sha256() == V1_FORWARD_SHA256
    assert (forward.role, forward.schema_version, forward.source_profile, forward.model_fold) == (
        "reserved",
        1,
        "dbweb",
        "forward-0914",
    )
    assert forward.registered_at == date(2026, 12, 1)
    assert forward.observed_start == datetime(2026, 9, 14, tzinfo=UTC)
    assert forward.observed_end == datetime(2026, 11, 13, 18, 15, 49, tzinfo=UTC)
    assert (forward.departure_start, forward.departure_end) == (date(2026, 10, 1), date(2026, 11, 12))
    assert forward.max_hours_to_departure == 168
    assert [(item.amended_at, item.fields) for item in forward.amendments] == [
        (date(2026, 12, 1), ("max_hours_to_departure",))
    ]

    reserved = blocks["nav-1202"]
    assert reserved.canonical_sha256() == NAV_1202_SHA256
    assert (reserved.role, reserved.schema_version, reserved.source_profile, reserved.model_fold) == (
        "reserved",
        2,
        "dbnav",
        "forward-0914",
    )
    assert reserved.registered_at == date(2026, 12, 1)
    assert reserved.observed_start == datetime(2026, 12, 2, tzinfo=UTC)
    assert reserved.observed_end == datetime(2026, 12, 21, tzinfo=UTC)
    assert reserved.qa is not None
    assert reserved.qa.min_target_scrapes_per_day == 1400
    assert reserved.qa.max_outage_hours == 2
    assert reserved.qa.min_passing_days == 14
    assert reserved.qa.extend_until == datetime(2026, 12, 31, tzinfo=UTC)
    assert reserved.exclusion_end() == datetime(2026, 12, 31, tzinfo=UTC)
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
    assert (development.role, development.schema_version, development.source_profile, development.model_fold) == (
        "development",
        2,
        "dbnav",
        "forward-0914",
    )
    assert development.observed_start == datetime(2026, 11, 23, 16, 29, tzinfo=UTC)
    # Ends 28 h before nav-1202 starts so its next-day check window never touches nav-1202.
    assert development.observed_end == datetime(2026, 11, 30, 20, 0, tzinfo=UTC)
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
        ({"min_eligble_snapshots": 100}, "unknown key"),
        (
            {
                "qa": {
                    "min_target_scrapes_per_day": 1,
                    "max_outage_hours": 2,
                    "min_passing_days": 1,
                    "extend_until": "2026-11-24T12:00:00Z",
                }
            },
            "UTC-midnight boundaries",
        ),
        (
            {
                "observed_end": "2026-11-25T12:00:00Z",
                "qa": {
                    "min_target_scrapes_per_day": 1,
                    "max_outage_hours": 2,
                    "min_passing_days": 1,
                    "extend_until": "2026-11-26T00:00:00Z",
                },
            },
            "UTC-midnight boundaries",
        ),
        (
            {
                "observed_start": "2026-11-24T00:00:00Z",
                "observed_end": "2026-11-26T00:00:00Z",
                "qa": {
                    "min_target_scrapes_per_day": 1,
                    "max_outage_hours": 2,
                    "min_passing_days": 1,
                    "extend_until": "2026-11-25T00:00:00Z",
                },
            },
            "extend_until must not be before",
        ),
        (
            {
                "qa": {
                    "min_target_scrapes_per_day": 1,
                    "max_outage_hours": 2,
                    "min_passing_days": 1,
                    "extend_until": "2026-11-26T00:00:00Z",
                    "extra_flag": True,
                }
            },
            "unknown key",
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
        (
            {
                "amendments": [
                    {"amended_at": "2026-12-01", "fields": ["max_hours_to_departure"], "reason": "x", "by": "me"}
                ]
            },
            "unknown key",
        ),
        ({"amendments": [{"fields": ["observed_end"], "reason": "x"}]}, "amended_at is required"),
        ({"amendments": {"fields": []}}, "must be a list"),
        ({"max_hours_to_departure": 0}, "positive integer"),
    ],
)
def test_invalid_blocks_are_rejected(overrides: dict[str, object], message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        _parse(_block(**overrides))


def test_unknown_root_key_and_duplicate_blocks_are_rejected() -> None:
    with pytest.raises(ConfigError, match="unknown key"):
        parse_blocks({"version": 1, "blocks": [_block()], "extra": True})
    with pytest.raises(ConfigError, match="duplicate"):
        _parse(_block(), _block())


def test_development_block_cannot_abut_or_overlap_reserved_or_its_extension() -> None:
    reserved = _block(
        name="nav-res",
        role="reserved",
        observed_start="2026-12-02T00:00:00Z",
        observed_end="2026-12-21T00:00:00Z",
        qa={
            "min_target_scrapes_per_day": 100,
            "max_outage_hours": 2,
            "min_passing_days": 1,
            "extend_until": "2026-12-31T00:00:00Z",
        },
    )
    # Ending at reserved.observed_start (or 27 h before) corrupts tail labels.
    with pytest.raises(ConfigError, match="at least 28 h before"):
        _parse(reserved, _block(name="nav-abut", observed_end="2026-12-02T00:00:00Z"))
    with pytest.raises(ConfigError, match="at least 28 h before"):
        _parse(reserved, _block(name="nav-close", observed_end="2026-11-30T21:00:00Z"))
    # A QA-extended dev block whose extend_until abuts reserved.observed_start is also refused.
    with pytest.raises(ConfigError, match="at least 28 h before"):
        _parse(
            reserved,
            _block(
                name="nav-dev-ext",
                observed_start="2026-11-24T00:00:00Z",
                observed_end="2026-11-30T00:00:00Z",
                qa={
                    "min_target_scrapes_per_day": 100,
                    "max_outage_hours": 2,
                    "min_passing_days": 1,
                    "extend_until": "2026-12-02T00:00:00Z",
                },
            ),
        )
    # Two reserved blocks on the same schema/source must also be separated by >= 28 h.
    with pytest.raises(ConfigError, match="separated by at least 28 h"):
        _parse(
            reserved,
            _block(
                name="nav-res-adjacent",
                role="reserved",
                observed_start="2026-11-28T00:00:00Z",
                observed_end="2026-12-02T00:00:00Z",
            ),
        )
    # Starting inside the QA extension window [12-21, 12-31) is also refused.
    with pytest.raises(ConfigError, match="exclusion end"):
        _parse(
            reserved,
            _block(name="nav-ext", observed_start="2026-12-22T00:00:00Z", observed_end="2026-12-25T00:00:00Z"),
        )
    # Ending exactly 28 h before or starting at extend_until is clean.
    parsed = _parse(
        reserved,
        _block(name="nav-before", observed_end="2026-11-30T20:00:00Z"),
        _block(name="nav-after", observed_start="2026-12-31T00:00:00Z", observed_end="2027-01-02T00:00:00Z"),
    )
    assert set(parsed) == {"nav-res", "nav-before", "nav-after"}


def test_effective_exclusions_always_enforce_canonical_reserved_blocks() -> None:
    canonical = load_blocks(CONFIG_DIR / "eval-blocks.json")
    custom = _parse(
        _block(name="nav-custom", observed_start="2026-11-24T00:00:00Z", observed_end="2026-11-25T00:00:00Z")
    )
    excluded = effective_exclusions(custom["nav-custom"], custom, canonical=canonical.values())
    assert {item.name for item in excluded} == {"v1-forward", "nav-1202"}

    # A custom registry that omits nav-1202 still cannot turn its window into a development block.
    sneaky = _parse(
        _block(name="nav-sneaky", observed_start="2026-12-02T00:00:00Z", observed_end="2026-12-10T00:00:00Z")
    )
    with pytest.raises(ConfigError, match="nav-1202"):
        effective_exclusions(sneaky["nav-sneaky"], sneaky, canonical=canonical.values())

    # Nor can it redefine a canonical reserved block under the same name.
    redefined = _parse(
        _block(
            name="nav-1202",
            role="development",
            observed_start="2026-11-24T00:00:00Z",
            observed_end="2026-11-25T00:00:00Z",
        )
    )
    with pytest.raises(ConfigError, match="redefines reserved block nav-1202"):
        effective_exclusions(redefined["nav-1202"], redefined, canonical=canonical.values())


def test_blocks_must_not_overlap_training_or_forward() -> None:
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

    # Static config produces a clear error instead of a cryptic model_fold failure.
    static_config = load_config(CONFIG_DIR / "training-static.json")
    with pytest.raises(ConfigError, match="need the backtest config"):
        validate_against(load_blocks(CONFIG_DIR / "eval-blocks.json"), static_config)

    # Default forward window overlaps v1-forward and requires allow_reserved.
    canonical = load_blocks(CONFIG_DIR / "eval-blocks.json")
    with pytest.raises(ConfigError, match="overlaps reserved block v1-forward"):
        validate_training_isolation(canonical.values(), config, forward=True, allow_reserved=False)
    validate_training_isolation(canonical.values(), config, forward=True, allow_reserved=True)
    early_forward = replace(
        config,
        protocol=replace(config.protocol, forward_start=date(2026, 9, 1), forward_end=date(2026, 9, 25)),
    )
    validate_training_isolation(canonical.values(), early_forward, forward=True, allow_reserved=False)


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
