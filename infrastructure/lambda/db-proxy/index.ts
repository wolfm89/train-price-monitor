import { gzipSync } from 'node:zlib';
import { activeTlsProfileName, fetch, takeDbTransportStats } from '../../../shared/db-fetch';

export interface DbProxyRequest {
  url: string;
  method?: string;
  headers?: Record<string, string>;
  body?: string;
  /** The new caller advertises gzip; old deployed callers omit it. */
  acceptEncoding?: string;
  /** The caller's remaining budget; bounds the proxy's own DB request. */
  timeoutMs?: number;
  /**
   * The TLS profile that worked last time for this caller. It is only a hint:
   * the transport falls back to the configured order and rotates on a refusal.
   */
  profile?: string;
}

export interface DbProxyResponse {
  status: number;
  statusText: string;
  contentType: string | null;
  encoding?: 'gzip';
  body: string;
  /** The profile that served the request; the caller remembers it per region. */
  usedProfile: string;
}

/**
 * Lambda handler for the DB egress proxy.
 *
 * DB's Akamai edge refuses some Lambda regions on the Navigator API and
 * rate-limits the egress it accepts. This function runs in one configured proxy
 * region, performs the HTTPS request and reports the TLS fingerprint that
 * served it so the caller can remember it for this region.
 *
 * The caller's `timeoutMs` is its remaining budget. The stack environment values
 * are ceilings: the handler applies min(ceiling, caller) and keeps the per-attempt
 * timeout at or below the total budget. In phase 1 both are 15 s; the split makes
 * a later per-attempt reduction possible without truncating the full fingerprint
 * walk. The Lambda's 20 s timeout remains the hard wall.
 *
 * The body is gzipped only when the caller advertises support, so callers
 * deployed before the gzip change keep receiving plain JSON during a rolling
 * deploy. The handler returns only status, content type and body: those are the
 * fields db-vendo-client's `request` uses.
 */
const DB_PROXY_HOST = 'app.services-bahn.de';
const MAX_BODY_BYTES = 4 * 1024 * 1024;
const MAX_ENDPOINT_PATH_LENGTH = 256;
const DEFAULT_TIMEOUT_MS = 15_000;
const MIN_TIMEOUT_MS = 1_000;
const HARD_MAX_TIMEOUT_MS = 16_000;

/** Non-positive or invalid stack values fall back; the 1 s floor is applied below. */
function envTimeoutMs(name: string, fallback: number): number {
  const raw = process.env[name];
  if (raw === undefined || raw.trim() === '') return fallback;
  const parsed = Number(raw);
  return Number.isInteger(parsed) && parsed > 0 ? parsed : fallback;
}

interface ResolvedBudget {
  requestTimeout: number;
  totalBudget: number;
}

/** Applies the stack ceilings, the caller's remaining budget and the hard wall. */
function resolveBudget(requestedTimeoutMs: number | undefined): ResolvedBudget {
  const envRequest = envTimeoutMs('DB_REQUEST_TIMEOUT_MS', DEFAULT_TIMEOUT_MS);
  const envTotal = envTimeoutMs('DB_TOTAL_BUDGET_MS', DEFAULT_TIMEOUT_MS);
  const caller =
    typeof requestedTimeoutMs === 'number' && Number.isFinite(requestedTimeoutMs)
      ? Math.floor(requestedTimeoutMs)
      : envTotal;
  const totalBudget = Math.min(
    Math.max(MIN_TIMEOUT_MS, envTotal),
    Math.max(MIN_TIMEOUT_MS, caller),
    HARD_MAX_TIMEOUT_MS
  );
  const requestTimeout = Math.min(Math.max(MIN_TIMEOUT_MS, envRequest), totalBudget);
  return { requestTimeout, totalBudget };
}

/** The proxy is not a generic relay: only the Navigator API, GET/POST, https/443. */
function validateTarget(rawUrl: string, method: string): URL {
  let target: URL;
  try {
    target = new URL(rawUrl);
  } catch {
    throw new Error('DB proxy received an invalid URL');
  }
  if (target.protocol !== 'https:') throw new Error('DB proxy only forwards HTTPS URLs');
  if (target.hostname !== DB_PROXY_HOST) throw new Error('DB proxy only forwards to the Navigator API host');
  if (target.username || target.password) throw new Error('DB proxy rejects URL credentials');
  if (target.port && target.port !== '443') throw new Error('DB proxy rejects non-443 ports');
  if (!['GET', 'POST'].includes(method)) throw new Error('DB proxy only forwards GET and POST');
  return target;
}

