import assert from 'node:assert/strict';
import { test } from 'node:test';
import { gzipSync } from 'node:zlib';
import {
  DEFAULT_PROFILE_ORDER,
  DbProxyBusyError,
  DbThrottledError,
  TLS_PROFILE_NAMES,
  decodeProxyBody,
  fetch as dbFetch,
  isProxyBusyError,
  isProxyThrottleError,
  isThrottled,
  proxyInvokeTimeout,
  resetDbTransportForTest,
  setDbTransportDeadline,
  setLambdaSdkForTest,
  takeDbTransportStats,
} from '../../shared/db-fetch.js';

test('decodes gzip and plain proxy bodies', () => {
  const text = '{"intervalle":[]}';
  const gzipped = gzipSync(Buffer.from(text, 'utf8')).toString('base64');
  assert.equal(decodeProxyBody('gzip', gzipped).toString('utf8'), text);
  assert.equal(decodeProxyBody(undefined, text).toString('utf8'), text);
});

test('classifies proxy throttle errors', () => {
  assert.equal(isProxyThrottleError('DB is throttling this environment (circuit breaker open)'), true);
  assert.equal(isProxyThrottleError('452 OPS_BLOCKED'), true);
  assert.equal(isProxyThrottleError('breaker open'), true);
  assert.equal(isProxyThrottleError('DB proxy failed: Unhandled'), false);
  assert.equal(isProxyThrottleError('connect ECONNREFUSED 10.0.0.1:443'), false);
});

test('classifies proxy concurrency rejections', () => {
  assert.equal(isProxyBusyError({ name: 'TooManyRequestsException' }), true);
  assert.equal(isProxyBusyError({ name: 'ResourceConflictException' }), false);
  assert.equal(isProxyBusyError(new Error('TooManyRequestsException')), false);
  assert.equal(isProxyBusyError({ name: 'AccessDeniedException' }), false);
});

test('bounds the proxy invoke by the request timeout and remaining budget', () => {
  const now = 1_000_000;
  assert.equal(proxyInvokeTimeout(now + 20_000, now, 8_000), 8_000);
  assert.equal(proxyInvokeTimeout(now + 3_000, now, 8_000), 3_000);
  assert.equal(proxyInvokeTimeout(now - 1, now, 8_000), 1);
});

test('classifies throttling DB statuses', () => {
  assert.equal(isThrottled(429, ''), true);
  assert.equal(isThrottled(403, '{"code":"OPS_BLOCKED"}'), true);
  assert.equal(isThrottled(403, '<html><title>Access Denied</title></html>'), true);
  assert.equal(isThrottled(403, ''), true);
  assert.equal(isThrottled(452, '{"code":"OPS_BLOCKED"}'), true);
  assert.equal(isThrottled(452, '{"error":"changed body"}'), true);
  assert.equal(isThrottled(400, '{"error":"bad request"}'), false);
  assert.equal(isThrottled(404, '{"error":"not found"}'), false);
  assert.equal(isThrottled(500, ''), false);
});

test('all default TLS profile names match TLS_PROFILES 1:1, are unique, and match the proxy hint regex', () => {
  const names = DEFAULT_PROFILE_ORDER.split(',');
  assert.equal(new Set(names).size, names.length);
  assert.deepEqual([...names].sort(), [...TLS_PROFILE_NAMES].sort());
  assert.ok(names.length >= 10);
  for (const name of names) {
    assert.match(name, /^[a-z0-9]{3,12}$/);
  }
});

const PROXY_US = 'arn:aws:lambda:us-east-1:111111111111:function:proxy-us';
const PROXY_EU = 'arn:aws:lambda:eu-central-1:111111111111:function:proxy-eu';

type MockProxyResult =
  { status: number; body: string; usedProfile?: string } | { functionError: string; errorMessage: string };

