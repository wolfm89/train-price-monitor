import assert from 'node:assert/strict';

import { isDisposableScheduledMutation, parsePositiveInt, shouldDropExhaustedScheduledMessage } from './sqsSchedule';

function run(): void {
  // Only hourly stateless `updateJourneyMonitors` is disposable.
  assert.equal(isDisposableScheduledMutation('mutation { updateJourneyMonitors }'), true);
  // Daily Cognito GDPR cleanup must still route to the DLQ on failure.
  assert.equal(isDisposableScheduledMutation('mutation { deleteUnconfirmedSignups }'), false);
  // User notification emails must never be classified as disposable.
  assert.equal(
    isDisposableScheduledMutation(
      'mutation ($userId: ID!, $notificationId: ID!) { sendEmailNotification(userId: $userId, notificationId: $notificationId) { id } }'
    ),
    false
  );
  // Mixed mutations, aliased spoofs, fragments, multi-op docs, queries, and invalid syntax return false.
  assert.equal(
    isDisposableScheduledMutation(
      'mutation { updateJourneyMonitors sendEmailNotification(userId: "u", notificationId: "n") { id } }'
    ),
    false
  );
  assert.equal(
    isDisposableScheduledMutation(
      'mutation { updateJourneyMonitors: sendEmailNotification(userId: "u", notificationId: "n") { id } }'
    ),
    false
  );
  assert.equal(isDisposableScheduledMutation('mutation { ... on Mutation { updateJourneyMonitors } }'), false);
  assert.equal(
    isDisposableScheduledMutation('mutation A { updateJourneyMonitors } mutation B { updateJourneyMonitors }'),
    false
  );
  assert.equal(isDisposableScheduledMutation('query { updateJourneyMonitors }'), false);
  assert.equal(isDisposableScheduledMutation('not graphql'), false);

  // Positive-int parser defaults safely on missing/invalid input.
  assert.equal(parsePositiveInt(undefined, 3), 3);
  assert.equal(parsePositiveInt('', 3), 3);
  assert.equal(parsePositiveInt('0', 3), 3);
  assert.equal(parsePositiveInt('3s', 3), 3);
  assert.equal(parsePositiveInt('3', 1), 3);

  // Hourly refresh retries on attempts 1 & 2, drops on final attempt 3.
  const cronQuery = 'mutation { updateJourneyMonitors }';
  assert.equal(shouldDropExhaustedScheduledMessage(cronQuery, true, '1', 3), false);
  assert.equal(shouldDropExhaustedScheduledMessage(cronQuery, true, '2', 3), false);
  assert.equal(shouldDropExhaustedScheduledMessage(cronQuery, true, '3', 3), true);
  assert.equal(shouldDropExhaustedScheduledMessage(cronQuery, true, '4', 3), true);

  // Missing/invalid receive count, implicit query, or multi-record batch never drops.
  assert.equal(shouldDropExhaustedScheduledMessage(cronQuery, true, undefined, 1), false);
  assert.equal(shouldDropExhaustedScheduledMessage(cronQuery, true, 'bad', 1), false);
  assert.equal(shouldDropExhaustedScheduledMessage(cronQuery, false, '3', 3), false);
  assert.equal(shouldDropExhaustedScheduledMessage(cronQuery, true, '3', 3, 2), false);

  // Daily cleanup and user emails must NEVER be dropped, even on final attempt.
  assert.equal(shouldDropExhaustedScheduledMessage('mutation { deleteUnconfirmedSignups }', true, '3', 3), false);
  const emailQuery =
    'mutation ($userId: ID!, $notificationId: ID!) { sendEmailNotification(userId: $userId, notificationId: $notificationId) { id } }';
  assert.equal(shouldDropExhaustedScheduledMessage(emailQuery, true, '1', 3), false);
  assert.equal(shouldDropExhaustedScheduledMessage(emailQuery, true, '3', 3), false);
  assert.equal(shouldDropExhaustedScheduledMessage(emailQuery, true, '10', 3), false);
}

run();
