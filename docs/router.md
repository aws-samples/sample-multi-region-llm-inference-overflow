# The router library

The routing item the controller writes, and how the router uses it for each request. Back to the [README](../README.md).

## Routing table contract

One Amazon DynamoDB item per workload (partition key `workload_id`):

```json
{"workload_id": "chat-eu", "phase": "SPILLING", "reason": "eu-south-2 serving",
 "home": "eu-central-1",
 "targets": {"eu-central-1": {"endpoint": "chat-euc1", "inference_component": "chat-euc1-ic"},
             "eu-south-2":   {"endpoint": "chat-eus2", "inference_component": "chat-eus2-ic"}},
 "weights": {"eu-central-1": 0.8, "eu-north-1": 0, "eu-south-2": 0.2},
 "serving": ["eu-central-1", "eu-south-2"],
 "updated_at": 1793700000.0, "state": "<controller internals, JSON>"}
```

- `weights` is the traffic split.
- `targets` tells a router how to call each Region: an endpoint (and inference component) for
  SageMaker, or `{"kind": "eks", "url": "https://…", "auth": "sigv4:vpc-lattice-svcs"}` for a
  Deployment on EKS, which the router POSTs to over HTTPS (JSON, SSE when streaming). For `auth = "mtls"`
  the router reads a client certificate and key from `Router(..., client_cert=(cert, key))` or the
  `XR_CLIENT_CERT`/`XR_CLIENT_KEY` files. Passing them this way, like the `HF_TOKEN` in the EKS manifests,
  is for ease of use only: real deployments should keep tokens, private keys and certificates in AWS
  Secrets Manager.
- `serving` lists the Regions that have running, version-matched capacity. A router may use them
  for a retry or for spill even when their weight is 0, for example a warm fallback. A cold Region
  appears in `serving` once it has a running copy (for example after a pre-warm), and not while it
  is at zero.

Make the table a global table replicated to every Region where a router runs.

## Use the router

`src/xr_overflow/router.py` is a client library that reads the routing item. It needs boto3 and nothing else.
It runs inside your application's process; moving from a plain `invoke_endpoint` call is described
step by step in [docs/migrating.md](migrating.md). Ports with the same behaviour and test cases:
[TypeScript](../clients/typescript/README.md) (Node.js 20+, AWS SDK for JavaScript v3) and
[Java](../clients/java/README.md) (Java 17+, AWS SDK for Java 2.x). The same calls work for every platform:
for a SageMaker AI Region the router calls `InvokeEndpoint`, for an EKS or HyperPod Region it POSTs to
the Region's `url` with its `auth` ([docs/eks.md](eks.md#entry-points-and-authentication)).

```python
from xr_overflow.router import Router

router = Router("chat-eu", table_name="xr-overflow-state", table_region="eu-central-1",
                max_in_flight=8)                 # per Region, per process; optional
res = router.invoke(payload_bytes, content_type="application/json")
print(res.region, res.retried, res.reason)      # log the serving Region with every request

region, chunks = router.invoke_stream(payload_bytes)   # InvokeEndpointWithResponseStream
for chunk in chunks:
    ...
```

Callers in another account pass a boto3 session with the inference account's invoker role.
The router builds every client from it: `InvokeEndpoint` in each Region, the table read, and
`PutMetricData`. The invoker role needs only `sagemaker:InvokeEndpoint` on the workload's endpoints
and inference components, and `dynamodb:GetItem` on the table (tested in the sandbox: it could
invoke home and overflow, and could not list endpoints).

```python
session = boto3.Session(...)   # e.g. credentials from sts:AssumeRole, refreshed by your code
router = Router("chat-eu", table_name="xr-overflow-state", table_region="eu-central-1", session=session)
```

Without your own code, a profile can do the assuming and refreshing:
`role_arn = <invoker role>`, `credential_source = EcsContainer` (EKS Pod Identity, ECS) or
`Ec2InstanceMetadata`, and `region = <the callers' Region>`. Without `region`, `AssumeRole` goes to
the global `sts.amazonaws.com`, which a VPC without internet cannot reach. From EKS Pod Identity,
the pod's role needs `sts:AssumeRole` **and** `sts:TagSession` on the invoker role, and the invoker
role's trust policy must allow both, because Pod Identity sessions carry session tags (round 12 of
the test report; `infra/eks/check.py` does this).

Per request, the router:

1. **Uses the cached routing item.** It refreshes the item every 10 s by default. If the item is
   older than `stale_seconds` (default 300 s), the router sends 100% of traffic to home. If the
   table can't be read, it keeps the last good item. Only when no item was ever read (the table
   was unreachable from the start, or the item does not exist) does it use `default_home` and
   `default_targets`, 100% home, if you set them; otherwise the request raises `NoRouteError`.