async function withMockProxy(
  envOverrides: Record<string, string>,
  handler: (arn: string) => Promise<MockProxyResult> | Promise<never>,
  run: () => Promise<void>
): Promise<void> {
  const savedEnv = new Map<string, string | undefined>();
  const defaults: Record<string, string> = {
    DB_PROXY_FUNCTIONS: `${PROXY_US},${PROXY_EU}`,
    DB_MIN_GAP_MS: '0',
    DB_RETRY_BACKOFF_MS: '10',
    DB_BREAKER_COOLDOWN_MS: '1',
    DB_REGION_COOLDOWN_MS: '60000',
    DB_TOTAL_BUDGET_MS: '5000',
    ...envOverrides,
  };
  for (const [key, value] of Object.entries(defaults)) {
    savedEnv.set(key, process.env[key]);
    process.env[key] = value;
  }
  class FakeInvokeCommand {
    constructor(readonly input: { FunctionName: string; Payload: Buffer }) {}
  }
  class FakeLambdaClient {
    async send(command: FakeInvokeCommand): Promise<{ Payload: Buffer; FunctionError?: string }> {
      const res = await handler(command.input.FunctionName);
      if ('functionError' in res) {
        return {
          FunctionError: res.functionError,
          Payload: Buffer.from(JSON.stringify({ errorMessage: res.errorMessage })),
        };
      }
      return {
        Payload: Buffer.from(
          JSON.stringify({
            status: res.status,
            statusText: String(res.status),
            contentType: 'application/json',
            body: res.body,
            usedProfile: res.usedProfile ?? 'chrome',
          })
        ),
      };
    }
  }
  resetDbTransportForTest();
  setLambdaSdkForTest({
    LambdaClient: FakeLambdaClient,
    InvokeCommand: FakeInvokeCommand,
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
  } as any);

  try {
    await run();
  } finally {
    setLambdaSdkForTest(null);
    setDbTransportDeadline(null);
    for (const [key, value] of savedEnv.entries()) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
    resetDbTransportForTest();
  }
}

test('proxyFetch fails over to the second region on plain 403 without opening the breaker', async () => {
  const called: string[] = [];
  await withMockProxy(
    {},
    async (arn) => {
      called.push(arn);
      if (arn === PROXY_US) return { status: 403, body: '<html>Access Denied</html>' };
      return { status: 200, body: '{"ok":true}' };
    },
    async () => {
      const response = await dbFetch('https://app.services-bahn.de/mob/test-failover-403', {});
      assert.equal(response.status, 200);
      assert.deepEqual(called, [PROXY_US, PROXY_EU]);
      const stats = takeDbTransportStats();
      assert.equal(stats.directOk, 1);
      assert.equal(stats.blocks, 1);
      assert.equal(stats.regionRotations, 1);
      assert.equal(stats.breakerOpened, 0);
      assert.equal(stats.breakerMixed, 0);
    }
  );
});

test('proxyFetch opens breaker on two-region plain 403 without wasted inter-round backoff', async () => {
  const called: string[] = [];
  await withMockProxy(
    { DB_RETRY_BACKOFF_MS: '5000', DB_MAX_ATTEMPTS: '2' },
    async (arn) => {
      called.push(arn);
      return { status: 403, body: 'Access Denied' };
    },
    async () => {
      const started = Date.now();
      await assert.rejects(() => dbFetch('https://app.services-bahn.de/mob/test-both-403', {}), DbThrottledError);
      const elapsed = Date.now() - started;
      assert.ok(elapsed < 1000, `expected immediate exit without 5s backoff, got ${elapsed}ms`);
      assert.deepEqual(called, [PROXY_US, PROXY_EU]);
      const stats = takeDbTransportStats();
      assert.equal(stats.blocks, 2);
      assert.equal(stats.breakerOpened, 1);
      assert.equal(stats.breakerMixed, 0);
    }
  );
});

test('proxyFetch opens breaker on mixed block + network failure across all regions', async () => {
  await withMockProxy(
    {},
    async (arn) => {
      if (arn === PROXY_US) return { status: 403, body: 'Access Denied' };
      throw new Error('socket hang up');
    },
    async () => {
      await assert.rejects(() => dbFetch('https://app.services-bahn.de/mob/test-mixed-outage', {}), DbThrottledError);
      const stats = takeDbTransportStats();
      assert.equal(stats.blocks, 1);
      assert.equal(stats.directFailed, 1);
      assert.equal(stats.breakerOpened, 1);
      assert.equal(stats.breakerMixed, 1);
    }
  );
});

