import { gzipSync } from 'node:zlib';
import { handler } from '../lambda/db-proxy/index';

jest.mock('../../shared/db-fetch', () => ({
  fetch: jest.fn(),
  activeTlsProfileName: jest.fn(() => 'chrome'),
  takeDbTransportStats: jest.fn(() => ({ profileRotations: 0 })),
}));

const dbFetch = jest.requireMock<{
  fetch: jest.Mock;
  activeTlsProfileName: jest.Mock;
  takeDbTransportStats: jest.Mock;
}>('../../shared/db-fetch');
const fetchMock = dbFetch.fetch;

let stdoutSpy: jest.SpyInstance;

function proxyLogs(): Array<Record<string, unknown>> {
  return stdoutSpy.mock.calls
    .map(([chunk]) => String(chunk))
    .filter((line) => line.includes('DB proxy request completed'))
    .map((line) => JSON.parse(line) as Record<string, unknown>);
}

function proxyResponse(body: string, status = 200): unknown {
  return {
    status,
    statusText: `${status} ${status === 200 ? 'OK' : 'Error'}`,
    headers: { get: (): string => 'application/json' },
    text: async (): Promise<string> => body,
  };
}

describe('DB proxy handler', () => {
  beforeEach(() => {
    fetchMock.mockReset();
    dbFetch.activeTlsProfileName.mockReturnValue('chrome');
    dbFetch.takeDbTransportStats.mockReset();
    dbFetch.takeDbTransportStats.mockReturnValue({ profileRotations: 0 });
    stdoutSpy = jest.spyOn(process.stdout, 'write').mockImplementation(() => true);
    delete process.env.DB_TOTAL_BUDGET_MS;
    delete process.env.DB_REQUEST_TIMEOUT_MS;
    delete process.env.DB_TLS_PROFILE;
  });

  afterEach(() => {
    stdoutSpy.mockRestore();
  });

  test('returns a plain body when the caller does not advertise gzip', async () => {
    fetchMock.mockResolvedValue(proxyResponse('{"ok":true}'));

    const result = await handler({ url: 'https://app.services-bahn.de/mob/location/search' });

    expect(result.encoding).toBeUndefined();
    expect(result.body).toBe('{"ok":true}');
    expect(result.contentType).toBe('application/json');
    expect(result.usedProfile).toBe('chrome');
  });

  test('gzips the body only when the caller advertises gzip', async () => {
    fetchMock.mockResolvedValue(proxyResponse('{"ok":true}'));

    const result = await handler({ url: 'https://app.services-bahn.de/mob/location/search', acceptEncoding: 'gzip' });

    expect(result.encoding).toBe('gzip');
    expect(result.body).toBe(gzipSync(Buffer.from('{"ok":true}', 'utf8')).toString('base64'));
    expect(proxyLogs()).toHaveLength(1);
  });

  test('caps the inner DB request at 15 s and restores the environment', async () => {
    fetchMock.mockImplementation(async () => {
      expect(process.env.DB_TOTAL_BUDGET_MS).toBe('15000');
      expect(process.env.DB_REQUEST_TIMEOUT_MS).toBe('15000');
      return proxyResponse('{}');
    });

    await handler({ url: 'https://app.services-bahn.de/mob/location/search', timeoutMs: 60_000 });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(process.env.DB_TOTAL_BUDGET_MS).toBeUndefined();
    expect(process.env.DB_REQUEST_TIMEOUT_MS).toBeUndefined();
  });

  test('floors a tiny caller timeout at 1 s', async () => {
    fetchMock.mockImplementation(async () => {
      expect(process.env.DB_REQUEST_TIMEOUT_MS).toBe('1000');
      return proxyResponse('{}');
    });

    await handler({ url: 'https://app.services-bahn.de/mob/location/search', timeoutMs: 1 });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  test('keeps the per-attempt timeout below the total budget', async () => {
    process.env.DB_REQUEST_TIMEOUT_MS = '12000';
    process.env.DB_TOTAL_BUDGET_MS = '15000';
    fetchMock.mockImplementation(async () => {
      expect(process.env.DB_REQUEST_TIMEOUT_MS).toBe('12000');
      expect(process.env.DB_TOTAL_BUDGET_MS).toBe('15000');
      return proxyResponse('{}');
    });

    await handler({ url: 'https://app.services-bahn.de/mob/location/search', timeoutMs: 60_000 });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  test('lets a smaller caller budget override both stack ceilings', async () => {
    process.env.DB_REQUEST_TIMEOUT_MS = '12000';
    process.env.DB_TOTAL_BUDGET_MS = '15000';
    fetchMock.mockImplementation(async () => {
      expect(process.env.DB_REQUEST_TIMEOUT_MS).toBe('8000');
      expect(process.env.DB_TOTAL_BUDGET_MS).toBe('8000');
      return proxyResponse('{}');
    });

    await handler({ url: 'https://app.services-bahn.de/mob/location/search', timeoutMs: 8000 });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  test('never lets the total ceiling fall below the per-attempt ceiling', async () => {
    process.env.DB_REQUEST_TIMEOUT_MS = '15000';
    process.env.DB_TOTAL_BUDGET_MS = '8000';
    fetchMock.mockImplementation(async () => {
      expect(process.env.DB_REQUEST_TIMEOUT_MS).toBe('8000');
      expect(process.env.DB_TOTAL_BUDGET_MS).toBe('8000');
      return proxyResponse('{}');
    });

    await handler({ url: 'https://app.services-bahn.de/mob/location/search', timeoutMs: 60_000 });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  test('caps both budgets at the hard maximum', async () => {
    process.env.DB_REQUEST_TIMEOUT_MS = '30000';
    process.env.DB_TOTAL_BUDGET_MS = '30000';
    fetchMock.mockImplementation(async () => {
      expect(process.env.DB_REQUEST_TIMEOUT_MS).toBe('16000');
      expect(process.env.DB_TOTAL_BUDGET_MS).toBe('16000');
      return proxyResponse('{}');
    });

    await handler({ url: 'https://app.services-bahn.de/mob/location/search', timeoutMs: 60_000 });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  test('logs one structured telemetry line with a path-only endpoint', async () => {
    dbFetch.takeDbTransportStats.mockReturnValue({ profileRotations: 2 });
    fetchMock.mockResolvedValue(proxyResponse('{}'));

    await handler({ url: 'https://app.services-bahn.de/mob/angebote/tagesbestpreis?secret=1' });

    const lines = proxyLogs();
    expect(lines).toHaveLength(1);
    expect(lines[0]).toMatchObject({
      level: 'INFO',
      message: 'DB proxy request completed',
      status: 200,
      usedProfile: 'chrome',
      requestTimeoutMs: 15000,
      totalBudgetMs: 15000,
      rotationCount: 2,
      timedOut: false,
      errorType: null,
      endpointPath: '/mob/angebote/tagesbestpreis',
    });
    expect(typeof lines[0].durationMs).toBe('number');
    expect(JSON.stringify(lines[0])).not.toContain('secret');
    expect(dbFetch.takeDbTransportStats).toHaveBeenCalledTimes(1);
  });

  test('marks a timed-out request in telemetry', async () => {
    fetchMock.mockRejectedValue(new Error('DB request timed out'));

    await expect(handler({ url: 'https://app.services-bahn.de/mob/angebote/tagesbestpreis' })).rejects.toThrow(
      'DB request timed out'
    );

    const lines = proxyLogs();
    expect(lines).toHaveLength(1);
    expect(lines[0]).toMatchObject({
      status: null,
      usedProfile: null,
      requestTimeoutMs: 15000,
      totalBudgetMs: 15000,
      timedOut: true,
      errorType: 'Error',
      endpointPath: '/mob/angebote/tagesbestpreis',
    });
    expect(JSON.stringify(lines[0])).not.toContain('DB request timed out');
  });

  test('marks an ETIMEDOUT error in telemetry', async () => {
    fetchMock.mockRejectedValue(Object.assign(new Error('connect ETIMEDOUT'), { code: 'ETIMEDOUT' }));

    await expect(handler({ url: 'https://app.services-bahn.de/mob/angebote/tagesbestpreis' })).rejects.toThrow(
      'connect ETIMEDOUT'
    );

    expect(proxyLogs()[0]).toMatchObject({ status: null, timedOut: true, errorType: 'Error' });
  });

  test('uses the stack ceilings when the caller omits timeoutMs', async () => {
    process.env.DB_REQUEST_TIMEOUT_MS = '12000';
    process.env.DB_TOTAL_BUDGET_MS = '15000';
    fetchMock.mockResolvedValue(proxyResponse('{}'));

    await handler({ url: 'https://app.services-bahn.de/mob/location/search' });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(proxyLogs()[0]).toMatchObject({ requestTimeoutMs: 12000, totalBudgetMs: 15000 });
  });

  test('falls back for invalid and non-positive stack ceilings', async () => {
    process.env.DB_REQUEST_TIMEOUT_MS = 'abc';
    process.env.DB_TOTAL_BUDGET_MS = '0';
    fetchMock.mockResolvedValue(proxyResponse('{}'));

    await handler({ url: 'https://app.services-bahn.de/mob/location/search', timeoutMs: 60_000 });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(proxyLogs()[0]).toMatchObject({ requestTimeoutMs: 15000, totalBudgetMs: 15000 });
  });

  test('raises a sub-second configured ceiling to the 1 s floor', async () => {
    process.env.DB_REQUEST_TIMEOUT_MS = '500';
    process.env.DB_TOTAL_BUDGET_MS = '-1';
    fetchMock.mockResolvedValue(proxyResponse('{}'));

    await handler({ url: 'https://app.services-bahn.de/mob/location/search', timeoutMs: 60_000 });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(proxyLogs()[0]).toMatchObject({ requestTimeoutMs: 1000, totalBudgetMs: 15000 });
  });

  test('restores pre-existing environment values on success', async () => {
    process.env.DB_TOTAL_BUDGET_MS = '123';
    process.env.DB_REQUEST_TIMEOUT_MS = '456';
    process.env.DB_TLS_PROFILE = 'legacy';
    fetchMock.mockResolvedValue(proxyResponse('{}'));

    await handler({ url: 'https://app.services-bahn.de/mob/location/search', profile: 'chrome' });

    expect(process.env.DB_TOTAL_BUDGET_MS).toBe('123');
    expect(process.env.DB_REQUEST_TIMEOUT_MS).toBe('456');
    expect(process.env.DB_TLS_PROFILE).toBe('legacy');
  });

  test('keeps a successful response when telemetry stats fail', async () => {
    dbFetch.takeDbTransportStats.mockImplementationOnce(() => {
      throw new Error('stats failed');
    });
    fetchMock.mockResolvedValue(proxyResponse('{"ok":true}'));

    const result = await handler({ url: 'https://app.services-bahn.de/mob/location/search' });

    expect(result.body).toBe('{"ok":true}');
    expect(process.env.DB_TOTAL_BUDGET_MS).toBeUndefined();
    expect(process.env.DB_REQUEST_TIMEOUT_MS).toBeUndefined();
  });

  test('keeps a successful response when stdout telemetry fails', async () => {
    fetchMock.mockResolvedValue(proxyResponse('{"ok":true}'));
    stdoutSpy.mockImplementation(() => {
      throw new Error('EPIPE');
    });

    const result = await handler({ url: 'https://app.services-bahn.de/mob/location/search' });

    expect(result.body).toBe('{"ok":true}');
    expect(process.env.DB_TOTAL_BUDGET_MS).toBeUndefined();
    expect(process.env.DB_REQUEST_TIMEOUT_MS).toBeUndefined();
  });

  test('logs validation failures with null path and budgets', async () => {
    await expect(handler({ url: 'https://example.test/' })).rejects.toThrow(/Navigator API host/);

    const lines = proxyLogs();
    expect(lines).toHaveLength(1);
    expect(lines[0]).toMatchObject({
      status: null,
      usedProfile: null,
      requestTimeoutMs: null,
      totalBudgetMs: null,
      timedOut: false,
      errorType: 'Error',
      endpointPath: null,
    });
  });

  test('logs non-2xx responses with their HTTP status', async () => {
    fetchMock.mockResolvedValue(proxyResponse('Access Denied', 403));

    await handler({ url: 'https://app.services-bahn.de/mob/angebote/tagesbestpreis' });

    expect(proxyLogs()[0]).toMatchObject({ status: 403, timedOut: false, errorType: null });
  });

  test('truncates a long endpoint path in telemetry', async () => {
    fetchMock.mockResolvedValue(proxyResponse('{}'));
    const longPath = `/mob/${'a'.repeat(400)}`;

    await handler({ url: `https://app.services-bahn.de${longPath}` });

    const endpointPath = proxyLogs()[0].endpointPath as string;
    expect(endpointPath.length).toBe(256);
  });

  test('uses the caller profile hint only for this invocation', async () => {
    process.env.DB_TLS_PROFILE = 'legacy';
    fetchMock.mockImplementation(async () => {
      expect(process.env.DB_TLS_PROFILE).toBe('chrome');
      return proxyResponse('{}');
    });

    await handler({ url: 'https://app.services-bahn.de/mob/location/search', profile: 'chrome' });

    expect(process.env.DB_TLS_PROFILE).toBe('legacy');
  });

  test('restores the environment when the DB request throws', async () => {
    process.env.DB_TOTAL_BUDGET_MS = '123';
    process.env.DB_REQUEST_TIMEOUT_MS = '456';
    process.env.DB_TLS_PROFILE = 'legacy';
    fetchMock.mockRejectedValue(new Error('boom'));

    await expect(
      handler({ url: 'https://app.services-bahn.de/mob/location/search', profile: 'chrome', timeoutMs: 5000 })
    ).rejects.toThrow('boom');

    expect(process.env.DB_TOTAL_BUDGET_MS).toBe('123');
    expect(process.env.DB_REQUEST_TIMEOUT_MS).toBe('456');
    expect(process.env.DB_TLS_PROFILE).toBe('legacy');
  });

  test('rejects a non-Navigator host', async () => {
    await expect(handler({ url: 'https://example.test/' })).rejects.toThrow(/Navigator API host/);
  });

  test('rejects non-HTTPS and non-GET/POST requests', async () => {
    await expect(handler({ url: 'http://app.services-bahn.de/mob/location/search' })).rejects.toThrow(/HTTPS/);
    await expect(handler({ url: 'https://app.services-bahn.de/mob/location/search', method: 'PUT' })).rejects.toThrow(
      /GET and POST/
    );
  });

  test('rejects URL credentials and non-443 ports', async () => {
    await expect(handler({ url: 'https://user:pass@app.services-bahn.de/mob/location/search' })).rejects.toThrow(
      /credentials/
    );
    await expect(handler({ url: 'https://app.services-bahn.de:8443/mob/location/search' })).rejects.toThrow(/non-443/);
  });

  test('ignores an invalid profile hint', async () => {
    fetchMock.mockImplementation(async () => {
      expect(process.env.DB_TLS_PROFILE).toBeUndefined();
      return proxyResponse('{}');
    });

    await handler({ url: 'https://app.services-bahn.de/mob/location/search', profile: 'not a profile' });
  });
});