2. **Picks a Region by weight.** It skips Regions with an open circuit: `breaker_failures`
   consecutive failures open it for `breaker_seconds`. Failures are connection errors, read timeouts,
   5xx from the model or the service, whether or not the request could be retried elsewhere. Overload
   (a shed 503 or 429, throttling, SageMaker's own `ServiceUnavailable`, an inference component with no
   capacity) is retried elsewhere but neither counts nor resets the count; only a success resets it. A
   4xx from the model or a validation error says nothing about the Region and is ignored. After
   `breaker_seconds` the circuit is half-open: one request probes the Region; if it succeeds the circuit
   closes, if it fails the circuit re-opens at once. It also skips Regions that already
   have `max_in_flight` requests from this process. If every weighted Region is full, it spills to
   home or another serving Region instead of queueing behind a saturated endpoint.
3. **Retries once in another serving Region, but only when the model certainly didn't run.**

   | Retries | Does not retry |
   |---|---|
   | `ThrottlingException`, `ModelNotReadyException`, `ServiceUnavailable`, `InternalDependencyException`, connection and connect-timeout errors, `ModelError` with original status 429 or 503 (the container shed load), `ValidationError` "Inference Component has no capacity to process this request" (the component is at zero copies) | read timeouts, `ModelError` with any other status, any other `ValidationError`. The request may already have run. Read timeouts and `ModelError` 5xx still count toward the circuit. |

   If no other serving Region exists, the original error is raised. `retry_model_errors=True` adds one
   retry of a `ModelError` 5xx for workloads that can run a request twice (chat completions usually can;
   anything with a side effect cannot). Read timeouts are not retried.
4. **Streams the response.** `invoke_stream` retries only if the stream fails to open. Its
   in-flight slot is held until the stream ends.
5. **Moves traffic away from a Region that fails more than the others** (error failover). The circuit
   above is a per-Region switch for a Region that is down; this handles the Region that is up and wrong:
   a model answering 500 after a bad deploy, a Region with a slow dependency. Over `outlier_window_seconds`
   (60) the router counts each Region's requests and failures (5xx from the model, connection and read
   failures; answers slower than `outlier_slow_seconds` too, when set). A Region with at least
   `outlier_min_requests` (20) requests whose failure rate is at least `outlier_rate` (20%) *and* at least
   `outlier_gap` (15 points) above the healthiest other Region it shares traffic with is an outlier: it keeps
   `outlier_probe_share` (5%) of its weight and the rest goes to the other **serving** Regions (the ones the
   controller reports warm; not a cold one, the router creates no capacity). The probe share doubles each
   window the Region stays clear, so a Region that recovers takes about five minutes to get its full share
   back. Both conditions matter: a model failing in every Region is not an outlier anywhere, and traffic is
   not moved to a Region doing as badly. Shed requests do not count. A circuit that opens is outlier
   evidence as well: when it closes again the Region comes back at the probe share and grows from there,
   rather than taking its full weight at once and tripping again (round 26: a Region failing a third of
   the time otherwise flapped every 30 s, with a burst of errors each time). The state is per process, like the
   circuit; `OutlierShift` is published with the other router metrics. The controller moves capacity on its
   own signals (saturation, capacity failures, an unhealthy home); this moves traffic within what exists.

For queue-aware spill with vLLM, bound the container's queue (for example
`--max-num-queued-reqs`) so a saturated endpoint answers 503 quickly. The router then sends that
request to another Region instead of waiting.

The caller's IAM role needs `dynamodb:GetItem` on the table replica in its Region. For SageMaker AI
Regions it also needs `sagemaker:InvokeEndpoint` (and `sagemaker:InvokeEndpointWithResponseStream` if
you stream) on the endpoint ARNs of every Region in the workload's `allowed_regions`; for EKS and
HyperPod Regions, what the entry point asks for (for example `vpc-lattice-svcs:Invoke` with VPC
Lattice).

The in-flight counts and circuit state live in each process. With many router processes, set
`max_in_flight` to roughly the endpoint's concurrency divided by the number of processes.

**Router metrics (optional).** With `metrics_namespace` set, each router process sends, once a
minute, per Region (dimensions `Workload`, `Region`): `RequestLatency` and `TimeToFirstByte` in
seconds (sent as value/count pairs, so p90 and p99 work), and `Requests`, `Shed`, `Errors`,
`Retries`, `OutlierShift`, `CircuitOpen` and `OutlierActive` counts. Use them in `[workloads.trigger]`, for example
`stat = "p90"` on `RequestLatency`, or as `[workloads.health]` `source = "router"`. This is the latency your callers see, including the network, for any container.