test('proxyFetch does not open breaker when deadline expires after only region 1 returns 403', async () => {
  const called: string[] = [];
  await withMockProxy(
    {},
    async (arn) => {
      called.push(arn);
      await new Promise((resolve) => setTimeout(resolve, 40));
      return { status: 403, body: 'Access Denied' };
    },
    async () => {
      setDbTransportDeadline(Date.now() + 20);
      const response = await dbFetch('https://app.services-bahn.de/mob/test-deadline-403', {});
      assert.equal(response.status, 403);
      assert.deepEqual(called, [PROXY_US]);
      const stats = takeDbTransportStats();
      assert.equal(stats.blocks, 1);
      assert.equal(stats.breakerOpened, 0);
      assert.equal(stats.breakerMixed, 0);
    }
  );
});

test('proxyFetch treats 403 plus 452 from both regions as a confirmed breaker open', async () => {
  await withMockProxy(
    { DB_MAX_ATTEMPTS: '1' },
    async (arn) => (arn === PROXY_US ? { status: 403, body: 'Access Denied' } : { status: 452, body: 'OPS_BLOCKED' }),
    async () => {
      await assert.rejects(() => dbFetch('https://app.services-bahn.de/mob/test-403-452', {}), DbThrottledError);
      const stats = takeDbTransportStats();
      assert.equal(stats.blocks, 2);
      assert.equal(stats.breakerOpened, 1);
      assert.equal(stats.breakerMixed, 0);
    }
  );
});

test('proxyFetch records both-region timeouts as a mixed breaker open', async () => {
  await withMockProxy(
    { DB_MAX_ATTEMPTS: '1', DB_BREAKER_THRESHOLD: '1' },
    async () => {
      throw new Error('socket hang up');
    },
    async () => {
      await assert.rejects(() => dbFetch('https://app.services-bahn.de/mob/test-both-timeout', {}), DbThrottledError);
      const stats = takeDbTransportStats();
      assert.equal(stats.blocks, 0);
      assert.equal(stats.directFailed, 2);
      assert.equal(stats.breakerOpened, 1);
      assert.equal(stats.breakerMixed, 1);
    }
  );
});

test('proxyFetch returns a 429 without opening the breaker when the other region refused', async () => {
  await withMockProxy(
    { DB_MAX_ATTEMPTS: '1' },
    async (arn) => (arn === PROXY_US ? { status: 403, body: 'Access Denied' } : { status: 429, body: 'slow down' }),
    async () => {
      const response = await dbFetch('https://app.services-bahn.de/mob/test-403-429', {});
      assert.equal(response.status, 429);
      const stats = takeDbTransportStats();
      assert.equal(stats.blocks, 1);
      assert.equal(stats.breakerOpened, 0);
      assert.equal(stats.breakerMixed, 0);
    }
  );
});

test('proxyFetch classifies a threshold open after 403 plus 429 as mixed', async () => {
  await withMockProxy(
    { DB_MAX_ATTEMPTS: '1', DB_BREAKER_THRESHOLD: '1' },
    async (arn) => (arn === PROXY_US ? { status: 403, body: 'Access Denied' } : { status: 429, body: 'slow down' }),
    async () => {
      await assert.rejects(
        () => dbFetch('https://app.services-bahn.de/mob/test-403-429-threshold', {}),
        DbThrottledError
      );
      const stats = takeDbTransportStats();
      assert.equal(stats.blocks, 1);
      assert.equal(stats.breakerOpened, 1);
      assert.equal(stats.breakerMixed, 1);
    }
  );
});

