# Router for TypeScript and Node.js

A port of [`xr_overflow.router`](../../src/xr_overflow/router.py) for Node.js 20.4 or later, on the AWS
SDK for JavaScript v3. It behaves like the Python router: same routing item, weights, circuit
breaker, admission control (`maxInFlight`), stale-item fallback, retry rules and metrics. The
tests in `test/router.test.ts` are the cases of `tests/test_router.py`. What the router does and
why is in [Use the router](../../docs/router.md#use-the-router) and [docs/migrating.md](../../docs/migrating.md).

## Build and test

```bash
cd clients/typescript
npm install
npm test        # compiles, then runs the tests against fake clients (no AWS access)
```

Copy `src/router.ts` into your application, or build this directory and depend on it.

## Use

```ts
import { Router, NoRouteError } from "./router.js";

// Once per process (in Lambda: outside the handler).
const router = new Router({
  workloadId: "chat-eu",              // the workload id from config.toml
  tableName: "xr-overflow-state",
  tableRegion: "eu-central-1",        // the table replica in this caller's Region
  maxInFlight: 8,                     // optional, per Region per process
});
process.once("SIGTERM", () => { void router.close(); });  // sends the last metrics

const res = await router.invoke(new TextEncoder().encode(JSON.stringify(payload)),
                                { contentType: "application/json", accept: "application/json",
                                  extra: { CustomAttributes: "trace=1" } });
console.log(res.region, res.retried, res.reason);   // log the serving Region with every request

const s = await router.invokeStream(body);           // InvokeEndpointWithResponseStream
console.log(s.region, s.retried, s.reason, s.contentType);
for await (const chunk of s.chunks) handle(chunk);   // Uint8Array

// Or, if you might not read the stream (`await using` needs TypeScript 5.2+, or Node.js 24+ in plain JavaScript):
await using s2 = await router.invokeStream(body);    // same as calling `await s2.close()` at the end of the block
```

`invokeStream` returns `{ region, retried, reason, contentType, chunks, close(), [Symbol.asyncDispose]() }`.
The in-flight slot is released when the stream ends, when you stop iterating (`break`, `return`, a
`throw` in your loop), or when you call `close()`, which you must do for a stream you do not iterate.
Stopping early is not a failure: only an error from the stream itself counts towards the circuit
breaker and the `Errors` metric. A dropped stream that was not closed is released when it is
garbage-collected; do not rely on that.

| Python | TypeScript |
|---|---|
| `Router("chat-eu", table_name=..., table_region=...)` | `new Router({ workloadId, tableName, tableRegion })` |
| `refresh_seconds` (10), `stale_seconds` (300), `max_in_flight` (none), `breaker_failures` (3), `breaker_seconds` (30) | `refreshSeconds` (10), `staleSeconds` (300), `maxInFlight` (none), `breakerFailures` (3), `breakerSeconds` (30) |
| `outlier_window_seconds` (60), `outlier_min_requests` (20), `outlier_rate` (0.2), `outlier_gap` (0.15), `outlier_probe_share` (0.05), `outlier_slow_seconds` (none), `retry_model_errors` (false) | `outlierWindowSeconds` (60), `outlierMinRequests` (20), `outlierRate` (0.2), `outlierGap` (0.15), `outlierProbeShare` (0.05), `outlierSlowSeconds` (none), `retryModelErrors` (false) |
| `default_targets`, `default_home` | `defaultTargets`, `defaultHome` |
| `session=boto3.Session(...)` (another account) | `credentials:` a credential provider, for example `fromTemporaryCredentials({ params: { RoleArn } })` from `@aws-sdk/credential-providers` |
| `endpoint_urls` or `XR_ENDPOINT_URLS` | `endpointUrls` or `XR_ENDPOINT_URLS` |
| `metrics_namespace`, `metrics_region` (table Region), `metrics_interval` (60) | `metricsNamespace`, `metricsRegion` (`tableRegion`), `metricsIntervalSeconds` (60; install `@aws-sdk/client-cloudwatch`) |
| `logging.getLogger("xr_overflow.router")` | `logger: (message) => void` (default `console.warn`): retries, opened circuits, and routing-item refresh failures (once per outage) |
| `invoke_stream()` | `invokeStream()`: see above |
| extra keyword arguments | `extra: { CustomAttributes, TargetModel, ... }`; `EndpointName`, `InferenceComponentName`, `Body`, `ContentType` and `Accept` are refused with a `TypeError` |
| `NoRouteError` | `NoRouteError` |
| (none) | `close()`: stops the metrics timer, sends the last metrics, closes the SDK clients |

Retries follow the Python rules. Connection failures are retried: `ECONNREFUSED`, `ENOTFOUND`,
`EAI_AGAIN`, `EHOSTUNREACH`, `ENETUNREACH`, and the `TimeoutError` that `@smithy/node-http-handler`
raises when the socket "did not establish a connection" (connect timeout, 2 s; that error has no
code, so the router matches its message). Request and socket-inactivity timeouts (120 s each,
`throwOnRequestTimeout: true`) are not retried: the model may have run. The HTTPS pool has
`max(64, maxInFlight)` sockets per Region. `runtimeHandlerOptions()` returns these settings.

`Shed` counts only overload (throttling, `ModelError` 503 or 429, an inference component with no
capacity); other errors, retried or not, count as `Errors`. Overload is retried but does not open a
circuit.

### EKS targets (HTTPS)

A target in the routing item can carry `url` (the full https URL to POST to) and `auth` (`none`,
`mtls`, or `sigv4:<service>` such as `sigv4:vpc-lattice-svcs` or `sigv4:execute-api`). A target with
a `url` is called over HTTPS with Node's `https` module; a target without one still uses
InvokeEndpoint, and one routing item can mix both. The same `invoke()` and `invokeStream()` calls
work: `contentType` and `accept` are sent as headers, and a stream yields one SSE event (up to and
including the blank line) per chunk. Closing a stream drops the connection.

| Option | Meaning |
|---|---|
| `clientCert`, `clientKey` | Client certificate and key files for `mtls`. Default: `XR_CLIENT_CERT` and `XR_CLIENT_KEY`. |
| `credentials` | Also used for SigV4 signing (default: the AWS default chain). The body hash goes in `x-amz-content-sha256`; the Region is the target's Region. |
| `caFile` | Trust this CA file in addition to the system roots (tests, private CAs). |
| `httpFactory` | `(target) => { post, stream }`, for tests. |

Reading the client certificate and key from files named in environment variables is for ease of use
only. Real deployments should keep tokens, private keys and certificates in AWS Secrets Manager and
load them at start (for example with the AWS Secrets and Configuration Provider for the Kubernetes
Secrets Store CSI Driver, or a Secrets Manager call at start-up).

Timeouts are 2 s to connect and 120 s without a response or socket activity. HTTP statuses map onto
the rules above: 429 and 503 are overload (retried elsewhere, they do not open a circuit); 502 is retried
and counts as a failure; 504 and other 5xx are not retried and count; 4xx, 401 and 403 are not
retried and do not count. A refused or timed-out connection is retried; a timeout or reset after the
request was sent is not.

The routing item is read with a 2 s connect timeout, a 5 s request timeout and at most 2 attempts.
If the read fails, or the item has no valid `updated_at`, the router keeps the last route and tries
again after `refreshSeconds`; concurrent requests share one read. A kept route still falls back to
home once it is older than `staleSeconds`.
