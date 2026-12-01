"""Pre-registered evaluation blocks.

An evaluation block is a fixed slice of later data that the model never trains, selects or
calibrates on. A ``reserved`` block is registered before its outcomes are read, and the file is
committed so the registration carries a timestamp: do not change a reserved block after
registration. A ``development`` block may be inspected freely. A correction that must happen
before any outcome of the block is read is recorded as an ``amendments`` entry, never silently.

The block file is separate from the training config on purpose: adding or extending a block must
not change the training config hash, the dataset cache key or the frozen static pin.
"""

import json
import re
from dataclasses import dataclass, fields
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from tpm_analytics.silver.constants import OBSERVATION_ERA_CUTOFF
from tpm_analytics.training.bands import HEADLINE_BANDS
from tpm_analytics.training.config import ConfigError, TrainingConfig

DEFAULT_BLOCKS_PATH = Path(__file__).resolve().parents[3] / "config" / "eval-blocks.json"
BLOCK_ROLES = ("development", "reserved")
SOURCE_PROFILES = ("dbweb", "dbnav")
SCHEMA_CUTOVER = datetime.fromisoformat(OBSERVATION_ERA_CUTOFF).replace(tzinfo=UTC)


@dataclass(frozen=True)
class BlockQA:
    """Day-level data-quality gate for a reserved block, checked without reading outcomes."""

    min_target_scrapes_per_day: int
    max_outage_hours: float
    min_passing_days: int
    extend_until: datetime


@dataclass(frozen=True)
class BlockAmendment:
    """A recorded correction to a registered block, made before any of its outcomes were read."""

    amended_at: date
    fields: tuple[str, ...]
    reason: str


@dataclass(frozen=True)
class EvalBlock:
    """One pre-registered evaluation block."""

    name: str
    role: str
    registered_at: date
    purpose: str
    model_fold: str | None
    schema_version: int
    source_profile: str | None
    observed_start: datetime
    observed_end: datetime
    departure_start: date | None = None
    departure_end: date | None = None
    qa: BlockQA | None = None
    min_eligible_snapshots: int | None = None
    min_departure_dates_per_band: int | None = None
    max_hours_to_departure: int | None = None
    amendments: tuple[BlockAmendment, ...] = ()

    def evaluation_hours(self, label_min_hours: int, label_max_hours: int) -> tuple[int, int]:
        """The hours-to-departure domain the block is scored and floored on (both ends inclusive)."""
        return label_min_hours, min(label_max_hours, self.max_hours_to_departure or label_max_hours)

    def evaluation_bands(self, label_min_hours: int, label_max_hours: int) -> tuple[str, ...]:
        """Headline TTD bands that start inside the evaluation domain."""
        low, high = self.evaluation_hours(label_min_hours, label_max_hours)
        return tuple(label for label, start, _ in HEADLINE_BANDS if low <= start < high)

    def validate(self) -> None:
        """Validate this block on its own."""
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", self.name):
            raise ConfigError(f"block name {self.name!r} must use lower-case letters, digits and hyphens")
        if self.role not in BLOCK_ROLES:
            raise ConfigError(f"block {self.name}: role must be one of {BLOCK_ROLES}")
        if self.schema_version not in (1, 2):
            raise ConfigError(f"block {self.name}: schema_version must be 1 or 2")
        if self.source_profile is not None and self.source_profile not in SOURCE_PROFILES:
            raise ConfigError(f"block {self.name}: source_profile must be one of {SOURCE_PROFILES}")
        if self.observed_start >= self.observed_end:
            raise ConfigError(f"block {self.name}: observed_start must be before observed_end")
        if self.schema_version == 1 and self.observed_end > SCHEMA_CUTOVER:
            raise ConfigError(f"block {self.name}: a schema-1 block must end at the v2 cutover")
        if self.schema_version == 2 and self.observed_start < SCHEMA_CUTOVER:
            raise ConfigError(f"block {self.name}: a schema-2 block must start at or after the v2 cutover")
        if (
            self.departure_start is not None
            and self.departure_end is not None
            and self.departure_start > self.departure_end
        ):
            raise ConfigError(f"block {self.name}: departure_start must not be after departure_end")
        if self.qa is not None:
            if self.qa.extend_until < self.observed_end:
                raise ConfigError(f"block {self.name}: qa.extend_until must not be before observed_end")
            if self.qa.min_target_scrapes_per_day < 1 or self.qa.min_passing_days < 1:
                raise ConfigError(f"block {self.name}: qa minimums must be positive")
            if self.qa.max_outage_hours <= 0:
                raise ConfigError(f"block {self.name}: qa.max_outage_hours must be positive")
        if self.role == "reserved" and self.model_fold is None:
            raise ConfigError(f"block {self.name}: a reserved block must name the model fold that scores it")
        known = {item.name for item in fields(EvalBlock)} - {"name", "amendments"}
        for amendment in self.amendments:
            if amendment.amended_at < self.registered_at:
                raise ConfigError(f"block {self.name}: an amendment cannot predate the registration")
            if not amendment.fields or not set(amendment.fields) <= known:
                raise ConfigError(f"block {self.name}: amendment fields must name block fields")
            if not amendment.reason.strip():
                raise ConfigError(f"block {self.name}: an amendment needs a reason")


def _timestamp(raw: dict[str, Any], key: str, block: str) -> datetime:
    """Parse an explicit-UTC ISO timestamp (``...Z``)."""
    value = raw.get(key)
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ConfigError(f"block {block}: {key} must be an ISO timestamp ending in Z")
    try:
        return datetime.fromisoformat(value[:-1]).replace(tzinfo=UTC)
    except ValueError as error:
        raise ConfigError(f"block {block}: {key} is not a valid ISO timestamp") from error


