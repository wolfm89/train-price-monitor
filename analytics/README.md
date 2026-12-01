# Analytics

Silver-layer builds for the Train Price Monitor price dataset.

> Part of [Train Price Monitor](../README.md). See [Architecture](../docs/architecture.md#analytics-pipeline),
> [Deployment](../docs/deployment.md) and [Operations](../docs/operations.md) for the wider system.

![Analytics pipeline: weekly scheduler, silver build, bronze/silver S3, quality report and SNS](../docs/diagrams/analytics-pipeline.drawio.png)

Bronze (`s3://<scraper-bucket>/prices/`) is the scraper's Parquet output, partitioned by observation
day. The compactor rewrites a day's `batch_*` files into one `daily_*` file, so bronze is
append-and-rewrite, not immutable. The build lists the objects once and reads exactly that list, so
a batch the poller appends mid-build is simply not part of that build; the manifest records the same
list. The list is not an immutable snapshot: a compactor run that deletes a listed `batch_*` file
before DuckDB reads it can still cause a missing-object failure. The 03:00 compactor and 03:30 build
schedule normally leave a 30-minute gap; do not run them together. Silver is the conformed
snapshot the model work reads: typed, with v1/v2 semantics normalised, station context joined and
departure-month partitions.
Every run rebuilds it from scratch, so the same input produces the same rows; row order and file
split are not stable, and each build needs its own target directory and room on disk for the output
plus the spill directory (both live next to the target). Duplicate observations are removed using
the compactor's key and reported in the build stats.

## Scope of this module (v1)

Shipped here:

- `src/tpm_analytics/sql/silver.sql` — the one deterministic transform.
- `src/tpm_analytics/silver/build.py` — DuckDB session, transform execution, local Parquet output.
- `src/tpm_analytics/silver/quality.py` — the gates that must pass before a build is published.
- `src/tpm_analytics/calendar.py` — loader and DuckDB join for the training-time holiday calendar.
- `src/tpm_analytics/data/calendar.json` — generated public/school-holiday dataset (ODbL).
- `src/tpm_analytics/data/NOTICE` — data licence and attribution.
- `scripts/build_calendar.py` — manual generator for that dataset.
- `tests/` — fixture-based tests over v1-only, v2-only and mixed bronze files.

The S3 writer, manifest, pointer and Lambda handler are implemented (`publish.py`, `manifest.py`,
`handler.py`). The `AnalyticsStack` adds the image Lambda, the weekly EventBridge Scheduler trigger,
the least-privilege IAM and the failure SNS path; `ScraperStack` adds the `silver/` multipart-abort
rule. See [Deployment](#deployment).
The handler lists the bronze keys once and builds from that list, so the poller's 15-minute appends
cannot change the corpus under a nine-minute build. The list is not immutable: a compactor delete of
a listed batch can still race with the read, so keep manual builds clear of compaction.

The CLI still writes to a local directory. Reading `s3://` requires S3 credentials passed to
`run_build`; the Lambda handler supplies them from its execution role.

The SQL and the station dimension live inside the package (`src/tpm_analytics/{sql,data}`), so a
built wheel is self-contained and the image only has to copy `tpm_analytics/`.

DuckDB is pinned at 2.0.0. The transform uses `COPY … RETURN_STATS`, so the row and partition counts
come from the writer; the gate then re-counts the rows from disk and checks the partition count
against the directory tree.

## Local commands

```bash
cd analytics
uv sync --frozen        # create .venv from the lockfile (uv also provisions Python 3.15)
uv run pytest           # fixture tests
uv run ruff check .     # lint
uv run ruff format .    # format
uv run ty check         # type check
uv build                # wheel + sdist, assets included
```

Or via mise from anywhere in the repo:

```bash
mise run //analytics:test
mise run //analytics:lint
mise run //analytics:typecheck
mise run //analytics:build
```

## Running the transform locally

```bash
uv run python -m tpm_analytics.silver.build \
  --source '/path/to/bronze/prices/**/*.parquet' \
  --target /tmp/silver
```

Post-fix rows with an impossible planned duration (non-positive, over 3,000 minutes, or an arrival
at or before departure) are quarantined: they are counted, excluded from the published build, and
never counted as duplicates. The build fails if more than 100 are quarantined, so a systematic
regression cannot silently remove a meaningful share of the corpus. Pre-cutoff rows are kept
unchanged: the observation-era cutoff predates this arrival guard and marks the historical v1
era, not a duration guarantee.

The output is Hive-partitioned by `departure_year`/`departure_month`, ZSTD-compressed. ZSTD is the
measured choice: on a 4.4M-row partition it produced 127 MB against 169 MB for snappy, 142 MB for
gzip and 171 MB for lz4, at 5.9 s write time versus 4.6 s for snappy; full-column reads were equal
within noise. Storage and upload dominate a weekly batch, so the smaller file wins. The build
writes into a hidden sibling directory, runs the quality gate, and only then renames it into place,
so a rejected build leaves no target behind. `--stations` overrides the station dimension and
`--no-verify` skips the gate (debug only, prints a warning). Exit code 2 means the build was
refused: an existing target, a failed gate, an empty corpus, a URI instead of a path, or a
DuckDB/OS error. argparse also exits 2 for a usage error. Linux and macOS are supported;
Windows is untested.

## Scale (measured 2026-11-16)

The full history is 107,337,180 bronze rows in 245 files (1.7 GB) and produces 1.5 GB of silver in
8 departure-month partitions. The first production invocation with 8 GB DuckDB memory, 4 threads and a 5 GB temp limit failed
after 66 s when DuckDB's spill cap was exhausted (`5GB` is decimal, 4.7 GiB; the 10,231 MB Max Memory
reported by Lambda includes `/tmp` page cache, not a Lambda OOM). The working local profile is 6 GB
DuckDB memory, 2 threads and a 7 GB temp limit (`7GB` = 6.5 GiB): the verified build takes 8m04s,
removes 1,162 duplicate observations and peaks at 3.5 GB of spill. The dedupe computes a null-safe
key hash, identifies only the repeating keys and applies the row window to that small set; a global
window over all rows needs more than 9 GB of spill. The deployed Lambda builds took 576 s / 573 s
(build phase) and removed 1,164 duplicates; `build_budget_seconds=690` leaves room for the 20 s
publish.

The Lambda is sized for that corpus: 10,240 MB memory, 10,240 MB ephemeral storage, 900 s,
`memory_limit=6GB`, `threads=2`, `SILVER_MAX_TEMP_SIZE=7GB`. Measure the next production run before
trusting the schedule. If the corpus outgrows it, split the build by departure month.

```bash
uv run python -m tpm_analytics.silver.build \
  --source '/data/prices/**/*.parquet' --target /data/silver \
  --threads 2 --memory-limit 6GB --max-temp-size 7GB
```

Re-run this before an engine upgrade and before the stack lands. It is not part of CI.

## Publishing

The Lambda handler builds into a local temp directory, verifies it, and publishes:

```
silver/builds/<build id>/departure_year=YYYY/departure_month=MM/*.parquet
silver/builds/<build id>/_manifest.json
silver/_latest.json
```

- The **manifest** records `build_id`, the source glob and the exact object list that was read,
  rows in/out, duplicates removed, quarantined rows, partitions, duration, transform version,
  DuckDB version, SHA-256 of the SQL, station dimension and constants, the handler warnings, and
  every output file with its size. Manifest version 3 adds `quarantined_rows`; the reader still
  accepts version 2 and defaults the field to zero. The bucket
  comes from the store that wrote the bytes, so it cannot disagree with them. An empty
  `TRANSFORM_VERSION` falls back to the SQL hash, so provenance is never blank.
- The **pointer** is written last, after the manifest is read back and every file is present with
  the recorded size. The pointer write is the commit point: an exception before it deletes the
  half-written build; a pointer PUT that errors is assumed to have landed and the build is kept.
  A killed process (timeout, OOM) cannot clean up: it leaves a prefix without a manifest.
  Retention reclaims such a prefix once it is older than an hour, which is long after any
  in-flight upload could still be running.
- **Retention** keeps the newest two builds (`SILVER_KEEP`, minimum 2 so one cycle of readers
  always survives), only counts ids that match the build-id format and have a readable,
  consistent manifest, never deletes the build the pointer names, and only deletes a complete
  build once it is a day old. A manifest that cannot be read is never deleted.
- **Refusals:** a corpus that shrank by more than 10 % against the pointed-at build, more than
  0.01 % removed rows, removed rows that are not exactly the duplicates in eligible bronze, or
  more than 100 quarantined rows. Quarantined rows are subtracted before the duplicate accounting.
- The handler ignores the event: source, bucket, prefix, sizing, alert topic and log group come from
  the environment (`SILVER_BUCKET`, `SILVER_PREFIX`, `BRONZE_SOURCE`, `SILVER_THREADS`,
  `SILVER_MEMORY_LIMIT`, `SILVER_MAX_TEMP_SIZE`, `SILVER_KEEP`, `TRANSFORM_VERSION`,
  `ALERT_TOPIC_ARN`, `LOG_GROUP_NAME`), so an invocation cannot disable the gate. `TRANSFORM_VERSION` is the commit SHA
  in CI; empty falls back to `sql-<hash>`. Any handler exception is re-raised with the structured
  `silver_build_failed` payload as its message; the Lambda on-failure destination publishes it after
  the retries. A handled failure does not move the pointer.

For local S3 reads, install the extension once and point DuckDB at it:
from `analytics/`, `mise run //analytics:httpfs` then
`DUCKDB_EXTENSION_DIR=.duckdb-extensions` (the script and the variable are CWD-relative).
The Lambda image bakes the same extension into `/opt/duckdb/extensions`.

`tests/test_publish.py` and `tests/test_handler.py` exercise the whole path against a local
`ObjectStore`, and `tests/test_storage.py` covers the S3 implementation with botocore's
`Stubber`. The tests never write to AWS.

## Deployment

`AnalyticsStack` deploys the Docker image as an x86_64 Lambda with 10,240 MB memory, 900 s timeout,
10,240 MB ephemeral storage, no VPC and reserved concurrency 1. EventBridge Scheduler runs it every
Sunday at 03:30 UTC, after the 03:00 compactor. It reads `prices/`, writes `silver/` and keeps the
newest two builds; quality reports are kept indefinitely. IAM is prefix-scoped: read bronze,
read/write silver and delete/abort only under `silver/builds/`.

Full stack, bootstrap, inputs and outputs are in [Deployment](../docs/deployment.md). Set
`CDK_ANALYTICS_PAUSED=1` for a paused deploy; CI defaults to paused when the repository variable is
unset. Enable it with `0` after the first-run checks.

First run:

```bash
cd ../infrastructure
CDK_APP_NAME=TrainPriceMonitor CDK_DOMAIN_NAME=example.com CDK_SES_FROM_EMAIL=noreply@example.com \
  CDK_ANALYTICS_PAUSED=1 CDK_TRANSFORM_VERSION="$(git rev-parse HEAD)" \
  npx cdk deploy AnalyticsStack
FN=$(aws cloudformation describe-stacks --stack-name AnalyticsStack \
  --query "Stacks[0].Outputs[?OutputKey=='SilverFunctionName'].OutputValue" --output text)
aws lambda invoke --function-name "$FN" --invocation-type Event \
  --payload '{}' --cli-binary-format raw-in-base64-out /tmp/silver.json
```

The invoke is asynchronous; `/tmp/silver.json` contains `{"StatusCode": 202}`. Wait about 12
minutes, or watch the log group for `silver build finished`, then inspect `silver/_latest.json`,
`silver/builds/<id>/_manifest.json` and `silver/quality/_latest.json`. A synchronous invoke can
outlive the CLI connection and create a duplicate build.

A failed attempt raises a `silver_build_failed` payload and the on-failure destination publishes one
notification after every retry fails. A report-query failure fails the build before the pointer
moves; a report-write failure after publish is logged and does not roll back. See
[Operations](../docs/operations.md) for runbooks.

## Quality report

Every successful build writes a weekly quality profile:

```
silver/quality/<build_id>.json
silver/quality/_latest.json
```

`_latest.json` is a small pointer to the newest report:

```json
{
  "build_id": "20261122T033000Z-abcdef12",
  "report": "silver/quality/20261122T033000Z-abcdef12.json",
  "generated_at": "2026-11-22T03:42:00+00:00"
}
```

The report is `report_version: 1` and has this shape:

```json
{
  "report_version": 1,
  "build_id": "...",
  "generated_at": "...",
  "status": "ok",
  "window": { "days": 7, "baseline_days": 28 },
  "metrics": {
    "rows": { "by_observed_day": [], "last_7d": 0, "prior_7d": 0, "change_pct": null },
    "routes": { "expected": 140, "active_last_7d": 140, "coverage": 1.0 },
    "route_days": {
      "expected": 980,
      "observed": 980,
      "final_7d_covered": 0,
      "final_7d_coverage": 0.0,
      "final_24h_covered": 0,
      "final_24h_coverage": 0.0
    },
    "nulls": { "fare": { "rate": 0.0, "v2_rate": 0.0 }, "load_factor": { "rate": 0.0 } },
    "freshness": { "latest_observed_at": "...", "hours": 0.0 }
  },
  "thresholds": {
    "expected_route_count": 140,
    "final_7d_coverage_min": 0.8,
    "final_24h_coverage_min": 0.6,
    "route_coverage_min": 0.9,
    "rows_drop_pct_max": 0.35,
    "freshness_hours_max": 36,
    "fare_null_rate_max": 0.1,
    "load_factor_null_rate_max": 0.35
  },
  "violations": [{ "metric": "...", "value": 0.0, "threshold": 0.0, "message": "..." }],
  "build": {
    "manifest": "silver/builds/<id>/_manifest.json",
    "rows_out": 0,
    "quarantined_rows": 0,
    "partitions": 8
  }
}
```

Rows per observed day and `build.partitions` are report-only. The tripwire thresholds live in
`silver-config.json` under `quality`:

| Metric                  | Warning when                            |
| ----------------------- | --------------------------------------- |
| `final_7d_coverage`     | below 0.80                              |
| `final_24h_coverage`    | below 0.60                              |
| `route_coverage`        | below 0.90 of the 140-route catalogue   |
| `rows_change`           | more than 35 % below the preceding week |
| `freshness_hours`       | newest observation older than 36 h      |
| `fare_null_rate`        | above 0.10                              |
| `load_factor_null_rate` | above 0.35                              |

`rows_last_7d`, `route_days_observed` and `route_count_mismatch` are also emitted as violations but
have no configurable threshold.

`final_7d_coverage` and `final_24h_coverage` count completed route-days whose newest observation
**at or before the day's first departure** is no more than 7 days / 24 hours older than that first
departure. They measure coverage before the route-day starts, not the scraper's final 3-hour
window, which lands after the first departure for most route-days; `freshness_hours` and `rows`
cover the overall scrape gap. Re-anchoring these two metrics on the day's last departure is a
candidate for `report_version: 2`.

Initial baseline (2026-11-16 production build `20261116T213950Z-513cc946`): 504,383 rows in the
last 7 days (583,516 prior, −13.6 %), 140/140 active routes, 980 completed route-days, final-7d
coverage 0.8847, final-24h 0.7622, fare null rate 4.01 % (v2 7.18 %), load-factor null rate
27.96 %, freshness 4.08 h, report generation 3.5 s / 3,555 bytes, status `ok`. The 0.80/0.60
thresholds are regression tripwires below this baseline, not a statement that current coverage is
failing.

A breach publishes one normal-priority `silver_quality_failed` event listing up to ten violations
(the Pushover message shows the first three plus a count); it does not fail the build or move the
pointer back. A report-query failure fails the build before publish; a report-write failure after
publish is logged and leaves the verified build in place. A pointer-write failure after the report
lands still returns the versioned report key and leaves `_latest.json` stale. Report writes use one
attempt with short
SDK timeouts. If less than 20 s remain after publish, the report write is skipped; after a
successful write, the warning is skipped if less than 20 s remain. Reports are kept indefinitely
for now; the two-build retention only applies to `silver/builds/`.

Fetch the latest report with AWS credentials:

```bash
BUCKET=$(aws cloudformation describe-stacks --stack-name ScraperStack --region eu-central-1 \
  --query "Stacks[0].Outputs[?OutputKey=='ScraperBucketName'].OutputValue" --output text)
aws s3 cp "s3://$BUCKET/silver/quality/_latest.json" - --region eu-central-1
```

The report contains counts, rates and timestamps over the scraped corpus; no route IDs, station
IDs, prices or user data.

## Column contract

Silver has the 22 bronze columns plus the columns below. Each file carries 37 columns; the
partition columns `departure_year`/`departure_month` exist only in the directory path, so a hive read
yields 39.

| Column                                             | Rule                                                                                                                                                                                    |
| -------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `transfers_raw`                                    | the bronze `transfers` value, kept for provenance; **v1 counts vehicle legs (2× the changes), v2 counts changes**                                                                       |
| `transfers_actual`                                 | `transfers_raw // 2` for v1, `transfers_raw` for v2                                                                                                                                     |
| `load_factor_ordinal`                              | stored ordinal when present, else derived from `load_factor` (`low`/`low-to-medium`=1, `high`=2, `very-high`=3, `exceptionally-high`=4)                                                 |
| `departure_date`                                   | `CAST(departure_local AS DATE)`                                                                                                                                                         |
| `departure_weekday`                                | ISO: `isodow - 1`, **0 = Monday … 6 = Sunday**                                                                                                                                          |
| `departure_hour_local`                             | hour of `departure_local`                                                                                                                                                               |
| `departure_iso_week`, `departure_iso_year`         | ISO-8601 week and week-year of `departure_local`; weeks start on Monday                                                                                                                 |
| `is_weekend`                                       | `departure_weekday >= 5` (Saturday or Sunday)                                                                                                                                           |
| `distance_km`                                      | haversine between the station coordinates, R = 6371.0088 km                                                                                                                             |
| `origin_state`, `dest_state`                       | federal state from the station dimension                                                                                                                                                |
| `origin_station_category`, `dest_station_category` | DB station category (1–7)                                                                                                                                                               |
| `timetable_period`                                 | `2025-12` before 2026-12-13 local, `2026-12` after                                                                                                                                      |
| `observation_era`                                  | `dense` before 2026-09-01, `sparse` before 2026-11-13 18:15:49 UTC, `post-fix` after                                                                                                    |
| `scrapes_per_route_day_final`                      | distinct `observed_at` per `(route_id, local departure date)` over the **whole corpus alive at build time** — a final-corpus property: using it as a covariate leaks later observations |

`departure_local` is `timezone('Europe/Berlin', departure_planned AT TIME ZONE 'UTC')`. Every
calendar attribute and the timetable period use it, because the DB timetable runs on local time: a
00:30 CET departure is 23:30 UTC the day before. Silver timestamps are millisecond precision
(`TIMESTAMP_MS`), matching bronze; the data is minute-scale, so finer precision buys nothing.

## Station dimension

`src/tpm_analytics/data/stations.json` holds one row per station in the scraper's route catalogue
(`scraper/stations.json`): `eva`, `name`, `lat`, `lon`, `state`, `category`.

Coordinates, federal state and DB station category come from
[`db-stations`](https://github.com/derhuerst/db-stations) 5.0.2. The underlying station data was
published by Deutsche Bahn under
[CC-BY-4.0](https://creativecommons.org/licenses/by/4.0/); this file is a subset of 14 stations
with renamed fields and the category and federal state extracted, which is the attribution and
change notice the licence requires.
`tests/test_station_dimension.py` fails if the scraper catalogue contains a station that is missing
here, so the two files cannot drift apart silently. Keep retired stations in the dimension: bronze
never forgets them, and a missing row fails every future rebuild.

## Holiday calendar

`src/tpm_analytics/data/calendar.json` is a generated, versioned German public- and school-holiday
dataset for the training builder (2026–2028, all 16 states). `src/tpm_analytics/calendar.py` loads
and validates it and joins it to route-days; it makes no network calls. The data is ODbL-1.0 while
the code is GPL-3.0.

Regenerate with `mise run //analytics:calendar` and check drift with
`mise run //analytics:calendar:check`. The schema, source filters, licence and refresh runbook are
in [src/tpm_analytics/data/README.md](src/tpm_analytics/data/README.md).

## Baseline training builder

The optional `train` group builds a **v1-only** journey panel with a next-day price-breach label,
joins the holiday calendar and writes one Parquet file per split. Training is local: nothing is
uploaded and no AWS resource is created. Downloaded silver belongs under the ignored
`analytics/.data/` directory.

```bash
uv sync --group train
mise run //analytics:train -- --source .data/silver/<build> --profile   # profile only
mise run //analytics:train -- --source .data/silver/<build>
mise run //analytics:train:study -- --source .data/silver/<build> --forward-availability artifacts/<run>/forward_input.parquet
```

`--source` accepts an S3 pointer, a Parquet glob, a single file, a local directory or a local
`_latest.json` pointer; S3 needs `DUCKDB_EXTENSION_DIR` and the httpfs extension
(`mise run //analytics:httpfs`). The default config is `config/training.json` (backtest);
`config/training-static.json` keeps the legacy static-split path for exact reference comparisons.

The training CLI defaults to a 6 GB DuckDB memory limit and 100 GB of temp spill space; both are
recorded in `dataset_manifest.json`, together with the sampled `duckdb_temp_peak_bytes`. The
default backtest sample is **10 %**; it measured 39.1 GiB peak temp and 7.93 GiB peak RSS. The 5 %
static path stays frozen; 25 % needs the loader change.

The default protocol is a **rolling-origin backtest**. The dataset is built once; each fold
selects rows by `snapshot_at` and `label_window_end`, and purges on the label end, never on the
snapshot time. A fold trains on labels that matured at least
24 h before the cutoff, calibrates on the following 7 days and tests the week after that. The recipe
(model family, settings, calibration method, threshold rule) is selected on the 22 and 29 June
development folds, written to `recipe.json`, and refitted on each evaluation fold without any
selection. The selection is a joint search over every model x calibration pair: a paired
departure-date cluster bootstrap (2,000 replicates) on delta log loss and delta Brier replaces a
simpler choice only when the log-loss interval is entirely below zero and the Brier interval is not
entirely above zero. Complexity order is base rate < logistic < HGB and
sigmoid = temperature < isotonic < covariate. Each comparison uses a two-sided 95 % interval
(an effective one-sided 2.5 % level) and the search runs four comparisons per model without a
family-wise correction; model deltas are large, the calibration comparison is borderline. The full
selection table is in `recipe.json` and is excluded from the recipe hash; its own
`selection_table_sha256` is recorded. Evaluation and sparse-era folds are scored
only with `--evaluate-test`; development folds are always reported. The static splits remain available through
`config/training-static.json`; their four split digests, validation predictions and
`calibration.csv` must match the static reference run byte for byte, and the static metrics
(Brier 0.0911551, log loss 0.2975124, threshold 0.4844156, precision/recall) must not move. The pin
covers the chosen model/calibrator, validation predictions, `calibration.csv`, the four split
digests and those headline metrics. The base-rate/logistic candidate tables and the
paired-vs-logistic interval are **not** pinned because the later selection step upgraded those
candidates. Model
serialisation, provenance files and the config hash differ; the hash changes because the config
gained `threshold_min_alerts`, while the report also loses the risk-band sentence (which changes
report bytes, not the config hash).
A series may span a cutoff because labels are purged and every feature is past-only. Backtest
mode still requires the static `splits` block: it bounds the panel at `test_end`, but those splits
are not used for scoring. Long backtests
can resume with `--cache-dir`: finished folds and the frozen recipe are checkpointed there, keyed
by the config, dataset digest and a fit-code hash. Checkpoints keep report state plus the fitted
model and calibrator that permutation importance needs, never the training panels; verify a
checkpoint's `pkl_sha256` before reusing it. A dirty tree disables reuse. Delete the cache
directory to force a clean refit. Verify `pkl_sha256` before reuse; the hash ships in the same
cache directory, so it proves integrity, not authenticity.

A cache-free 5 % development run (`pr6-dev`) peaked at 6.30 GiB; an earlier twin reached 6.35 GiB;
the final cold run (`pr6-final-r3`) reached 6.24 GiB. The dataset build sets the peak. Earlier cold
runs recorded 11.0-11.5 GiB under concurrent load, so measure the phase you care about. **6.6 GiB
was the 5 % review ceiling**, not the 10 % target. The 10 % run measured 7.93 GiB peak RSS
(6.35 GiB dataset, 7.93 GiB run); the 10 % profile measured 39.1 GiB peak temp. The 10 % gate is
≤ 11 GiB. The 10 % build
needs at least ~40 GiB free on the `artifacts/` volume; 25 % is untested and needs much more.
Raise the memory limit and improve the loader before trying 25 or 50 %.

Calibration offers sigmoid, temperature, isotonic and a **covariate** calibrator: a logistic model
on logit(score), TTD-band dummies, band x logit interactions and log(1 + headroom), one model for
every limit. It is checked for monotonicity in score in every band and for non-increase in
headroom; a violation falls back to isotonic and the requested and fitted methods are recorded per
fold. Every calibrator output is clipped to [1e-6, 1 - 1e-6]. The per-headroom tables use the
selected calibrator at each headroom; the old per-headroom isotonic is the `Brier isotonic`
diagnostic column. The static path keeps its three legacy methods.

Thresholds are chosen per headroom x TTD band on the calibration block's out-of-fold calibrated
scores: the highest recall whose one-sided 95 % Wilson lower bound on precision is at least
`report.threshold_precision_floor` (0.70) with at least `report.threshold_min_alerts` (30) alerts.
A cell with no qualifying operating point does not alert. The report shows calibration-block and
test precision/recall, the share of cells that held the floor on test (point-estimate precision;
the development and evaluation rates are both reported), and precision at fixed recalls per band.
The Wilson bound is **nominal**: it assumes independent rows, while alerts within a departure date
share the same fare movement. The measured design effect is 1.4-3.2x, a boundary rule is expected
to hold on roughly half of new cells, and a departure-date cluster bound should replace this at
scale.
Treat the hold rate as descriptive; cells with fewer than 100 test alerts or under 5 % recall are
nominal only. Pooled precision and recall use each row's own fold and cell threshold; the
intervals are conditional on the fitted thresholds. Cell rows relabel every test row at the cell's
headroom; the pooled cell-threshold figure uses each row's assigned headroom.
`threshold_min_alerts` is backtest-only; the static path uses the legacy global threshold and does
not enforce a minimum alert count.

Decision value uses the primary 20-28 h `check_at`: an alert means book now and no alert means
wait one day. It reports the saving against waiting (the current product, primary) and against
booking now, each with a departure-date cluster interval, a random alert at the same share, both
perfect-breach oracles, perfect timing against booking now and the mean cost of waiting. Near
departure the policy is roughly break-even against booking now at low headroom and loses several
euros at 20-30 % headroom; the oracle columns are point estimates. Grouped permutation importance
covers the configured feature families on the pooled development test blocks (the calendar family
is empty when `calendar.feature_set` is `none`; the analog families are present only when the
switch is on); the `limit` family is the label's own headroom parameter, not a market driver. The sample is allocated equally across all development departure dates, so
the mean is date-weighted; permutation is global across dates. The date spread is reported next to
the repeat spread; within-date permutation is a future refinement.

`--forward` builds the unscored October-November forward Parquet (24 h-7 d, grid columns only, no
labels or check fares). The smoke build uses a documented 5 % route-day sample because the
all-route build exceeds the host memory ceiling; a later sample-scale run raises it for scoring.
`--score-forward PATH` fits the 14 September forward fold, scores that Parquet and writes
`forward_predictions.parquet` plus `forward_smoke.json`; it computes no labels or metrics.

Evaluation blocks are pre-registered in `config/eval-blocks.json`. `v1-forward` holds the
October–November v1 departures, observed from the 14 September forward cutoff; `nav-dev` is the
`dbnav` development window (2026-11-23 16:29 → 11-30 20:00 UTC, ending 28 h before `nav-1202`
starts so its tail labels stay clean); `nav-1202` is the reserved `dbnav` block (snapshots
observed 2026-12-02 → 12-21 UTC, extendable to 12-31 by the day-level coverage gate). The
frozen v1 model is scored on the reserved blocks once, in the final evaluation; until then their
labels are not read. Both reserved blocks are scored on 24–168 h (`max_hours_to_departure`, the
protocol's forward and sparse-era domain): since 5 September the scraper re-scrapes 7–30 d targets
every 8 days, so a snapshot beyond 168 h has no next-day check (`14-30d` is never labelled). The
size floors count eligible snapshots inside that domain, and every band that starts in it must
reach the per-band floor. A correction made before a block's outcomes are read is logged in its
`amendments` list (date, fields, reason); 2026-12-01 added the 168 h domain to both reserved blocks
before the `nav-1202` window opened.

`--block-qa NAME` checks a block's daily scrape coverage, window extension and maturity status
without reading any fare or label and without `--allow-reserved`, writing `block_qa.json` (with
`ready_to_build`). The daily QA metric is distinct silver `(route_id, departure_date, observed_at)`
per UTC day with `observed_at < departure_planned`; every calendar day in
`[observed_start, extend_until)` is emitted, gaps are measured continuously across midnight so
cross-midnight outages are never halved, and each failing covered day extends
`effective_observed_end` by one day up to `extend_until` until `passing_days` reaches the nominal
day count (uncovered future days never trigger speculative extensions).

`--eval-block NAME` builds one registered block and stops; it never trains and never writes the
training splits:

```bash
mise run //analytics:train -- --source .data/silver/<build> --eval-block nav-dev --out artifacts/nav-dev
```

The block uses the training feature spec, chains and next-day labels. History is every earlier
row of the block's departures in any source era (v1 rows feed a v2 snapshot's history when the
itinerary key matches); only the block's own population (window through `effective_observed_end`,
schema, source, departures) becomes snapshots, with `split` set to the block name. Rows after
`effective_observed_end` plus the 28 h check window are never read, and the snapshot population
(through `extend_until`) of every other reserved block — always including the canonical registry —
is excluded, so a development build cannot see reserved fares. Rows of another schema or source
inside the snapshot or check-target windows fail the build. Reserved builds require
`--allow-reserved`, a passing QA gate (when registered) and complete label maturity
(`labels_complete`). Training, `--forward` and `--score-forward` also check the canonical
registry and refuse any overlap with a reserved block (`--forward` and `--score-forward` require
`--allow-reserved`). Output: `eval_block/<name>.parquet`, `eval_block_column_roles.json`
(`schema_version`, `source_profile`, `source_era`, `history_crosses_source` and
`history_first_era` are audit columns) and `eval_block_manifest.json` with counts by TTD band,
per-day target-scrapes and scrape gaps, QA verdict, maturity status, registered floors (with the
evaluation domain they count), dataset-code/lockfile/calendar provenance and a content digest.
Development blocks also record the censoring table and the listing-fallback share; reserved blocks
withhold every outcome statistic. `--block-sample-rate` samples route-days (default 1.0).

`--feature-study` is the reproducible feature-family study. It builds one dataset with every
candidate column (`calendar.feature_set = full` plus the analog-departure columns), fits the frozen
HGB + temperature recipe on the development folds only and refuses `--evaluate-test`. It requires
`--forward-availability`: the keep decision uses the measured forward-set analog availability,
not the grid upper bound. The fixed
arms are `analog_d1` vs base, `analog_d1 + analog_d7` vs `analog_d1`, and
`calendar_public`, `calendar_public_school` and `calendar_full` vs base. It writes
`feature_study.json` and `feature_study.md` with paired overall and per-band intervals,
availability by band/era, the coverage profile and a decision per family.

The analog-departure switch is `features.analog_departures` (`enabled: false`, `offsets_days: [1, 7]` by
default) and stays off. When enabled, the builder reads the analog route-days from the **full v1
silver**, not the sampled panel; enabling it in a normal build adds the columns to the model spec,
but the study harness is the supported way to test them. The analog is the same route, class and first-train number on
`D - k` with a planned departure within 15 minutes, observed at or before the snapshot. The price
analog is the closest lead within 12 hours; the rise analog is the closest-lead observation whose
own next-day point (20-28 hours later, closest to +24 hours) is also at or before the snapshot.
The feature is exactly causal; departure times are compared on the circular Europe/Berlin
time of day to the second. Tie-breaks are closest lead, larger lead, closest departure time,
lowest price, then the analog's series key. `--feature-study` forces the switch on for the study build; the
coverage profile measures the D-1 scrape grid over the latest 28 days of silver. A family is kept
only if it passes the recipe replacement rule at full availability **and** the coverage stress test
does not make it significantly worse overall or at 1-7 days, with a non-positive point estimate.
The stress target uses the actual availability measured on `--forward-availability` for 1-7 days
and fills the 7-30 day bands from the coverage profile; the grid-level profile is an
observation-weighted v1+v2 upper bound, not the snapshot population. The analog source is v1-only:
rerun the study when the **v1 actual** 1-7 day analog availability reaches 80 % or after four weeks
of lead-phase paired scrapes, and port the analog builder to v2 before expecting the paired
scraper data to
help. The 10 % study is unmeasured and can exceed the 100 GB default; set `TRAIN_DUCKDB_MAX_TEMP_SIZE`
and record `duckdb_temp_peak_bytes`. `--cache-dir` resumes backtest folds. `--dataset-cache-dir` reuses a
matching dataset build (default `artifacts/.cache/datasets`); reuse is allowed only on a clean tree,
verifies every split hash and records the reuse key. Pass `--no-dataset-cache` for an independent
build, and note that two clean builds are only independent when the dataset cache is disabled or
pointed at a fresh directory. Each distinct dataset-code/config/source build can add about 204 MB
at 10 % to the dataset cache; delete `artifacts/.cache/datasets` to reclaim it.
The report shows eligibility, label coverage, known limitations and the git/silver/config
provenance; artifacts stay in the ignored `analytics/artifacts/<run_id>/`.

The label is the **next-day fare**: the journey chain's fare at the route-day check closest to
`t + 24 h` inside 20-28 h, before departure. A row is eligible when that check scrape exists; the
label is the chain fare at it. Censor reasons are `no_check`, `not_listed`, `fare_lost` and
`unpriced_snapshot`; `censored` counts eligible rows without a label, so `no_check` is not in it.
A missing chain at the check is `not_listed`, not a negative, and `fare_lost` is a v2
listed-without-fare check after the priced snapshot. `unpriced_snapshot` is reserved until the
panel admits unpriced snapshots. `never_priced` is a source-level audit state (an id with no
priced observation); it is not a per-row censor.
`label_observed` also requires a priced snapshot. Fares and current prices are compared as integer cents
(`check_cents * 100 >= price_cents * (100 + headroom)`), so a fare exactly on the limit counts as
reached and the SQL and numpy paths share one definition. `label_window_end` is the check time and
is at most `t + 28 h`. The within-24 h maximum remains a diagnostic on R24-covered 24 h-7 d rows.
The snapshot domain is `24 h <= hours_to_departure <= 30 d`; the test split is a future-
**departure** cohort, not a future-era holdout.

Snapshots keep the **first observation per bin** (12 h outside 48 h, 1 h inside). The label window
and history features follow the **journey chain**, not the itinerary-keyed series: a series that
stops appearing is linked to the next series with the same route, class and first-train number, a
planned departure within 15 minutes and its first observation at the next route-day scrape. Links
are one-to-one and maximum-cardinality; the matcher prefers the closest departure but a crossing
pattern may use the second-closest candidate. An arrival change therefore keeps the journey; a
different train or a shift above 15 minutes starts a new chain. The decision is causal: if the old
itinerary later returns it becomes a new incarnation (`#r` suffix), so no link uses a later
observation. Split detection iterates to a fixed point, so a successor that is itself a later
incarnation can also close the predecessor's gap. A split is committed only when the one-to-one
matcher accepts the continuation; a rejected candidate leaves the return in the earlier
incarnation. `--strict-chains` drops ambiguous candidates; it is a sensitivity run, not the
default.

One population is used for training, selection, calibration, threshold and evaluation: every
eligible row with a known next-day check fare. The future evidence tier is a diagnostic stratum,
not a population.

The backtest writes `backtest.json`; the static path writes `metrics.json`. Both carry the
evaluation diagnostics: eligibility and censoring, the
route-day check grid (`check_at`, `check_lag_h`), the within-24 h diagnostic on R24-covered rows,
bin collisions, history depth, missing-at-check shares, the scrape 10-16 h ahead profile, the
climatology baseline, per-headroom x TTD metrics, strata, clustered intervals, calibration
slope/intercept/ECE per headroom x band x era, per-cell thresholds and decision value. The static
report keeps its 20-24 h crossed-back decision-value diagnostic. The static path writes
`predictions/<split>.parquet` and `model.joblib`; the backtest writes
`predictions/backtest.parquet` and no model file. Never load a model file you did not produce.
Test-split label and model diagnostics are gated by `--evaluate-test`; journey
disappearance is a corpus-level diagnostic that includes test departures.

The profile also reports the causal chain link rate and incarnation count, the v2 `journey_id`
overlap (split/merge rate), route-day scrape cadence, same-scrape duplicate keys and the
cross-sections whose three-peer status depends on them. The **source-shift audit** splits the
corpus into `v1`, `v2-web` (schema 2, DB web API) and `v2-nav` (schema 2, DB Navigator API from
2026-11-23 16:29 UTC) and, at each boundary, reports identical-itinerary-key continuation and fare
continuity next to a same-era control, plus categorical values never seen in the v1 training
departures. On `20261129T122501Z-62a1b1e5` the key continues 99.9 % across the schema cutover
but only 86.1 % across the API switch (control 99.0 %), because the Navigator API names regional
trains by line (`RE5`) instead of by number. `column_roles.json` lists every output
column as `features`, `candidate_feature` (study-only), `labels` or `audit`;
`observation_week` is the Europe/Berlin ISO week.

## Semantics the transform encodes

- `schema_version` is `1` when the column is absent or null (files written before schema v2).
- v1 `load_factor` only had three buckets. `low` really means "neither high nor very-high", so it
  also swallowed the rare `exceptionally-high`; mapping it to ordinal 1 is the same approximation
  the scraper's own `legacyLoadFactorOrdinal` makes.
- v1 dropped journeys without a fare, v2 keeps them with `fare_lowest_eur IS NULL`. Comparing fare
  distributions across eras therefore mixes a selection effect with the era effect.
- `journey_id` is null for every v1 row; it is never re-derived. `train_numbers`, `source_profile`
  and `query_mode` are backfilled for v1 rows with the same defaults the compactor uses
  (`train_number`, `dbweb`, `bestprice`).
- Duplicate observations (same compactor key) are collapsed to one row. The historical corpus has
  1,164 such rows, from days whose batch files outlived their daily file.
- Post-cutoff rows with an impossible duration or arrival are quarantined before dedupe; they are
  counted in `quarantined_rows`, excluded from the build, and not treated as duplicates. The
  observation-era cutoff predates this guard, so pre-cutoff history is kept unchanged.
- Odd v1 `transfers` values (370 rows in the historical corpus) become a NULL `transfers_actual`:
  the old poller counted every leg including footways, and an odd count cannot be halved exactly.
- `timetable_period` is derived from the departure date, not from the deploy. `TIMETABLE_BOUNDARY`
  and `TIMETABLE_REVIEW_AFTER` both live in `silver/constants.py`; the build fails once departures
  reach the end of the reviewed period, so a forgotten December or June edit cannot silently
  mislabel a year of data.
