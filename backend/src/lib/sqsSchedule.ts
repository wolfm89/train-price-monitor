import { Kind, parse } from 'graphql';

/**
 * Hourly stateless EventBridge-scheduled mutation delivered through SQS.
 * Because the next hourly tick supersedes a failed run, this message retries
 * normally on earlier attempts and is acknowledged on the final SQS attempt
 * instead of wedging the 14-day DLQ alarm (persistent multi-hour outages still
 * alert via `TPM-App-RefresherErrors`).
 *
 * Daily GDPR cleanup (`deleteUnconfirmedSignups`) and user-facing messages
 * (`sendEmailNotification`) are intentionally NOT in this set so genuine
 * Cognito or SES failures still route to the 14-day DLQ.
 */
const DISPOSABLE_SCHEDULED_MUTATIONS = new Set<string>(['updateJourneyMonitors']);

/**
 * Returns true only when `query` parses cleanly as a single GraphQL mutation
 * whose root selections are all disposable scheduled mutations.
 */
export function isDisposableScheduledMutation(query: string): boolean {
  try {
    const doc = parse(query);
    if (doc.definitions.length !== 1) return false;
    const def = doc.definitions[0];
    if (def.kind !== Kind.OPERATION_DEFINITION || def.operation !== 'mutation') return false;
    const selections = def.selectionSet.selections;
    if (selections.length === 0) return false;
    return selections.every(
      (selection) => selection.kind === Kind.FIELD && DISPOSABLE_SCHEDULED_MUTATIONS.has(selection.name.value)
    );
  } catch {
    return false;
  }
}

export function parsePositiveInt(raw: string | undefined, fallback: number): number {
  if (raw === undefined || raw.trim() === '') return fallback;
  const parsed = Number(raw);
  return Number.isInteger(parsed) && parsed >= 1 ? parsed : fallback;
}

export function shouldDropExhaustedScheduledMessage(
  query: string,
  hasExplicitQuery: boolean,
  approximateReceiveCount: string | undefined,
  maxReceiveCount: number,
  recordCount = 1
): boolean {
  // Never acknowledge a multi-record batch where trailing records could be emails.
  if (recordCount !== 1) return false;
  if (!hasExplicitQuery) return false;
  if (!isDisposableScheduledMutation(query)) return false;
  // Require a valid positive receive count so missing metadata never drops a message.
  const receiveCount = parsePositiveInt(approximateReceiveCount, 0);
  return receiveCount >= Math.max(1, maxReceiveCount);
}
