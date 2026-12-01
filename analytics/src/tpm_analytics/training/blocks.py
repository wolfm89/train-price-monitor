"""Pre-registered evaluation blocks.

An evaluation block is a fixed slice of later data that the model never trains, selects or
calibrates on. A ``reserved`` block is registered before its outcomes are read, and the file is
committed so the registration carries a timestamp: do not change a reserved block after
registration. A ``development`` block may be inspected freely. A correction that must happen
before any outcome of the block is read is recorded as an ``amendments`` entry, never silently.

The block file is separate from the training config on purpose: adding or extending a block must
not change the training config hash, the dataset cache key or the frozen static pin.
"""

import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass, fields
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from tpm_analytics.silver.constants import OBSERVATION_ERA_CUTOFF
from tpm_analytics.training.bands import HEADLINE_BANDS
from tpm_analytics.training.config import ConfigError, TrainingConfig

DEFAULT_BLOCKS_PATH = Path(__file__).resolve().parents[3] / "config" / "eval-blocks.json"
BLOCK_ROLES = ("development", "reserved")
SOURCE_PROFILES = ("dbweb", "dbnav")
SCHEMA_CUTOVER = datetime.fromisoformat(OBSERVATION_ERA_CUTOFF).replace(tzinfo=UTC)
MATURITY_HOURS = 28

_ROOT_KEYS = frozenset({"version", "blocks"})
_QA_KEYS = frozenset({"min_target_scrapes_per_day", "max_outage_hours", "min_passing_days", "extend_until"})
_AMENDMENT_KEYS = frozenset({"amended_at", "fields", "reason"})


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

    def exclusion_end(self) -> datetime:
        """Exclusive UTC upper bound that other builds must stay clear of (includes QA extension)."""
        if self.qa is None:
            return self.observed_end
        return max(self.observed_end, self.qa.extend_until)

    def evaluation_hours(self, label_min_hours: int, label_max_hours: int) -> tuple[int, int]:
        """The hours-to-departure domain the block is scored and floored on (both ends inclusive)."""
        return label_min_hours, min(label_max_hours, self.max_hours_to_departure or label_max_hours)

    def evaluation_bands(self, label_min_hours: int, label_max_hours: int) -> tuple[str, ...]:
        """Headline TTD bands that start inside the evaluation domain."""
        low, high = self.evaluation_hours(label_min_hours, label_max_hours)
        return tuple(label for label, start, _ in HEADLINE_BANDS if low <= start < high)

    def to_dict(self) -> dict[str, Any]:
        """Canonical JSON-serialisable copy of this block."""
        payload = asdict(self)
        for key, value in list(payload.items()):
            if isinstance(value, (date, datetime)):
                payload[key] = value.isoformat()
        if self.qa is not None:
            payload["qa"] = {**asdict(self.qa), "extend_until": self.qa.extend_until.isoformat()}
        payload["amendments"] = [
            {"amended_at": item.amended_at.isoformat(), "fields": list(item.fields), "reason": item.reason}
            for item in self.amendments
        ]
        return payload

    def canonical_sha256(self) -> str:
        """SHA-256 of the canonical JSON representation of every block field."""
        encoded = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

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
            for label_name, value in (
                ("observed_start", self.observed_start),
                ("observed_end", self.observed_end),
                ("qa.extend_until", self.qa.extend_until),
            ):
                if (value.hour, value.minute, value.second, value.microsecond) != (0, 0, 0, 0):
                    raise ConfigError(
                        f"block {self.name}: QA-gated blocks must use UTC-midnight boundaries ({label_name})"
                    )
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


_BLOCK_KEYS = frozenset(item.name for item in fields(EvalBlock))


def _reject_unknown_keys(raw: dict[str, Any], allowed: frozenset[str], context: str) -> None:
    """Fail loudly on typos or unsupported registry keys."""
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise ConfigError(f"{context}: unknown key(s): {', '.join(unknown)}")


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
    _reject_unknown_keys(raw, _QA_KEYS, f"block {block} qa")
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
        _reject_unknown_keys(item, _AMENDMENT_KEYS, f"block {block} amendment")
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


def _departures_overlap(start_a: date | None, end_a: date | None, start_b: date | None, end_b: date | None) -> bool:
    """Whether two optional inclusive departure-date intervals can intersect."""
    if start_a is not None and end_b is not None and start_a > end_b:
        return False
    return not (start_b is not None and end_a is not None and start_b > end_a)


def blocks_share_population(first: EvalBlock, second: EvalBlock) -> bool:
    """Whether two blocks can draw from the same schema, source and departure dates."""
    if first.schema_version != second.schema_version:
        return False
    if (
        first.source_profile is not None
        and second.source_profile is not None
        and first.source_profile != second.source_profile
    ):
        return False
    return _departures_overlap(first.departure_start, first.departure_end, second.departure_start, second.departure_end)


