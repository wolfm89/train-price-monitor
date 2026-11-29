import { Logger } from '@aws-lambda-powertools/logger';
import { DynamoDBClient } from '@aws-sdk/client-dynamodb';
import { DynamoDBDocumentClient, QueryCommand, UpdateCommand, DeleteCommand } from '@aws-sdk/lib-dynamodb';
import { S3Client, PutObjectCommand } from '@aws-sdk/client-s3';

import { type ScheduleItem, type ParquetRow, type TtdTier } from './types.js';
import { rowsToParquet } from './parquet.js';
import { buildRows } from './rows.js';
import { computeTtdTier, computeNextScrapeAt, dueKey, tierRank, TIER_QUERY_ORDER } from './ttd.js';
import { positiveIntFromEnv } from './env.js';
import { fetchDayJourneys } from './client.js';
import { ROUTE_CATALOG } from './routes.js';
import { DbProxyBusyError, DbThrottledError, takeDbTransportStats } from '../../shared/db-fetch.js';
import runtimeConfig from '../../shared/runtime-config.json' with { type: 'json' };

const logger = new Logger({ serviceName: 'scraper-poller' });

const ddb = DynamoDBDocumentClient.from(new DynamoDBClient({}), {
  marshallOptions: { removeUndefinedValues: true },
});
const s3 = new S3Client(process.env.AWS_ENDPOINT_URL ? { forcePathStyle: true } : {});

const TABLE_NAME = process.env.SCRAPER_TABLE_NAME!;
const BUCKET_NAME = process.env.SCRAPER_BUCKET_NAME!;

/**
 * Max targets per invocation. Each target = 2 API calls (2nd and 1st class).
 *
 * Tunable via env so the cadence/batch trade-off can be adjusted without a code
 * change. DB is reached through the shared transport (and the DB proxy in
 * production, see ../../shared/db-fetch.ts), which spaces requests (~3.5 s
 * apart in this function, see the CDK stack) because sustained traffic gets the
 * Lambda's IP throttled.
 *
 * 20 targets is ~40 calls, about 195 s including pacing and proxy overhead. The
 * TTD intervals need ~1,654 scrapes a day for a 60-day horizon; 20 every 15
 * minutes is ~1,920, so the schedule is met and the backlog drains. Raise it only
 * while the `transport` counters in the "Poller finished" log stay clean.
 */
const scraperConfig = runtimeConfig.scraper;
const BRONZE_PREFIX = runtimeConfig.bronze_prefix;
const BATCH_SIZE = positiveIntFromEnv('SCRAPER_BATCH_SIZE', scraperConfig.batch_size, logger);
/** Abort if elapsed exceeds this many milliseconds. The guard is checked before
 * a target; the current target (two calls staggered by DB_MIN_GAP_MS, each up to
 * two 20 s attempts plus backoff) and the final S3 upload must fit in the
 * remaining time before the Lambda timeout. */
const ABORT_THRESHOLD_MS = scraperConfig.abort_threshold_ms;
/**
 * Extra rows to read per tier when selecting a batch, so a run of expired rows
 * (or a tier that is short of targets) does not leave the batch half empty.
 */
const EXPIRED_SCAN_SLACK = 8;
/** Safety cap on pages read per tier, so a pathological queue cannot spin. */
const MAX_PAGES_PER_TIER = 5;
/**
 * Backoff for a target that failed for a reason other than a 429. Without it the
 * row stays due with its old timestamp and sorts to the head of the ByDue index,
 * so a persistent error would occupy a batch slot on every run. A retry also
 * refreshes the timestamp, which moves the target behind the rest of the queue.
 */
const FAILURE_RETRY_MS = 15 * 60 * 1000;

const routeById = new Map(ROUTE_CATALOG.map((r) => [r.id, r]));

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

/**
 * Write an aggregated Parquet batch file to S3.
 * Key layout: <bronze_prefix>/year=YYYY/month=MM/day=DD/batch_{epoch}_{random}.parquet
 */