test('proxyFetch opens mixed when 403 plus 429 accumulate to the default threshold', async () => {
  await withMockProxy(
    { DB_MAX_ATTEMPTS: '1', DB_REGION_COOLDOWN_MS: '60000' },
    async (arn) => (arn === PROXY_US ? { status: 403, body: 'Access Denied' } : { status: 429, body: 'slow down' }),
    async () => {
      const url = 'https://app.services-bahn.de/mob/test-403-429-accumulate';
      const first = await dbFetch(url, {});
      assert.equal(first.status, 429);
      takeDbTransportStats();

      const second = await dbFetch(url, {});
      assert.equal(second.status, 429);
      takeDbTransportStats();

      await assert.rejects(() => dbFetch(url, {}), DbThrottledError);
      const stats = takeDbTransportStats();
      assert.equal(stats.breakerOpened, 1);
      assert.equal(stats.breakerMixed, 1);
    }
  );
});

test('proxyFetch keeps a 403 plus proxy-busy rejection out of the breaker', async () => {
  await withMockProxy(
    { DB_MAX_ATTEMPTS: '1' },
    async (arn) => {
      if (arn === PROXY_US) return { status: 403, body: 'Access Denied' };
      const busy = new Error('proxy concurrency limit');
      busy.name = 'TooManyRequestsException';
      throw busy;
    },
    async () => {
      await assert.rejects(
        () => dbFetch('https://app.services-bahn.de/mob/test-403-busy', {}),
        (error: unknown) => error instanceof DbProxyBusyError
      );
      const stats = takeDbTransportStats();
      assert.equal(stats.blocks, 1);
      assert.equal(stats.proxyBusy, 1);
      assert.equal(stats.breakerOpened, 0);
      assert.equal(stats.breakerMixed, 0);
    }
  );
});

test('proxyFetch classifies 403 plus 5xx threshold open as mixed', async () => {
  await withMockProxy(
    { DB_MAX_ATTEMPTS: '1', DB_BREAKER_THRESHOLD: '1' },
    async (arn) => (arn === PROXY_US ? { status: 403, body: 'Access Denied' } : { status: 500, body: 'boom' }),
    async () => {
      await assert.rejects(() => dbFetch('https://app.services-bahn.de/mob/test-403-500', {}), DbThrottledError);
      const stats = takeDbTransportStats();
      assert.equal(stats.blocks, 1);
      assert.equal(stats.directFailed, 1);
      assert.equal(stats.breakerOpened, 1);
      assert.equal(stats.breakerMixed, 1);
    }
  );
});

test('proxyFetch classifies an all-regions-cooling open as mixed', async () => {
  await withMockProxy(
    { DB_MAX_ATTEMPTS: '1', DB_BREAKER_THRESHOLD: '99', DB_REGION_COOLDOWN_MS: '60000' },
    async () => {
      throw new Error('socket hang up');
    },
    async () => {
      const url = 'https://app.services-bahn.de/mob/test-cooling';
      await assert.rejects(
        () => dbFetch(url, {}),
        (error: unknown) => error instanceof Error && !(error instanceof DbThrottledError)
      );
      const first = takeDbTransportStats();
      assert.equal(first.directFailed, 2);
      assert.equal(first.breakerOpened, 0);
      assert.equal(first.breakerMixed, 0);

      await assert.rejects(() => dbFetch(url, {}), DbThrottledError);
      const stats = takeDbTransportStats();
      assert.equal(stats.breakerOpened, 1);
      assert.equal(stats.breakerMixed, 1);
    }
  );
});

test('proxyFetch classifies a fresh 403 plus a region cooling from a timeout as mixed', async () => {
  let first = true;
  await withMockProxy(
    { DB_MAX_ATTEMPTS: '1', DB_BREAKER_THRESHOLD: '99', DB_REGION_COOLDOWN_MS: '60000' },
    async (arn) => {
      if (first) {
        if (arn === PROXY_US) throw new Error('socket hang up');
        return { status: 200, body: '{"ok":true}' };
      }
      return { status: 403, body: 'Access Denied' };
    },
    async () => {
      const url = 'https://app.services-bahn.de/mob/test-cooling-plus-403';
      const response = await dbFetch(url, {});
      assert.equal(response.status, 200);
      first = false;
      const initial = takeDbTransportStats();
      assert.equal(initial.directFailed, 1);
      assert.equal(initial.directOk, 1);
      assert.equal(initial.breakerOpened, 0);

      await assert.rejects(() => dbFetch(url, {}), DbThrottledError);
      const stats = takeDbTransportStats();
      assert.equal(stats.blocks, 1);
      assert.equal(stats.breakerOpened, 1);
      assert.equal(stats.breakerMixed, 1);
    }
  );
});