def validate_block_disjointness(blocks: Iterable[EvalBlock], reserved_blocks: Iterable[EvalBlock]) -> None:
    """Enforce isolation between every block and every reserved block.

    A development block may not overlap a reserved block (through its QA extension end) and may not
    end within ``MATURITY_HOURS`` of a reserved block's start, because excluding the reserved block
    would silently corrupt the development block's tail labels.
    """
    reserved = [item for item in reserved_blocks if item.role == "reserved"]
    for block in blocks:
        for res in reserved:
            if block == res:
                continue
            if block.name == res.name:
                raise ConfigError(f"block {block.name} redefines reserved block {res.name}")
            if not blocks_share_population(block, res):
                continue
            res_end = res.exclusion_end()
            block_end = block.exclusion_end()
            if block.role == "development":
                before_with_margin = block_end + timedelta(hours=MATURITY_HOURS) <= res.observed_start
                after_reserved = block.observed_start >= res_end
                if not (before_with_margin or after_reserved):
                    raise ConfigError(
                        f"development block {block.name} must end at least {MATURITY_HOURS} h before "
                        f"reserved block {res.name} starts ({res.observed_start.isoformat()}) or start at or "
                        f"after its exclusion end ({res_end.isoformat()})"
                    )
            else:
                disjoint = (
                    block_end + timedelta(hours=MATURITY_HOURS) <= res.observed_start
                    or res_end + timedelta(hours=MATURITY_HOURS) <= block.observed_start
                )
                if not disjoint:
                    raise ConfigError(
                        f"reserved blocks {block.name} and {res.name} must be separated by at least {MATURITY_HOURS} h"
                    )


def parse_blocks(raw: Any) -> dict[str, EvalBlock]:
    """Parse and validate the block file contents."""
    if not isinstance(raw, dict) or raw.get("version") != 1:
        raise ConfigError("eval-blocks file must be an object with version 1")
    _reject_unknown_keys(raw, _ROOT_KEYS, "eval-blocks file")
    items = raw.get("blocks")
    if not isinstance(items, list) or not items:
        raise ConfigError("eval-blocks file must list at least one block")
    blocks: dict[str, EvalBlock] = {}
    for item in items:
        if not isinstance(item, dict):
            raise ConfigError("every eval block must be an object")
        name = _string(item, "name", "<unnamed>")
        assert name is not None
        _reject_unknown_keys(item, _BLOCK_KEYS, f"block {name}")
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
    validate_block_disjointness(blocks.values(), blocks.values())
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


def canonical_reserved_blocks(path: Path = DEFAULT_BLOCKS_PATH) -> tuple[EvalBlock, ...]:
    """Return every reserved block from the canonical registry."""
    return tuple(block for block in load_blocks(path).values() if block.role == "reserved")


def effective_exclusions(
    block: EvalBlock,
    blocks: dict[str, EvalBlock],
    *,
    canonical: Iterable[EvalBlock] | None = None,
) -> tuple[EvalBlock, ...]:
    """Reserved blocks excluded when building ``block``: always includes the canonical registry."""
    canonical_reserved = tuple(
        item for item in (canonical_reserved_blocks() if canonical is None else canonical) if item.role == "reserved"
    )
    validate_block_disjointness(blocks.values(), (*blocks.values(), *canonical_reserved))
    combined: list[EvalBlock] = []
    seen: set[EvalBlock] = set()
    for other in (*blocks.values(), *canonical_reserved):
        if other.role != "reserved" or other == block or other in seen:
            continue
        seen.add(other)
        combined.append(other)
    return tuple(combined)


def validate_forward_dates_against_reserved(
    start: date, end: date, blocks: Iterable[EvalBlock], *, allow_reserved: bool = False
) -> None:
    """Refuse a schema-1 forward departure window that overlaps a reserved block."""
    if allow_reserved:
        return
    for block in blocks:
        if block.role != "reserved" or block.schema_version != 1:
            continue
        if _departures_overlap(start, end, block.departure_start, block.departure_end):
            raise ConfigError(
                f"forward window {start.isoformat()}..{end.isoformat()} overlaps reserved block "
                f"{block.name}; pass --allow-reserved only for the final run"
            )


def validate_training_isolation(
    blocks: Iterable[EvalBlock],
    config: TrainingConfig,
    *,
    forward: bool = False,
    allow_reserved: bool = False,
) -> None:
    """Check that a training or forward config cannot touch any registered evaluation block."""
    test_end = config.splits.test_end
    label = config.label
    for block in blocks:
        if block.schema_version == 1 and (block.departure_start is None or block.departure_start <= test_end):
            raise ConfigError(f"block {block.name}: a schema-1 block must start after the training test_end")
        if block.max_hours_to_departure is not None and not (
            label.min_hours_to_departure < block.max_hours_to_departure <= label.max_hours_to_departure
        ):
            raise ConfigError(
                f"block {block.name}: max_hours_to_departure must be inside the label domain "
                f"({label.min_hours_to_departure}, {label.max_hours_to_departure}]"
            )
    if forward:
        validate_forward_dates_against_reserved(
            config.protocol.forward_start,
            config.protocol.forward_end,
            blocks,
            allow_reserved=allow_reserved,
        )


def validate_against(
    blocks: dict[str, EvalBlock],
    config: TrainingConfig,
    *,
    forward: bool = False,
    allow_reserved: bool = False,
) -> None:
    """Cross-check blocks against the training config: no block may overlap a training split."""
    validate_training_isolation(blocks.values(), config, forward=forward, allow_reserved=allow_reserved)
    fold_names = {fold.name for fold in config.protocol.cutoffs}
    for block in blocks.values():
        if block.model_fold is not None:
            if config.protocol.kind != "backtest":
                raise ConfigError(
                    f"block {block.name}: evaluation blocks need the backtest config "
                    f"(protocol.kind='backtest'), not {config.protocol.kind!r}"
                )
            if block.model_fold not in fold_names:
                raise ConfigError(f"block {block.name}: model_fold {block.model_fold!r} is not a protocol fold")