async function writeToS3(rows: ParquetRow[], observedAt: Date): Promise<void> {
  const buffer = rowsToParquet(rows);

  const y = observedAt.getUTCFullYear();
  const m = String(observedAt.getUTCMonth() + 1).padStart(2, '0');
  const d = String(observedAt.getUTCDate()).padStart(2, '0');
  const epoch = Math.floor(observedAt.getTime() / 1000);
  const randomSuffix = Math.floor(Math.random() * 1000000).toString(36);
  const key = `${BRONZE_PREFIX}/year=${y}/month=${m}/day=${d}/batch_${epoch}_${randomSuffix}.parquet`;

  await s3.send(
    new PutObjectCommand({
      Bucket: BUCKET_NAME,
      Key: key,
      Body: new Uint8Array(buffer),
      ContentType: 'application/octet-stream',
    })
  );

  logger.info('Parquet written to S3', { key, rows: rows.length });
}

/** A conditional write found the row gone: the poller deleted it as expired. */
function isConditionalCheckFailure(error: unknown): boolean {
  return (error as { name?: string }).name === 'ConditionalCheckFailedException';
}

/**
 * Update the DynamoDB schedule item after a successful scrape.
 */
async function markScraped(item: ScheduleItem, now: Date, newTier: TtdTier): Promise<void> {
  const nextScrapeAt = computeNextScrapeAt(newTier, now, item.departure_date);
  // Rank by the tier the target will be in *when it becomes due*, not the tier it
  // is in now: a MID target scraped eight days before departure becomes due on
  // departure day, where it must sort ahead of MID/FAR work.
  const dueTier = computeTtdTier(item.departure_date, nextScrapeAt);

  await ddb.send(
    new UpdateCommand({
      TableName: TABLE_NAME,
      Key: { pk: item.pk, sk: 'SCHEDULE' },
      // UpdateItem is an upsert. Without this, a row deleted between selection
      // and this write is recreated with only the updated attributes: no
      // departure_date, status or ttl, so it is invisible to ByDue and never
      // expires.
      ConditionExpression: 'attribute_exists(pk)',
      UpdateExpression:
        'SET next_scrape_at = :next, due_key = :due, last_scraped_at = :now, ttd_tier = :tier, scrape_count = if_not_exists(scrape_count, :zero) + :inc',
      ExpressionAttributeValues: {
        ':next': nextScrapeAt.toISOString(),
        ':due': dueKey(dueTier, nextScrapeAt),
        ':now': now.toISOString(),
        ':tier': dueTier,
        ':inc': 1,
        ':zero': 0,
      },
    })
  );
}

/**
 * Reschedule a target for a short retry (used on 429 or transient errors).
 */
async function scheduleRetry(item: ScheduleItem, delayMs: number, now: Date): Promise<void> {
  const retryAt = new Date(now.getTime() + delayMs);
  // Rank by the tier at the retry time, not the stored tier from the last
  // scrape: a target that just crossed into NEAR must not queue behind MID work.
  const retryTier = computeTtdTier(item.departure_date, retryAt);
  await ddb.send(
    new UpdateCommand({
      TableName: TABLE_NAME,
      Key: { pk: item.pk, sk: 'SCHEDULE' },
      // Same upsert hazard as markScraped: a deleted row must not be recreated
      // by a retry.
      ConditionExpression: 'attribute_exists(pk)',
      UpdateExpression: 'SET next_scrape_at = :next, due_key = :due, ttd_tier = :tier',
      ExpressionAttributeValues: {
        ':next': retryAt.toISOString(),
        ':due': dueKey(retryTier, retryAt),
        ':tier': retryTier,
      },
    })
  );
}

/** `scheduleRetry` that never aborts the batch: a DDB failure here is logged. */
async function retryLater(target: ScheduleItem, delayMs: number, now: Date): Promise<void> {
  try {
    await scheduleRetry(target, delayMs, now);
  } catch (err) {
    if (isConditionalCheckFailure(err)) {
      logger.info('Target expired before reschedule', {
        route_id: target.route_id,
        departure_date: target.departure_date,
      });
      return;
    }
    logger.error('Failed to reschedule target', {
      route_id: target.route_id,
      departure_date: target.departure_date,
      err: String(err),
    });
  }
}

