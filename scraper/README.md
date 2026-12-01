# Scraper

An independent serverless pipeline that collects, stores, and compacts Deutsche Bahn price data.
It runs alongside the main application and is deployed as a separate CDK stack (`ScraperStack`).

> Part of [Train Price Monitor](../README.md). See [Architecture](../docs/architecture.md#scraper-pipeline),
> [Configuration](../docs/configuration.md#scraper) and [Deployment](../docs/deployment.md).

## Architecture

![Scraper pipeline: EventBridge schedules, Hydrator, Poller, Compactor, DynamoDB schedule table, DB Vendo and bronze S3](../docs/diagrams/scraper-pipeline.drawio.png)

The pipeline has three Lambda functions driven by EventBridge schedules, a DynamoDB table that
tracks what to scrape and when, and an S3 bucket that stores price observations as Parquet files.
The same bucket also holds the silver builds and quality reports written by the analytics stack; the
scraper only writes `prices/`.

## Components

### Hydrator (`src/hydrator.ts`)

- Runs nightly at 02:00 UTC.
- Seeds the DynamoDB schedule table with scrape targets for the next N days (default: 60).
- Creates `ROUTE#{id}#DATE#{date}` items with `PENDING` status and an initial `next_scrape_at`.
- Uses conditional writes (`attribute_not_exists`) to avoid overwriting already-seeded rows.
- Assigns each target a TTD (Time-To-Departure) tier that determines scrape frequency.
- `HYDRATOR_FULL_SEED=1` also backfills `due_key` on rows seeded before the `ByDue`
  index existed; run it once after deploying a schema change that adds that key,
  otherwise those rows are invisible to the poller. A full seed writes ~8,400 items
  against a 5 WCU table, so raise the table's write capacity for the run or it will
  exceed the 15-minute timeout. The handler now throws when any write fails.

### Poller (`src/poller.ts`)

- Runs every 15 minutes with a batch of 20 targets (40 DB calls).
- Queries the DynamoDB GSI (`ByDue`) once per tier in priority order (NEAR, MID, FAR), up to 20
  targets (plus 8 expired-scan slack), so near departures are served first when capacity is short.
- Deletes targets whose departure day has started (Europe/Berlin) instead of scraping them: DB
  returns no journeys for the current day.
- Makes two API calls per target to the DB Vendo bestprice endpoint (1st and 2nd class).
- Extracts journey data (price, duration, transfers, load factor) and writes Parquet to S3.
  Journeys whose planned duration is not between 1 and 3,000 minutes are skipped, so a malformed
  upstream itinerary cannot write an impossible duration.
- Reschedules each target based on its updated TTD tier after a successful scrape.
- Handles rate limits (429) with a 5-minute retry backoff, and ends the batch on `DbThrottledError`.
- Ships as a **Docker Lambda** with the pre-built ESM bundle (no build inside the container). The
  transport is pure Node (`node:https`) with rotating browser-like TLS profiles; there is no native
  module.

### Compactor (`src/compactor.ts`)

- Runs nightly at 03:00 UTC.
- Consolidates all `batch_*.parquet` files from the previous day into a single `daily_*.parquet`.
- Verifies the merge before deleting originals: Level 1 compares in-memory and
  parquet-metadata row counts, Level 2 re-reads the generated buffer and compares
  full content fingerprints.
- De-duplicates rows from concurrent poller invocations.
- Retains existing `daily_*` files in the merge to handle compaction retries.

### DB Vendo Client (`src/client.ts`)

- Singleton wrapper around `db-vendo-client` (Deutsche Bahn's internal timetable API).
- Uses the DB Navigator profile (`dbnav`, `app.services-bahn.de`). The bahn.de web API
  (`int.bahn.de`) began refusing every AWS Lambda egress IP with `403 OPS_BLOCKED` on 2026-11-23;
  the Navigator API still serves the same daily prices.
- Uses the `tagesbestpreis` (bestprice) endpoint, which returns all trains for a full calendar day
  in a single call. The request needs `X-Correlation-ID` and explicit Deutschland-Ticket flags.

### TTD Tiering (`src/ttd.ts`)

| Tier   | Time to departure | Scrape interval |
| ------ | ----------------- | --------------- |
| `FAR`  | > 30 days         | 16d ±2d         |
| `MID`  | 7–30 days         | 8d ±1d          |
| `NEAR` | < 7 days          | 24h ±3h         |

### Route Catalog (`src/routes.ts`, `stations.json`)

- Two station sets: T1 (7 major German hubs) and T2 (7 secondary hubs).
- Generates all directed pairs within T1 (42 routes) and between T1↔T2 (98 routes): **140 routes**.

## Parquet Schema

S3 key layout: `prices/year={YYYY}/month={MM}/day={DD}/batch_{epoch}_{random}.parquet`

| Column                | Type        | Description                                                              |
| --------------------- | ----------- | ------------------------------------------------------------------------ |
| `observed_at`         | TIMESTAMP   | When the price was observed                                              |
| `service_class`       | INT32       | 1 = first class, 2 = second class                                        |
| `route_id`            | STRING      | `{originEva}-{destEva}`                                                  |
| `origin_eva`          | STRING      | Origin station EVA number                                                |
| `origin_name`         | STRING      | Origin station name                                                      |
| `dest_eva`            | STRING      | Destination station EVA number                                           |
| `dest_name`           | STRING      | Destination station name                                                 |
| `departure_planned`   | TIMESTAMP   | Scheduled departure                                                      |
| `arrival_planned`     | TIMESTAMP   | Scheduled arrival                                                        |
| `train_type`          | STRING      | First rail leg, e.g. ICE, IC                                             |
| `train_number`        | STRING      | First rail leg                                                           |
| `transfers`           | INT32       | Vehicle legs − 1 (v1 counted footways, so it is about 2× the real count) |
| `duration_minutes`    | INT32       | Total journey duration; 1–3,000 in rows written after the guard          |
| `days_to_departure`   | DOUBLE      | Days between observation and departure                                   |
| `fare_lowest_eur`     | DOUBLE/null | Lowest available fare; null means no fare was offered (v2)               |
| `load_factor`         | STRING/null | db-vendo vocabulary; v1 collapsed `low-to-medium`/`exceptionally-high`   |
| `train_numbers`       | STRING      | Rail legs, `;`-joined (v2)                                               |
| `load_factor_ordinal` | INT32/null  | 1 = low-to-medium … 4 = exceptionally-high (v2)                          |
| `journey_id`          | STRING/null | SHA-1 of the route and ordered itinerary; null for v1 rows (v2)          |
| `schema_version`      | INT32       | 1 for pre-v2 rows, 2 from this change                                    |
| `source_profile`      | STRING      | Vendo profile used, `dbnav` (older rows `dbweb`)                         |
| `query_mode`          | STRING      | `bestprice`                                                              |

Only `fare_lowest_eur`, `load_factor`, `load_factor_ordinal` and `journey_id`
are nullable; every other column is declared REQUIRED.

The DB timetable period is deliberately **not** stored: it is a function of the
departure date, not of the observation or the deploy, and is derived in the
analytics layer (`CASE WHEN departure_planned < TIMESTAMP '2026-12-13' THEN
'2025-12' ELSE '2026-12' END`, boundary updated each December).

Schema v2 appends its columns, and the compactor preserves each row's
`schema_version`, so a file compacted across the deploy contains both v1 and v2
rows. Readers must branch on `schema_version`, not on the file date: v1 rows have
`transfers` at twice the real count, `low` covering both `low-to-medium` and
`exceptionally-high`, and no `journey_id`.

**Schema v2 is one-way for the compactor.** The pre-v2 compactor read
`fare_lowest_eur` through `Number(...)`, which turns a v2 `null` into `0.00`, and
it drops every v2 column. A recompaction merges the existing `daily_*` file
whenever any `batch_*` file is present, so quarantining batches alone is not
enough. Before rolling the scraper stack back, purge or quarantine every file
that can contain v2 rows — `batch_*` **and** `daily_*`, including mixed-schema
daily files — or roll forward instead.

## Build

```bash
cd scraper
npm install            # Install dependencies
npm run build          # Bundle all 3 functions with esbuild to dist/{poller,hydrator,compactor}
npm run typecheck      # TypeScript check
npm run lint           # ESLint check
```

The scraper bundles all three Lambda functions with `--format=esm` (`.mjs`). The AWS SDK packages
(`@aws-sdk/client-dynamodb`, `@aws-sdk/lib-dynamodb`, `@aws-sdk/client-s3`) are externalized since
the Node.js 24 runtime provides them. The poller bundle includes a CJS `require()` shim via banner
because `db-vendo-client`'s transitive dependency tree pulls in CJS-only modules (`qs` →
`object-inspect`) that call `require('util')` at runtime, which is unavailable in pure ESM scope.

## Local Development (Floci)

The pipeline can be run locally using [Floci](https://floci.io/), a local AWS emulator.

```bash
docker compose up -d floci                       # Start local AWS emulator
mise run //infrastructure:deploy-local-scraper   # Build + deploy scraper stack to Floci
mise run //scraper:run-hydrator                  # Seed schedule table (3-day lookahead locally)
mise run //scraper:run-poller                    # Scrape due targets
```

The local stack uses a pinned bucket name (`scraper-data-local`) and a reduced lookahead window
(3 days) for faster iteration.

## Deployment

Deploy the scraper stack to AWS (depends on `//scraper:build`):

```bash
mise run //infrastructure:deploy-scraper
```

The full deployment flow, pause switch and outputs are in [docs/deployment.md](../docs/deployment.md).
The schedule can be paused with `CDK_SCRAPER_PAUSED=1`; the compactor stays enabled.

## Infrastructure (`ScraperStack`)

| Resource          | Details                                                      |
| ----------------- | ------------------------------------------------------------ |
| DynamoDB table    | `ScraperSchedule` — provisioned (5 RCU / 5 WCU), TTL enabled |
| S3 bucket         | Parquet price data, transitions to IA after 90 days          |
| Poller Lambda     | Docker image (x86_64, 384 MB, 300s timeout)                  |
| Hydrator Lambda   | Node.js 24 (ARM64, 128 MB, 15 min timeout)                   |
| Compactor Lambda  | Node.js 24 (ARM64, 1536 MB, 300s timeout)                    |
| EventBridge rules | Poller (15 min), Hydrator (02:00 UTC), Compactor (03:00 UTC) |

## Environment Variables

The canonical list, including the shared DB pacing settings, is in
[Configuration](../docs/configuration.md#scraper). Most values are injected by CDK; only
`AWS_ENDPOINT_URL` and the manual `HYDRATOR_FULL_SEED` switch are normally set for local work.
