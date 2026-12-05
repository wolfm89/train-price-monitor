# Data protection notes for this codebase

> Part of the [documentation index](README.md). The public statements are the
> [privacy policy](https://wolfgangmoser.eu/privacy-policy/) and the
> [legal notice](https://wolfgangmoser.eu/legal-notice/) (source: `wolfm89/landing-page`,
> `privacy-policy/index.html`; German and English, the German version prevails). This page lists only
> what a change in this repository has to respect, so that the policy stays true.

## What the app stores

| Where                                     | What                                                                                                                                                                                                                                                                                                                                                     |
| ----------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Cognito (eu-central-1)                    | email, first and last name, random user id, `sub`, password verifier, status, timestamps                                                                                                                                                                                                                                                                 |
| DynamoDB `TrainPriceMonitor`, `USER#<id>` | `METADATA#`: email, names, `cognitoSub`, notification switch, travel preferences, picture key; `JOURNEY#<id>`: search details, limit price, expiry, DB refresh token, last price; `NOTIFICATION#<id>`: type, time, read/sent flags, journey data                                                                                                         |
| S3                                        | profile picture `<user id>.<ext>`, KMS-encrypted, not versioned                                                                                                                                                                                                                                                                                          |
| S3 `scraper` bucket                       | scraped fare observations (`prices/`, the bronze record), the derived silver dataset (`silver/`, newest two builds) and one small weekly quality report per build (`silver/quality/`, kept indefinitely); station names, prices, counts, timestamps, no user data; SSE-S3, not versioned; incomplete multipart uploads under `silver/` abort after 1 day |
| SES (sandbox only)                        | the user's address as a recipient identity; the account-level suppression list holds addresses that bounced or complained                                                                                                                                                                                                                                |
| SQS                                       | user id and notification id in the email job                                                                                                                                                                                                                                                                                                             |
| CloudWatch, CloudTrail                    | pseudonymous ids, counts, redacted error messages and DB proxy path/status/duration telemetry; CloudTrail's event history records sign-up/sign-in calls, including the caller's IP address                                                                                                                                                               |
| Browser                                   | landing page `theme`, blog `pref-theme`, app `CognitoIdentityServiceProvider.*` (60 min tokens, 30-day refresh token). No cookies anywhere                                                                                                                                                                                                               |

## DB pricing requests

The backend and poller reach DB through small Lambda proxies in `CDK_DB_PROXY_REGIONS` (default
`us-east-1` and `eu-central-1`; the transport fails over between them). The payload is station IDs,
travel date and class; it carries no user id, email, name, token or cookie. The proxies log one
telemetry line per forwarded request with the URL path only (no query string, headers or body),
HTTP status, duration, resolved budgets, TLS profile, rotation count, timeout state and error type.
They return status, content type, the serving TLS fingerprint and a gzipped body to the caller only.

## Outbound bookings

Each watchlist ticket can build a bahn.de booking link locally from the route, departure, travel class
and D-Ticket flag already shown on the ticket. Nothing is sent before the user clicks it; on click
bahn.de receives those search details and the browser's IP address. The link opens in a new tab with
`rel="noopener noreferrer"` (no referrer), carries no account identifier, email, name or token, and
is not logged. The public policy names bahn.de as the recipient of this user-initiated
click-through in both languages, with a current "Stand / Last updated" date.

## Rules for changes

1. **No personal data in logs**: no email addresses, names, free-text search input, raw events,
   request bodies or tokens. Log pseudonymous ids and counts; pass AWS error messages through
   `redactEmails` (`backend/src/lib/redact.ts`); never log a GraphQL error that quotes client input
   (`graphqlErrorLogEntry`).
2. **Every per-user item must be covered** by `exportMyData` (`backend/src/resolvers/user.ts`),
   `deleteUser` and the TTL rules in `backend/src/lib/retention.ts`. A new item type gets a `ttl` or
   a documented reason why not, and both queries must read every page (`maxPages: Infinity`).
3. **CORS is an allowlist** (`CORS_ALLOWED_ORIGINS`, the API Gateway preflight and the 401 gateway
   response). Do not reintroduce `*` or the credentials flag.
4. **Uploads are validated by content** (`backend/src/lib/profilePicture.ts`), never by the client's
   file name or MIME type.
5. **No third-party requests**: fonts are self-hosted on all three sites, and there is no analytics,
   tracking or embedded third-party script. A new one changes the policy before it ships.
6. **New browser storage** needs a § 25 TDDDG justification, an entry in the policy's storage list,
   and a way to remove it when the user signs out or clears it.

Any change to what is stored, logged, sent to a third party or kept in the browser is released
together with an update to the policy (both languages and the "Stand / Last updated" date) in
`wolfm89/landing-page`.

## Retention

| Data                             | Deleted                                                                                                                                                                                                                                                                             |
| -------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Account, profile picture         | with the account; database backups (PITR) keep it up to 35 more days                                                                                                                                                                                                                |
| Unconfirmed sign-ups             | 7 days, by the daily `deleteUnconfirmedSignups` job                                                                                                                                                                                                                                 |
| Watched journeys                 | by the hourly refresher at expiry (departure − 1 h), otherwise TTL 7 days after expiry                                                                                                                                                                                              |
| Notifications                    | TTL 90 days, but no earlier than 7 days after the related journey; price alerts go with it                                                                                                                                                                                          |
| Email job messages               | SQS 4 days, dead-letter queue 14 days                                                                                                                                                                                                                                               |
| Lambda, API Gateway logs         | 14 days (CDK-managed)                                                                                                                                                                                                                                                               |
| CloudTrail event history         | 90 days (AWS-managed)                                                                                                                                                                                                                                                               |
| Mail to `legal@wolfgangmoser.eu` | once the matter is closed, unless needed for legal claims                                                                                                                                                                                                                           |
| Bronze price data                | intended to be permanent: it is the historical record, has no personal data and no TTL                                                                                                                                                                                              |
| Silver analytics builds          | newest two builds plus the pointer build during a rollback, enforced by the build's own retention; one small weekly quality report per build (`silver/quality/`) kept indefinitely; no bucket lifecycle expiration (incomplete multipart uploads under `silver/` abort after 1 day) |

## Sending email

- Sender: `trainpricemonitor@wolfgangmoser.eu`. The domain identity `wolfgangmoser.eu` is created by
  the stack with Easy DKIM; the `SesDkimToken*` outputs are the CNAME records for the DNS provider.
  Do not create that identity by hand as well, and do not change the sender domain casually: either
  replaces the identity and its tokens.
- **Production access** was granted on 11 November 2026 and `CDK_SES_PRODUCTION_ACCESS=1` is set,
  so both Lambdas run with `SES_SANDBOX=false`: they no longer register recipients with SES, the API
  role has no identity permissions, and the per-user identities were deleted. Without the variable
  the sandbox workaround returns: each user's address is registered as a recipient identity on the
  first sign-in and removed on deletion.
- Cognito sends its own confirmation and password-reset mails through SES from
  `trainpricemonitor@wolfgangmoser.eu` (`UserPoolEmail.withSES` in `cognito-auth.ts`), so they carry
  the domain's DKIM too. The confirmation wording is the pool's verification template; the
  password-reset subject and body come from the `CustomMessage` Lambda in
  `infrastructure/lambda/custom-message`.
- The domain identity uses `bounce.wolfgangmoser.eu` as custom MAIL FROM, so SPF aligns with the
  domain as well as DKIM; the MX and SPF TXT records for that subdomain live at the DNS provider.
- `deleteUser` also removes the address from the SES account-level suppression list. If SES fails
  there (or when removing the sandbox identity), the deletion stops before the user row is removed,
  so the user can retry; an absent entry or an address SES considers invalid counts as removed.

## Operational alerts

CloudWatch alarms, AWS Budgets notifications, silver-build failures and silver data-quality warnings
are forwarded to the operator's Pushover account (a US service). They carry alarm names, metric
values, budget amounts, redacted build errors, quality metric names, rates and counts only; no user
data is sent. If a future alert includes user data, the public policy must be updated first.

## Scripts

- `scripts/backfill-ttl.mjs` gives journeys and notifications created before the TTL existed their
  deletion date. Run it after a deploy that introduces a `ttl` field (it only fills gaps).
- `scripts/cleanup-ses-identities.mjs` deletes SES identities of accounts that no longer exist.
- `scripts/backfill-cognito-sub.mjs` binds existing rows to their Cognito identity (one-off).