def _optional_date(raw: dict[str, Any], key: str, block: str) -> date | None:
    """Parse an optional ISO date."""
    value = raw.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError(f"block {block}: {key} must be an ISO date string")
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise ConfigError(f"block {block}: {key} is not a valid ISO date") from error


def _optional_int(raw: dict[str, Any], key: str, block: str) -> int | None:
    """Parse an optional positive integer."""
    value = raw.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ConfigError(f"block {block}: {key} must be a positive integer")
    return value


def _string(raw: dict[str, Any], key: str, block: str, *, optional: bool = False) -> str | None:
    """Parse a non-empty string."""
    value = raw.get(key)
    if value is None and optional:
        return None
    if not isinstance(value, str) or not value:
        raise ConfigError(f"block {block}: {key} must be a non-empty string")
    return value


def _qa(raw: Any, block: str) -> BlockQA | None:
    """Parse the optional QA gate."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ConfigError(f"block {block}: qa must be an object")
    min_scrapes = raw.get("min_target_scrapes_per_day")
    min_days = raw.get("min_passing_days")
    max_outage = raw.get("max_outage_hours")
    if any(isinstance(value, bool) or not isinstance(value, int) for value in (min_scrapes, min_days)):
        raise ConfigError(f"block {block}: qa minimums must be integers")
    if isinstance(max_outage, bool) or not isinstance(max_outage, (int, float)):
        raise ConfigError(f"block {block}: qa.max_outage_hours must be a number")
    return BlockQA(
        min_target_scrapes_per_day=int(min_scrapes),
        max_outage_hours=float(max_outage),
        min_passing_days=int(min_days),
        extend_until=_timestamp(raw, "extend_until", block),
    )


def _amendments(raw: Any, block: str) -> tuple[BlockAmendment, ...]:
    """Parse the optional amendment log."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError(f"block {block}: amendments must be a list")
    parsed = []
    for item in raw:
        if not isinstance(item, dict):
            raise ConfigError(f"block {block}: every amendment must be an object")
        names = item.get("fields")
        if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            raise ConfigError(f"block {block}: amendment fields must be a list of strings")
        amended_at = _optional_date(item, "amended_at", block)
        if amended_at is None:
            raise ConfigError(f"block {block}: amendment amended_at is required")
        parsed.append(
            BlockAmendment(amended_at=amended_at, fields=tuple(names), reason=str(_string(item, "reason", block)))
        )
    return tuple(parsed)


def parse_blocks(raw: Any) -> dict[str, EvalBlock]:
    """Parse and validate the block file contents."""
    if not isinstance(raw, dict) or raw.get("version") != 1:
        raise ConfigError("eval-blocks file must be an object with version 1")
    items = raw.get("blocks")
    if not isinstance(items, list) or not items:
        raise ConfigError("eval-blocks file must list at least one block")
    blocks: dict[str, EvalBlock] = {}
    for item in items:
        if not isinstance(item, dict):
            raise ConfigError("every eval block must be an object")
        name = _string(item, "name", "<unnamed>")
        assert name is not None
        schema = item.get("schema_version")
        if isinstance(schema, bool) or not isinstance(schema, int):
            raise ConfigError(f"block {name}: schema_version must be an integer")
        block = EvalBlock(
            name=name,
            role=str(_string(item, "role", name)),
            registered_at=_optional_date(item, "registered_at", name) or date.min,
            purpose=str(_string(item, "purpose", name)),
            model_fold=_string(item, "model_fold", name, optional=True),
            schema_version=schema,
            source_profile=_string(item, "source_profile", name, optional=True),
            observed_start=_timestamp(item, "observed_start", name),
            observed_end=_timestamp(item, "observed_end", name),
            departure_start=_optional_date(item, "departure_start", name),
            departure_end=_optional_date(item, "departure_end", name),
            qa=_qa(item.get("qa"), name),
            min_eligible_snapshots=_optional_int(item, "min_eligible_snapshots", name),
            min_departure_dates_per_band=_optional_int(item, "min_departure_dates_per_band", name),
            max_hours_to_departure=_optional_int(item, "max_hours_to_departure", name),
            amendments=_amendments(item.get("amendments"), name),
        )
        if block.registered_at == date.min:
            raise ConfigError(f"block {name}: registered_at is required")
        block.validate()
        if name in blocks:
            raise ConfigError(f"duplicate eval block {name}")
        blocks[name] = block
    return blocks


def load_blocks(path: Path = DEFAULT_BLOCKS_PATH) -> dict[str, EvalBlock]:
    """Load the pre-registered evaluation blocks."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise ConfigError(f"eval-blocks file not found: {path}") from error
    except json.JSONDecodeError as error:
        raise ConfigError(f"eval-blocks file is not valid JSON: {error}") from error
    return parse_blocks(raw)


def validate_against(blocks: dict[str, EvalBlock], config: TrainingConfig) -> None:
    """Cross-check blocks against the training config: no block may overlap a training split."""
    fold_names = {fold.name for fold in config.protocol.cutoffs}
    test_end = config.splits.test_end
    for block in blocks.values():
        if block.model_fold is not None and block.model_fold not in fold_names:
            raise ConfigError(f"block {block.name}: model_fold {block.model_fold!r} is not a protocol fold")
        if block.schema_version == 1 and (block.departure_start is None or block.departure_start <= test_end):
            raise ConfigError(f"block {block.name}: a schema-1 block must start after the training test_end")
        label = config.label
        if block.max_hours_to_departure is not None and not (
            label.min_hours_to_departure < block.max_hours_to_departure <= label.max_hours_to_departure
        ):
            raise ConfigError(
                f"block {block.name}: max_hours_to_departure must be inside the label domain "
                f"({label.min_hours_to_departure}, {label.max_hours_to_departure}]"
            )
