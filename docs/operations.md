# Operations

Operational alerts, dashboards, budget and runbooks. The application is designed to stay inside the
AWS free tier: ten CloudWatch alarms, ten custom metrics, two dashboards and a **$1.00 USD** monthly
budget.

## Alert path

1. CloudWatch alarms, AWS Budgets, the analytics `onFailure` destination and quality warnings publish
   to `TrainPriceMonitorAlerts`.
2. The `PushoverForwarder` Lambda reads two SSM SecureStrings and sends a Pushover notification.
3. Alarm state changes and build failures use high priority with the siren; recovery, quality
   warnings and budget alerts use normal priority.

The forwarder is the only Pushover adapter. SNS cannot deliver to Pushover directly because it needs
an HTTPS subscription that answers `SubscriptionConfirmation`.

## Alarms

| Alarm                             | What it means                                                                                                                     |
| --------------------------------- | --------------------------------------------------------------------------------------------------------------------------------- |
| `TPM-Scraper-PollerNotRunning`    | No poller invocation for 45 minutes; missing data is treated as breaching.                                                        |
| `TPM-Scraper-PollerErrors`        | The poller Lambda is failing.                                                                                                     |
| `TPM-Scraper-PollerThrottledByDb` | The poller DB circuit breaker opened in three consecutive 15-minute periods; DB egress was exhausted and batches stopped early.   |
| `TPM-Scraper-PollerNoPrices`      | No target logged prices for 45 minutes; a batch that aborts before its first priced target emits no datapoint and can stay green. |
| `TPM-Scraper-PollerBatchAborted`  | A run hit the 240 s abort; the log line, not a raw duration threshold.                                                            |
| `TPM-Scraper-HydratorErrors`      | The nightly hydrator failed: no new scrape targets are being seeded.                                                              |
| `TPM-App-SearchErrors`            | GraphQL search errors in the API.                                                                                                 |
| `TPM-App-RefresherErrors`         | The hourly/daily SQS worker failed in two consecutive hourly periods.                                                             |
| `TPM-App-SearchThrottled`         | The GraphQL Lambda is being throttled (account concurrency limit reached).                                                        |
| `TPM-App-RefresherDLQ`            | A queued worker task (e.g. notification email) reached the DLQ. Investigate, then purge.                                          |

Ten alarms: the hydrator-errors alarm covers the nightly seed. Region failovers are shown on the
`TrainPriceMonitor-App` dashboard (`TransportRegionRotations`, combining API, refresher and poller
rotations) but are not alarmed: failing over is expected behavior.

Do not add an eleventh alarm or custom metric without accepting the cost. Do not use metric math,
Metrics Insights or anomaly-detection bands in alarms; they are billed differently from the free
alarm metrics.

## Dashboards

- `TrainPriceMonitor-Scraper`: run duration vs the 240 s abort, scrapes per run, failed target
  scrapes, pipeline errors, DB breaker opens, price rows written, S3 storage and the last failed
  scrapes. The breaker graph is the total (`breakerOpened`); mixed opens count in that total and
  can page, while the non-confirmed subset (`breakerMixed`) is log-only because the project has no
  eleventh metric.
- `TrainPriceMonitor-App`: API p50/p90/p99 and integration latency, requests, GraphQL errors, 4xx/5xx,
  refresher duration and errors, Lambda throttles, DLQ depth/age, `TransportRegionRotations` (API,
  refresher and poller combined), SES sends/deliveries/bounces/complaints and a diagnostics table
  for both log groups.

Both dashboards follow Google's Four Golden Signals: one row each for latency, traffic, errors and
saturation, plus alarm state. The app dashboard uses p50 < 200 ms as the interactive SLO, p99 < 8 s
as the search budget and 120 s as the refresher timeout; its error rate is
`(5xx + GraphQL errors) / invocations`, and 4xx counts as expired-token noise.

The SQS queue is not shown; one message per hour is consumed in under a second.

## Budget

`TrainPriceMonitor-Monthly` is **$1.00 USD/month** with ACTUAL 50% and FORECASTED 100%
notifications. AWS Budgets are USD-only, so $1.00 is the conservative €1 guardrail. The manual
`Zero-Spend Budget` is an email backstop until a real Budgets notification is observed; keep it until
then.

## Pause and resume

- **Scraper:** set `CDK_SCRAPER_PAUSED=1` and redeploy. Poller and hydrator stop; the compactor stays
  on. This survives deploys.
- **Analytics:** set `CDK_ANALYTICS_PAUSED=1` and redeploy. The schedule remains deployed but
  disabled. CI defaults to paused when the variable is unset; set `0` after first-run checks.
