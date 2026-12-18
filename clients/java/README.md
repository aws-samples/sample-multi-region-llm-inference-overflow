# Router for Java

A port of [`xr_overflow.router`](../../src/xr_overflow/router.py) for Java 17 or later, on the AWS SDK
for Java 2.x. It behaves like the Python router: same routing item, weights, circuit breaker,
admission control (`maxInFlight`), stale-item fallback, retry rules and metrics. The tests in
`src/test/java/.../RouterTest.java` are the cases of `tests/test_router.py`. What the router does and
why is in [Use the router](../../docs/router.md#use-the-router) and [docs/migrating.md](../../docs/migrating.md).

## Build and test

```bash
cd clients/java
mvn test        # runs the tests against a fake transport (no AWS access)
```

The tests print `SLF4J: Failed to load class "org.slf4j.impl.StaticLoggerBinder"` once: the SDK logs
through SLF4J and the project has no binding. It is harmless; your application's binding (slf4j-simple,
logback) replaces it.

Copy `Router.java` into your application, or `mvn install` this directory and depend on
`com.amazonaws.samples:xr-overflow-router`. It uses the SDK's `sagemakerruntime`, `dynamodb` and
`cloudwatch` modules, the Apache HTTP client for `invoke`, DynamoDB and CloudWatch, and the Netty client for
`invokeStream`. Every client is built with an explicit HTTP client, so adding another HTTP implementation
(for example `url-connection-client`) to your application does not fail with "multiple HTTP implementations".

## Use

```java
import com.amazonaws.samples.xroverflow.Router;

// Once per process, reused by every thread; close it at shutdown.
Router router = Router.builder()
        .workloadId("chat-eu")                 // the workload id from config.toml
        .tableName("xr-overflow-state")
        .tableRegion("eu-central-1")           // the table replica in this caller's Region
        .maxInFlight(8)                        // optional, per Region per process
        .build();

Router.Result res = router.invoke(payload, Router.Options.json().withAccept("application/json")
        .withCustomize(b -> b.customAttributes("trace=1")));
log.info("served by {} (retried={}, routing={})", res.region(), res.retried(), res.reason());

try (Router.Stream s = router.invokeStream(payload)) {   // InvokeEndpointWithResponseStream
    log.info("{} from {}", s.contentType(), s.region());  // also s.retried(), s.reason()
    for (byte[] chunk : s) handle(chunk);                 // the in-flight slot is released at the end or on close
}
```

A `Router.Stream` is an `Iterable<byte[]>` of payload parts with `region()`, `contentType()`, `retried()`
and `reason()`. It buffers at most 256 unread chunks (`Stream.CAPACITY`) and asks SageMaker for more only
as you read, so a slow reader slows the response instead of filling memory. Close it
(try-with-resources): `close()` before the end cancels the response, so the model stops generating, and
releases the in-flight slot. A stream you do not read holds its slot until you close it. Closing early, or
an interrupted reader, is not a failure: it does not count towards the circuit breaker or the `Errors`
metric. An error in the middle of the stream does both, and is thrown from the iterator.