test('proxyFetch classifies a proxy-reported throttling error as mixed', async () => {
  await withMockProxy(
    { DB_MAX_ATTEMPTS: '1' },
    async () => {
      throw new DbThrottledError();
    },
    async () => {
      await assert.rejects(() => dbFetch('https://app.services-bahn.de/mob/test-proxy-throttle', {}), DbThrottledError);
      const stats = takeDbTransportStats();
      assert.equal(stats.blocks, 2);
      assert.equal(stats.breakerOpened, 1);
      assert.equal(stats.breakerMixed, 1);
    }
  );
});

test('proxyFetch classifies a confirmed open followed by a timeout on a later request', async () => {
  let confirmed = true;
  await withMockProxy(
    {
      DB_MAX_ATTEMPTS: '1',
      DB_BREAKER_COOLDOWN_MS: '1',
      DB_BREAKER_THRESHOLD: '1',
      DB_REGION_COOLDOWN_MS: '60000',
    },
    async () => {
      if (confirmed) return { status: 403, body: 'Access Denied' };
      throw new Error('socket hang up');
    },
    async () => {
      await assert.rejects(
        () => dbFetch('https://app.services-bahn.de/mob/test-confirmed-then-timeout-1', {}),
        DbThrottledError
      );
      const first = takeDbTransportStats();
      assert.equal(first.breakerOpened, 1);
      assert.equal(first.breakerMixed, 0);

      await new Promise((resolve) => setTimeout(resolve, 10));
      confirmed = false;
      await assert.rejects(
        () => dbFetch('https://app.services-bahn.de/mob/test-confirmed-then-timeout-2', {}),
        DbThrottledError
      );
      const stats = takeDbTransportStats();
      assert.equal(stats.breakerOpened, 1);
      assert.equal(stats.breakerMixed, 1);
    }
  );
});

test('proxyFetch maps a proxy FunctionError with OPS_BLOCKED to a mixed open', async () => {
  await withMockProxy(
    { DB_MAX_ATTEMPTS: '1' },
    async () => ({ functionError: 'Unhandled', errorMessage: '452 OPS_BLOCKED' }),
    async () => {
      await assert.rejects(
        () => dbFetch('https://app.services-bahn.de/mob/test-proxy-function-error', {}),
        DbThrottledError
      );
      const stats = takeDbTransportStats();
      assert.equal(stats.blocks, 2);
      assert.equal(stats.breakerOpened, 1);
      assert.equal(stats.breakerMixed, 1);
    }
  );
});

test('proxyFetch resets the confirmed/mixed counters after a recovery', async () => {
  let healthy = false;
  await withMockProxy(
    { DB_MAX_ATTEMPTS: '1', DB_BREAKER_COOLDOWN_MS: '1', DB_REGION_COOLDOWN_MS: '60000' },
    async () => (healthy ? { status: 200, body: '{"ok":true}' } : { status: 403, body: 'Access Denied' }),
    async () => {
      await assert.rejects(() => dbFetch('https://app.services-bahn.de/mob/test-recovery-1', {}), DbThrottledError);
      const blockedStats = takeDbTransportStats();
      assert.equal(blockedStats.breakerOpened, 1);
      assert.equal(blockedStats.breakerMixed, 0);

      await new Promise((resolve) => setTimeout(resolve, 10));
      healthy = true;
      const response = await dbFetch('https://app.services-bahn.de/mob/test-recovery-2', {});
      assert.equal(response.status, 200);
      const recoveredStats = takeDbTransportStats();
      assert.equal(recoveredStats.directOk, 1);
      assert.equal(recoveredStats.breakerOpened, 0);
      assert.equal(recoveredStats.breakerMixed, 0);
    }
  );
});