- **Budget/alerts:** do not disable the alert topic to silence a noisy alarm; fix the cause or tune
  the alarm.

## Runbooks

### DB throttling or `403 OPS_BLOCKED`

1. Check the poller transport counters (`directThrottled`, `directFailed`, `blocks`,
   `breakerOpened`, `breakerMixed`, `regionRotations`, `profileRotations`) and the `DbProxyStack`
   log group in both regions. `blocks` counts 403/452 edge refusals and proxy-reported throttles; a
   429 is a rate limit and is retried with backoff. The proxy writes one `DB proxy request completed`
   line per invocation with status, duration, resolved budgets, profile, rotation count and timeout
   state; use it to separate refusals from slow/timeout responses. `timedOut` covers the direct
   timeout/budget error; a breaker-converted timeout shows `errorType=DbThrottledError` instead.
2. Read `breakerMixed` before changing fingerprints. For a run with `breakerOpened>0`,
   `breakerMixed=0` means every region returned a fresh 403/452: check both proxy logs and the
   current `tlsProfile`. `breakerMixed>0` means at least one cause was a timeout, 5xx, 429,
   proxy-side breaker or cooling region: check `durationMs` on `DB proxy request completed` and
   Lambda concurrency first; do not assume the TLS profiles are refused.
3. When the breaker opens (all regions refused, cooling, or repeated mixed failures), the poller
   ends the batch; untouched targets are retried by the next run. Do not raise
   `SCRAPER_BATCH_SIZE`. Single-region blocks that fail over cleanly show up in
   `TransportRegionRotations` on `TrainPriceMonitor-App`; `TPM-Scraper-PollerThrottledByDb` fires
   only when `breakerOpened` is non-zero in three consecutive 15-minute periods, so the page can lag
   the first failure by up to about 45 minutes.
4. DB can refuse a fingerprint that worked earlier: on 2026-11-27 `tls12` returned `452 OPS_BLOCKED`
   while `chrome` and `legacy` returned 200 from the same IP. The `tlsProfile` field in the poller's
   transport counters shows the current winner. If every fingerprint is refused, update
   `CDK_DB_TLS_PROFILES`; do not pin a single profile.
5. If a proxy region is blocked, the transport skips it for `DB_REGION_COOLDOWN_MS` and then retries
   automatically. To change the set, set `CDK_DB_PROXY_REGIONS` and deploy. Removing a region from
   the list leaves its whole stack deployed; delete it explicitly (its log group is retained).
6. On 2026-11-25 a proxied 25-target batch took 255.7 s against the then-current 250 s guard. The
   poller now uses 20 targets, 3.5 s spacing and the 240 s guard. If the DB breaker opens
   repeatedly, reduce calls/day rather than the gap.

Proxy telemetry query:

```sql
fields @timestamp, status, durationMs, requestTimeoutMs, totalBudgetMs, usedProfile, rotationCount,
       timedOut, errorType, endpointPath
| filter message = "DB proxy request completed"
| sort @timestamp desc
| limit 20
```

For the 2xx-only latency tail used by the timeout-budget gates:

```sql
fields @timestamp, durationMs, endpointPath, usedProfile
| filter message = "DB proxy request completed" and status >= 200 and status < 300
| stats count() as requests, pct(durationMs, 99) as p99, pct(durationMs, 99.9) as p99_9,
        max(durationMs) as max by bin(1h)
```

### Poller not running / no prices

1. Confirm the poller schedule is enabled (`CDK_SCRAPER_PAUSED` not `1`) and the Lambda has recent
   invocations.
2. Check the poller logs for `DbThrottledError`, TLS profile rotations and batch aborts.
3. Check the schedule table backlog: healthy runs drain 20 targets every 15 minutes; the `ByDue`
   index serves NEAR first.
4. If the backlog is deep, do not raise the batch size blindly; DB pacing is the constraint.
5. `TPM-Scraper-PollerNoPrices` only sees `Prices produced` lines. A batch that stops before its
   first target is priced emits none, so the alarm has no datapoint; a batch that stops later can
   still log prices for earlier targets. Do not use it as an aborted-batch backstop: use
   `breakerOpened`/`breakerMixed` and the failed-target graph, and confirm whether any
   `Prices produced` lines exist.

### SearchThrottled

1. Check Lambda `ConcurrentExecutions` and account concurrency limits. The API and refresher share
   the account's concurrency pool; a traffic spike or a stuck refresher can starve the API.
2. Reduce traffic, stop the refresher temporarily, or request a quota increase. The backend does not
   use reserved concurrency, but each DB proxy reserves 6; a proxy concurrency rejection surfaces as
   a search error, and the transport tries the next region.