| Python | Java |
|---|---|
| `Router("chat-eu", table_name=..., table_region=...)` | `Router.builder().workloadId(...).tableName(...).tableRegion(...).build()` |
| `refresh_seconds` (10), `stale_seconds` (300), `max_in_flight` (none), `breaker_failures` (3), `breaker_seconds` (30) | `refreshSeconds`, `staleSeconds`, `maxInFlight`, `breakerFailures`, `breakerSeconds` (same defaults) |
| `outlier_window_seconds` (60), `outlier_min_requests` (20), `outlier_rate` (0.2), `outlier_gap` (0.15), `outlier_probe_share` (0.05), `outlier_slow_seconds` (none), `retry_model_errors` (false) | `outlierWindowSeconds`, `outlierMinRequests`, `outlierRate`, `outlierGap`, `outlierProbeShare`, `outlierSlowSeconds`, `retryModelErrors` (same defaults) |
| `default_targets`, `default_home` | `defaults(home, targets)` |
| `session=boto3.Session(...)` (another account) | `credentialsProvider(...)`, for example an `StsAssumeRoleCredentialsProvider` (add the module `sts`; see below) |
| `endpoint_urls` or `XR_ENDPOINT_URLS` | `endpointUrls(Map)` or `XR_ENDPOINT_URLS` |
| `metrics_namespace` (off), `metrics_region` (table Region), `metrics_interval` (60) | `metricsNamespace`, `metricsRegion` (`tableRegion`), `metricsIntervalSeconds` (60; 0 = call `metrics().flush()` yourself) |
| logging (`logging.getLogger`) | `logger(Router.Log)`; default `java.util.logging` logger `com.amazonaws.samples.xroverflow.Router` |
| extra keyword arguments | `Options.withCustomize(b -> b.customAttributes(...))` (and `withCustomizeStream`); setting `endpointName`, `inferenceComponentName`, `body`, `contentType` or `accept` there throws `IllegalArgumentException` |
| `NoRouteError` | `Router.NoRouteException` |
| `client_cert=(cert, key)`, `XR_CLIENT_CERT`/`XR_CLIENT_KEY` | `clientCert(certPath, keyPath)` or the same variables (PEM; the key must be PKCS#8, `BEGIN PRIVATE KEY`)<!-- pragma: allowlist secret --> |
| `ca_file` | `caFile(path)`: trust these CA certificates in addition to the JDK's (private or test certificates) |
| (tests) `http_factory` | `httpTargetFactory(Function<Target, Router.HttpTarget>)` |

Retries follow the Python rules. SageMaker errors are matched on their error code
(`ThrottlingException`, `ModelNotReadyException`, `ServiceUnavailable`, `InternalDependencyException`,
`ModelError` with original status 429 or 503, `ValidationError` "has no capacity"). Client errors
are retried only when a cause is a `ConnectException`, `UnknownHostException`,
`NoRouteToHostException` or a connect timeout (2 s). A read timeout (120 s) is not retried: the
model may have run. The SDK's own retries are turned off, so each attempt goes where the router
picks.

## EKS targets

A Region in the routing item can have a `url` (and an `auth`) instead of a SageMaker endpoint. The router
then POSTs to that HTTPS URL, with the same body, `Content-Type` and `Accept` (streams ask for
`text/event-stream`), using `java.net.http.HttpClient`: 2 s connect timeout, 120 s request timeout, HTTP/1.1.
Everything else (weights, retry, circuits, `maxInFlight`, metrics) is unchanged, and one item can mix both
kinds of Region.

- `auth` is `none`, `mtls` (a client certificate from `clientCert` or `XR_CLIENT_CERT`/`XR_CLIENT_KEY`) or
  `sigv4:<service>` (for example `vpc-lattice-svcs` or `execute-api`), signed with the router's
  `credentialsProvider` (default chain if none) for the target's Region. Reading the certificate and key
  from files named in environment variables is for ease of use only; real deployments should keep
  tokens, private keys and certificates in AWS Secrets Manager and load them at start.
- A stream delivers one SSE event (up to the blank line) per iteration. Closing it early drops the
  connection, so the server stops generating.
- HTTP status to behaviour: 429 and 503 are overload (retried elsewhere, they do not open the circuit); 502 is
  retried elsewhere and counts as a failure; 504 and other 5xx are not retried and count; 4xx are not
  retried and do not count (401 and 403 are `AccessDeniedException`, other 4xx `ValidationError`).
  A connection that cannot be made (refused, DNS, 2 s timeout, TLS handshake) is retried and counts; a
  timeout or a broken connection after the request was sent is not retried and counts.
- Limit: once a stream is open there is no read timeout between events.

Other behaviour:

- **Admission control.** `maxInFlight` is per Region per process (no limit by default). Each Region's
  HTTP pool (Apache `maxConnections`, Netty `maxConcurrency`) has max(64, `maxInFlight`) connections, so
  the pool is not the tighter limit.
- **Table outage.** A failed read of the routing item keeps the last route (or the defaults) and waits one
  `refreshSeconds` before the next read. The DynamoDB client uses a 2 s connect timeout, a 5 s API call
  timeout and 2 attempts. One warning is logged per outage, and one info line when the table is readable
  again. Circuit opens are logged as warnings, retries at `FINE`.
- **Metrics.** `Shed` counts only overload (`ThrottlingException`, `ModelError` 429 or 503, `ValidationError`
  "has no capacity"). Every other failure, retried or not, counts as `Errors`. Both count in `Requests`.
- **close().** Stops the background flush, waits up to 15 s for a flush that is running, sends what is
  left and closes the SDK clients.

Another account's role: build the STS client with an explicit HTTP client too, and close the provider at
shutdown after the router.

```java
StsClient sts = StsClient.builder().region(Region.of("eu-central-1"))
        .httpClientBuilder(ApacheHttpClient.builder()).build();
var creds = StsAssumeRoleCredentialsProvider.builder().stsClient(sts)
        .refreshRequest(r -> r.roleArn(invokerRoleArn).roleSessionName("xr-router")).build();
Router router = Router.builder().workloadId("chat-eu").tableName("xr-overflow-state")
        .tableRegion("eu-central-1").credentialsProvider(creds).build();
```