export async function handler(event: DbProxyRequest): Promise<DbProxyResponse> {
  const startedAt = Date.now();
  let target: URL | null = null;
  let requestTimeout: number | null = null;
  let totalBudget: number | null = null;
  let status: number | null = null;
  let usedProfile: string | null = null;
  let errorType: string | null = null;
  let timedOut = false;
  let previousTotal: string | undefined;
  let previousRequest: string | undefined;
  let previousProfile: string | undefined;
  let envMutated = false;

  try {
    if (!event || typeof event.url !== 'string' || event.url.length === 0) {
      throw new Error('DB proxy request is missing a URL');
    }

    const method = (event.method ?? 'GET').toUpperCase();
    target = validateTarget(event.url, method);
    if (typeof event.body === 'string' && Buffer.byteLength(event.body) > MAX_BODY_BYTES) {
      throw new Error('DB proxy request body exceeds the size limit');
    }

    const budget = resolveBudget(event.timeoutMs);
    requestTimeout = budget.requestTimeout;
    totalBudget = budget.totalBudget;
    previousTotal = process.env.DB_TOTAL_BUDGET_MS;
    previousRequest = process.env.DB_REQUEST_TIMEOUT_MS;
    previousProfile = process.env.DB_TLS_PROFILE;
    process.env.DB_TOTAL_BUDGET_MS = String(totalBudget);
    process.env.DB_REQUEST_TIMEOUT_MS = String(requestTimeout);
    envMutated = true;
    // Per-invocation hint: the caller remembers which profile worked for this
    // region and sends it back. The transport still rotates to the rest on a
    // refusal or a 429, so a stale hint is safe.
    if (typeof event.profile === 'string' && /^[a-z0-9]{3,12}$/.test(event.profile)) {
      process.env.DB_TLS_PROFILE = event.profile;
    }

    const response = await fetch(event.url, {
      method,
      headers: event.headers ?? {},
      body: event.body,
    });
    // Capture the status before reading the body: a failed/oversized body must
    // still show that DB answered with a status.
    status = response.status;
    const body = await response.text();
    if (Buffer.byteLength(body) > MAX_BODY_BYTES) {
      throw new Error('DB proxy response exceeds the size limit');
    }
    usedProfile = activeTlsProfileName();
    const common = {
      status: response.status,
      statusText: `${response.status} ${response.statusText}`.trim(),
      contentType: response.headers.get('content-type'),
      usedProfile,
    };

    if (event.acceptEncoding === 'gzip') {
      return {
        ...common,
        encoding: 'gzip',
        body: gzipSync(Buffer.from(body, 'utf8')).toString('base64'),
      };
    }
    return { ...common, body };
  } catch (error) {
    errorType = error instanceof Error ? error.name : 'UnknownError';
    // This marks the direct timeout/budget error. A repeated timeout converted
    // by the transport into DbThrottledError carries that errorType instead.
    const errorCode = error instanceof Error ? (error as NodeJS.ErrnoException).code : undefined;
    timedOut =
      error instanceof Error &&
      (error.name === 'TimeoutError' || errorCode === 'ETIMEDOUT' || /timed out|budget exhausted/i.test(error.message));
    throw error;
  } finally {
    // Restore before telemetry: telemetry is best-effort and must never change
    // the handler outcome or leak the invocation's environment.
    if (envMutated) {
      if (previousTotal === undefined) delete process.env.DB_TOTAL_BUDGET_MS;
      else process.env.DB_TOTAL_BUDGET_MS = previousTotal;
      if (previousRequest === undefined) delete process.env.DB_REQUEST_TIMEOUT_MS;
      else process.env.DB_REQUEST_TIMEOUT_MS = previousRequest;
      if (previousProfile === undefined) delete process.env.DB_TLS_PROFILE;
      else process.env.DB_TLS_PROFILE = previousProfile;
    }

    try {
      const stats = takeDbTransportStats();
      const endpointPath = target ? target.pathname.slice(0, MAX_ENDPOINT_PATH_LENGTH) : null;
      // Path only: no query string, headers or body. Callers must not put
      // personal data in the Navigator path; current routes are fixed.
      process.stdout.write(
        JSON.stringify({
          level: 'INFO',
          message: 'DB proxy request completed',
          status,
          durationMs: Date.now() - startedAt,
          requestTimeoutMs: requestTimeout,
          totalBudgetMs: totalBudget,
          usedProfile,
          rotationCount: stats.profileRotations,
          timedOut,
          errorType,
          endpointPath,
        }) + '\n'
      );
    } catch {
      // Telemetry must not turn a successful response or the original error into
      // a different failure.
    }
  }
}