/**
 * Picks the targets for this run, nearest departure first.
 *
 * The `ByDue` index is read once per tier in priority order (NEAR, then MID,
 * then FAR) and each read is a plain due-time range query inside that tier, so a
 * capacity shortfall is paid by the far end of the horizon — the departures a
 * user is about to book are served first. The previous index ordered by
 * `next_scrape_at` alone, which served whatever had been starved longest: with a
 * backlog that meant 4-week-out departures jumping ahead of next week's.
 *
 * Targets whose departure day has passed are deleted rather than scraped: DB
 * returns no prices for them, so they only consume budget. Their TTL would remove
 * them two days later anyway.
 */
async function selectDueTargets(
  now: Date,
  today: string
): Promise<{ targets: ScheduleItem[]; expired: number; backlog: boolean }> {
  const targets: ScheduleItem[] = [];
  let expired = 0;
  // True when the due queue is deeper than one batch: either a tier returned a
  // full page (more rows may follow) or the batch filled before the queue was
  // exhausted. That is the scheduler's saturation signal.
  let backlog = false;

  for (const tier of TIER_QUERY_ORDER) {
    if (targets.length >= BATCH_SIZE) {
      // Batch full before the lower-priority tiers were read: they may hold more.
      backlog = true;
      break;
    }

    // Over-read a little: expired rows are dropped, and a tier may be short.
    const limit = BATCH_SIZE - targets.length + EXPIRED_SCAN_SLACK;
    let cursor: Record<string, unknown> | undefined;
    let pages = 0;

    do {
      const page = await ddb.send(
        new QueryCommand({
          TableName: TABLE_NAME,
          IndexName: 'ByDue',
          KeyConditionExpression: '#status = :pending AND due_key BETWEEN :floor AND :ceiling',
          ExpressionAttributeNames: { '#status': 'status' },
          ExpressionAttributeValues: {
            ':pending': 'PENDING',
            ':floor': `${tierRank(tier)}#`,
            ':ceiling': dueKey(tier, now),
          },
          Limit: limit,
          ExclusiveStartKey: cursor as Record<string, never> | undefined,
        })
      );

      for (const item of (page.Items ?? []) as ScheduleItem[]) {
        if (item.departure_date < today) {
          await ddb.send(new DeleteCommand({ TableName: TABLE_NAME, Key: { pk: item.pk, sk: 'SCHEDULE' } }));
          expired++;
          continue;
        }
        if (targets.length < BATCH_SIZE) targets.push(item);
      }

      cursor = page.LastEvaluatedKey as Record<string, unknown> | undefined;
      pages++;
      // Expired rows can consume a whole page, so keep reading this tier until the
      // batch is full or the tier is exhausted (the cursor is the only reliable
      // signal for the latter).
      if (cursor) backlog = true;
    } while (cursor && targets.length < BATCH_SIZE && pages < MAX_PAGES_PER_TIER);
  }

  return { targets, expired, backlog };
}

// ---------------------------------------------------------------------------
// Lambda handler
// ---------------------------------------------------------------------------

export const handler = async (): Promise<void> => {
  const start = Date.now();
  let hadTargets = false;
  let runError: unknown;
  try {
    hadTargets = await pollerHandlerInner(start);
  } catch (error) {
    runError = error;
  } finally {
    // Drain once per invocation. Empty runs deliberately use a different message
    // so the PollerDirectOk metric gets no zero datapoint and PollerNoPrices
    // cannot fire just because nothing was due.
    const transport = takeDbTransportStats();
    if (runError) {
      logger.error('Poller failed', {
        elapsedMs: Date.now() - start,
        transport,
        error: runError instanceof Error ? runError.message : String(runError),
      });
    } else if (hadTargets) {
      logger.info('Poller finished', { elapsedMs: Date.now() - start, transport });
    } else {
      logger.info('Poller finished without targets', { elapsedMs: Date.now() - start, transport });
    }
  }
  if (runError) {
    throw runError;
  }
};