### Refresher errors or DLQ

1. Hourly `updateJourneyMonitors` ticks run at `:05` UTC, retry up to `SQS_MAX_RECEIVE_COUNT` (3)
   times (`240 s` visibility timeout, keeping all retries inside one UTC clock hour), and drop on
   the final attempt so the next hourly tick supersedes them. Persistent multi-hour outages alert
   via `TPM-App-RefresherErrors` (aligned to UTC clock hours via `WallClockWindow`, auto-clearing on
   recovery). Messages in `TPM-App-RefresherDLQ` are therefore failed user tasks
   (`sendEmailNotification`), daily Cognito cleanup (`deleteUnconfirmedSignups`), or malformed
   messages.
2. Inspect the DLQ message and the refresher logs; common causes are a notification/SES failure, a
   missing journey, or expired DB access across all proxy regions.
3. Fix the cause, redrive if appropriate, and purge old messages after investigating. The DLQ
   retains messages for 14 days.

### Analytics build failure

1. The `onFailure` destination publishes one `silver_build_failed` event after every retry fails.
2. Check the analytics log group for the build id, stage and error type; the pointer is unchanged.
   A missing-object error can mean a compactor run deleted a listed `batch_*` file; wait for
   compaction to finish and rerun without overlapping it.
3. `too many quarantined rows` means the cumulative count over permanent bronze exceeded 100.
   Rerunning cannot clear it: inspect the rows and repair them, or raise `MAX_QUARANTINE_ROWS` in a
   reviewed change and redeploy. Deploy the scraper guard before the analytics image so new rows do
   not consume the remaining budget. `no rows left after quarantine` means the corpus contained
   only quarantined rows.
4. Re-run the weekly build with `aws lambda invoke --invocation-type Event`, or temporarily edit the
   schedule to fire once.
5. A failed report query blocks publish by design; a failed report write after publish is logged and
   does not roll back the build.

### Quality warning

1. The report is at `silver/quality/<build_id>.json`; `_latest.json` names the newest.
2. Check coverage, rows, null rates and freshness; the weekly warning is diagnostic, not a data
   corruption gate.
3. Tune thresholds only with evidence from several weekly reports; the current baseline is in
   [analytics/README.md](../analytics/README.md).

### S3 storage class

The scraper bucket uses **S3 Standard** with no lifecycle transition; the weekly silver build
re-reads all bronze, so colder tiers cost more in retrieval than they save on storage. Copy
Standard-IA objects back to Standard in place:

1. Preview: `AWS_PROFILE=<profile> scripts/move-scraper-ia-to-standard.sh`
2. Apply: `AWS_PROFILE=<profile> scripts/move-scraper-ia-to-standard.sh --apply`

The script requires AWS CLI v2, `jq` and `s3:ListBucket`/`s3:GetObject`/`s3:PutObject` on the
bucket, refuses `--apply` while a lifecycle transition exists, and exits non-zero if any Standard-IA
objects remain. Confirm `Remaining Standard-IA objects: 0`; the dashboard's Standard-IA storage
drops to zero within a day.

### SES bounces or complaints

1. Check the SES metrics and the notification block on the app dashboard.
2. Bounces/complaints are account-level; the sandbox workaround is controlled by
   `CDK_SES_PRODUCTION_ACCESS`.
3. Do not send to unverified addresses in sandbox mode.

## First-run checks

- After the first deploy, confirm the Lambda environment, the `tpm-silver-weekly` schedule and the
  alert topic as described in [deployment.md](deployment.md#post-deploy-verification).
- After the first weekly silver run, inspect `silver/_latest.json`,
  `silver/builds/<id>/_manifest.json` and `silver/quality/_latest.json`.
- The first build after the quarantine change should report `quarantined_rows=2`, the rows from the
  2026-11-29 failure; a higher count means the predicate caught a new class.
- Confirm the healthy baseline is `status: ok` and no quality warning was sent.
- Keep the manual `Zero-Spend Budget` until a real Budgets notification arrives.

## Retention

- DynamoDB: journey TTL after expiry + 7 days; notifications 90 days, but not before journey expiry
  - 7 days; unconfirmed sign-ups 7 days. See [privacy.md](privacy.md#retention).
- SQS: 4 days; DLQ 14 days.
- Logs: 14 days. Older `/aws/lambda/InfrastructureStack-Backend*` groups predate the CDK-managed
  groups; delete them or give them a retention.
- Silver builds: newest two; quality reports: kept indefinitely.
- Bronze Parquet: intended as the permanent historical record.

See [privacy.md](privacy.md) for the data-protection rules and [architecture.md](architecture.md) for
the pipeline shape.