async function pollerHandlerInner(start: number): Promise<boolean> {
  const now = new Date(start);
  const today = now.toISOString().slice(0, 10);

  const { targets, expired, backlog } = await selectDueTargets(now, today);
  // `backlog` is logged as a number so a CloudWatch metric filter can extract it.
  logger.info('Poller started', { targets: targets.length, expiredRemoved: expired, backlog: backlog ? 1 : 0 });

  if (targets.length === 0) {
    return false;
  }

  const allBatchRows: ParquetRow[] = [];
  const scrapedTargets: Array<{ target: ScheduleItem; newTier: TtdTier }> = [];

  for (const target of targets) {
    // Abort if we're approaching the Lambda timeout
    if (Date.now() - start > ABORT_THRESHOLD_MS) {
      logger.warn('Approaching timeout, aborting batch');
      break;
    }

    const route = routeById.get(target.route_id);
    if (!route) {
      // The catalog no longer contains this route, so the row can never be
      // scraped. Delete it instead of leaving it at the head of the due queue.
      logger.warn('Unknown route_id, deleting schedule row', {
        route_id: target.route_id,
        departure_date: target.departure_date,
      });
      try {
        await ddb.send(new DeleteCommand({ TableName: TABLE_NAME, Key: { pk: target.pk, sk: 'SCHEDULE' } }));
      } catch (err) {
        logger.error('Failed to delete unknown route row', { route_id: target.route_id, err: String(err) });
      }
      continue;
    }

    const departureDate = new Date(`${target.departure_date}T12:00:00Z`);
    const observedAt = now;

    try {
      // Two API calls: 2nd class and 1st class. allSettled (not all) so a fast
      // 429 does not hide a DbThrottledError from the other class.
      const results = await Promise.allSettled([
        fetchDayJourneys(route.originEva, route.destEva, departureDate, false),
        fetchDayJourneys(route.originEva, route.destEva, departureDate, true),
      ]);

      if (results[0].status === 'rejected' || results[1].status === 'rejected') {
        const failures = results.filter((result) => result.status === 'rejected');
        const blocked = failures
          .map((failure) => failure.reason)
          .find((reason) => reason instanceof DbThrottledError || reason instanceof DbProxyBusyError);
        if (blocked) throw blocked;

        // A transient failure in one class must not discard the other class's
        // rows. Keep them and retry the whole target shortly.
        const partialRows: ParquetRow[] = [];
        if (results[0].status === 'fulfilled') {
          partialRows.push(
            ...buildRows(
              results[0].value,
              2,
              route.id,
              route.originEva,
              route.originName,
              route.destEva,
              route.destName,
              observedAt
            )
          );
        }
        if (results[1].status === 'fulfilled') {
          partialRows.push(
            ...buildRows(
              results[1].value,
              1,
              route.id,
              route.originEva,
              route.originName,
              route.destEva,
              route.destName,
              observedAt
            )
          );
        }
        if (partialRows.length > 0) allBatchRows.push(...partialRows);
        logger.warn('One class failed, preserving the other and retrying target later', {
          route_id: target.route_id,
          departure_date: target.departure_date,
          classesFailed: failures.length,
        });
        await retryLater(target, 5 * 60 * 1000, observedAt);
        continue;
      }

      const journeys2nd = results[0].value;
      const journeys1st = results[1].value;
      const rows2nd = buildRows(
        journeys2nd,
        2,
        route.id,
        route.originEva,
        route.originName,
        route.destEva,
        route.destName,
        observedAt
      );
      const rows1st = buildRows(
        journeys1st,
        1,
        route.id,
        route.originEva,
        route.originName,
        route.destEva,
        route.destName,
        observedAt
      );
      const allRows = [...rows2nd, ...rows1st];
      const pricedRows = allRows.filter((row) => row.fare_lowest_eur !== null).length;
      const unpricedRows = allRows.length - pricedRows;
      // Includes malformed itineraries, bus-only journeys and departures that
      // have already left; the row count alone hides why a journey vanished.
      const skipped2nd = journeys2nd.length - rows2nd.length;
      const skipped1st = journeys1st.length - rows1st.length;

      if (allRows.length === 0) {
        logger.warn('No journeys returned', { route_id: target.route_id, departure_date: target.departure_date });
      } else {
        allBatchRows.push(...allRows);
        if (pricedRows === 0) {
          // A day where DB returned connections but no fare at all: the pricing
          // backend may be degraded. Distinct from "no journeys".
          logger.warn('No priced journeys in target', {
            route_id: target.route_id,
            departure_date: target.departure_date,
            rows: allRows.length,
          });
        }
      }

      // The NoPrices alarm measures priced targets, not successful HTTP calls:
      // log the priced count for every target, including zero.
      logger.info('Prices produced', {
        route_id: target.route_id,
        departure_date: target.departure_date,
        rows: allRows.length,
        pricedRows,
      });

      // Reschedule only after the batch is safely in S3 (see below), so a crash
      // between the two does not mark a target scraped whose rows were lost.
      const newTier = computeTtdTier(target.departure_date, observedAt);
      if (allRows.length === 0 && newTier === 'NEAR') {
        // A near departure with no result at all is usually a degraded edge,
        // not a real empty day. Do not advance it by the full TTD interval.
        logger.warn('No journeys returned for a near target, retrying later', {
          route_id: target.route_id,
          departure_date: target.departure_date,
        });
        await retryLater(target, FAILURE_RETRY_MS, observedAt);
        continue;
      }
      scrapedTargets.push({ target, newTier });

      logger.info('Target scraped', {
        route_id: target.route_id,
        departure_date: target.departure_date,
        journeys2nd: journeys2nd.length,
        journeys1st: journeys1st.length,
        rows2nd: rows2nd.length,
        rows1st: rows1st.length,
        skipped2nd,
        skipped1st,
        pricedRows,
        unpricedRows,
        newTier,
      });
    } catch (err) {
      if (err instanceof DbProxyBusyError) {
        // Our own concurrency reservation, not a DB block: keep the batch and
        // retry this target shortly.
        logger.warn('DB proxy busy, retrying target later', { route_id: target.route_id });
        await retryLater(target, 5 * 60 * 1000, observedAt);
        continue;
      }
      if (err instanceof DbThrottledError) {
        // DB is throttling this environment. Every further request would only
        // extend the throttle, so stop here: the untouched targets keep their
        // next_scrape_at and are picked up by the next invocation.
        logger.warn('DB is throttling this environment, ending the batch early', { route_id: target.route_id });
        break;
      }

      const msg = String(err);
      if (msg.includes('429') || msg.toLowerCase().includes('too many requests')) {
        logger.warn('Rate limited by Vendo API', { route_id: target.route_id });
        await retryLater(target, 5 * 60 * 1000, observedAt); // retry in 5 min
      } else {
        logger.error('Failed to scrape target', {
          route_id: target.route_id,
          departure_date: target.departure_date,
          err: msg,
        });
        // Move the failure behind the rest of the due queue: leaving
        // next_scrape_at unchanged would pin a persistent failure to the head of
        // ByDue and cost a batch slot on every run. 15 minutes keeps a transient
        // failure inside the final scrape window.
        await retryLater(target, FAILURE_RETRY_MS, observedAt);
      }
      continue;
    }
  }

  if (allBatchRows.length > 0) {
    await writeToS3(allBatchRows, now);
  }

  // Mark only after the Parquet file is in S3. If a mark fails, the target is
  // scraped again next run (a duplicate observation at a new time), which is
  // cheaper than losing the rows it produced.
  for (const { target, newTier } of scrapedTargets) {
    try {
      await markScraped(target, now, newTier);
    } catch (err) {
      if (isConditionalCheckFailure(err)) {
        logger.info('Target expired before schedule update', {
          route_id: target.route_id,
          departure_date: target.departure_date,
        });
        continue;
      }
      logger.error('Failed to update schedule after upload', {
        route_id: target.route_id,
        departure_date: target.departure_date,
        err: String(err),
      });
    }
  }
  return true;
}
