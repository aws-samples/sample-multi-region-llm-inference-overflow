# Moving your application from `invoke_endpoint` to the router

**The overflow only works for applications that call SageMaker through the router library.** An
application that keeps calling `sagemaker-runtime.invoke_endpoint` directly keeps sending every
request to the home endpoint, whatever the controller decides. This sample does not include or
deploy a caller: the application is yours, and it needs the code change on this page.

## What the router is and where it runs

`xr_overflow.router` is a Python module (`src/xr_overflow/router.py`, boto3 and the standard
library only). It is not a service: it runs **inside your application's process**, on the compute
your application already uses (AWS Lambda, Amazon ECS, Amazon EKS, Amazon EC2, or a container
elsewhere). There is no proxy and no extra network hop. In each process it keeps:

- a cached copy of the workload's routing item, read from the DynamoDB table replica in its Region
  on the first request after 10 s (`refresh_seconds`);
- one SageMaker runtime client, one circuit breaker and one in-flight counter per Region;
- optionally, a once-a-minute `PutMetricData` with what your callers see (latency, time to first
  byte, shed requests, errors).

Each process routes on its own. Fifty containers are fifty routers reading the same item.

The router exists in three languages with the same behaviour and the same test cases:

| Language | Code | Needs |
|---|---|---|
| Python | `src/xr_overflow/router.py` | boto3 |
| TypeScript / Node.js 20+ | [`clients/typescript`](../clients/typescript/README.md) | AWS SDK for JavaScript v3 |
| Java 17+ | [`clients/java`](../clients/java/README.md) | AWS SDK for Java 2.x |

The examples below are Python; each port's README shows the same change in its language. For other
languages, port one of them (about 400 lines) or put a small proxy that uses one of them in front of
SageMaker, which you run and scale yourself.

## The code change

```python
# Before: one Region, one endpoint
import boto3

smr = boto3.client("sagemaker-runtime", region_name="eu-central-1")
r = smr.invoke_endpoint(EndpointName="chat-home", InferenceComponentName="chat-home-ic",
                        Body=payload, ContentType="application/json", Accept="application/json")
body = r["Body"].read()
```

```python
# After: create the router once per process (at start-up, or at module level in Lambda)
from xr_overflow.router import Router

router = Router("chat-eu",                         # the workload id from config.toml
                table_name="xr-overflow-state",
                table_region="eu-central-1",       # the table replica in this caller's Region
                max_in_flight=8)                   # optional admission control, per Region per process

res = router.invoke(payload, content_type="application/json", accept="application/json")
body = res.body
log.info("served by %s (retried=%s, routing=%s)", res.region, res.retried, res.reason)
```

Streaming:

```python
# Before
r = smr.invoke_endpoint_with_response_stream(EndpointName="chat-home", Body=payload,
                                             ContentType="application/json")
for event in r["Body"]:
    if "PayloadPart" in event:
        handle(event["PayloadPart"]["Bytes"])

# After
region, chunks = router.invoke_stream(payload, content_type="application/json")
for chunk in chunks:                               # bytes; the events are unwrapped for you
    handle(chunk)
```

| | Plain `invoke_endpoint` | Router |
|---|---|---|
| Endpoint and Region | named in the call | come from the routing item; the call names only the workload (in `Router(...)`) |
| `InferenceComponentName` | in the call | set per Region from the item |
| `Body`, `ContentType`, `Accept` | keyword arguments | first argument, `content_type=`, `accept=` |
| Other arguments (`CustomAttributes`, `TargetModel`, `TargetVariant`, ...) | keyword arguments | passed through unchanged |
| Response | `r["Body"].read()`, `r["ContentType"]` | `res.body`, `res.content_type`, plus `res.region`, `res.retried`, `res.reason` |
| Streaming | `invoke_endpoint_with_response_stream`, `PayloadPart` events | `invoke_stream()` returns `(region, iterator of bytes)` |
| Errors | `ClientError` from one Region | retryable errors are retried once in another serving Region (below); other errors are raised unchanged; `NoRouteError` when no Region can serve |
| Client lifetime | often one client per call | **one `Router` per process, reused**: it holds the cache, circuit breakers and in-flight counts |

The router refuses `EndpointName`, `InferenceComponentName`, `Body`, `ContentType` and `Accept` as
extra keyword arguments with a `TypeError` before sending anything. Code moved from a plain call
often keeps them, and `EndpointName` would otherwise pin every Region to one endpoint name.

### If your application uses the SageMaker Python SDK

The SageMaker Python SDK (`pip install sagemaker`) calls the same `InvokeEndpoint` API, so its
calls bypass the router in the same way and need the same change. Keep the SDK for what it does
well, building and deploying models; send the requests through the router. The sample itself does
not use the SDK, so its version (v2 or v3) does not matter here.

```python
import json

# Before, SDK v2: a Predictor bound to one endpoint in one Region
from sagemaker.predictor import Predictor
from sagemaker.serializers import JSONSerializer
from sagemaker.deserializers import JSONDeserializer

predictor = Predictor("chat-home", component_name="chat-home-ic",
                      serializer=JSONSerializer(), deserializer=JSONDeserializer())
result = predictor.predict({"messages": messages, "max_tokens": 512})

# Before, SDK v3: the Endpoint resource from sagemaker-core
from sagemaker.core.resources import Endpoint

endpoint = Endpoint.get(endpoint_name="chat-home", region="eu-central-1")
r = endpoint.invoke(body=json.dumps({"messages": messages, "max_tokens": 512}),
                    content_type="application/json", accept="application/json",
                    inference_component_name="chat-home-ic")

# After, either version: serialize yourself, then send through the router
res = router.invoke(json.dumps({"messages": messages, "max_tokens": 512}).encode(),
                    content_type="application/json", accept="application/json")
result = json.loads(res.body)
```

- **Serialization moves into your code.** A `Predictor` serializes the request and deserializes
  the response with the classes you gave it. The router sends bytes and returns bytes, like
  `invoke_endpoint`: encode the request and decode `res.body` yourself, with the same format.
- **Streaming** (`Predictor.predict_stream` in v2, `Endpoint.invoke_with_response_stream` in v3)
  becomes `router.invoke_stream()`, as shown above.
- **Deploying with the SDK still works.** The controller does not care how the home endpoint and
  cold standbys were created (`model.deploy()` in v2, `ModelBuilder` in v3, CloudFormation or the
  console). On-demand standbys are created by the controller from `[workloads.blueprint]`, not by
  the SDK.
- **Asynchronous endpoints** (`AsyncPredictor`, `Endpoint.invoke_async`) are not covered by the
  router, which serves real-time requests only.

## What the router retries, and what your code should still do

The router retries once, in another serving Region, only when the model certainly did not run:
throttling, `ModelNotReadyException`, `ServiceUnavailable`, `InternalDependencyException`,
connection and connect-timeout errors,
`ModelError` with status 429 or 503, and "Inference Component has no capacity". It does **not**
retry read timeouts or other model errors, because the request may already have run.

- If your code already retries SageMaker errors, the router's retry comes first. Keep your own
  retries only for what the router raises, and do not add retries for read timeouts.
- Catch `xr_overflow.router.NoRouteError`: no routing item, no defaults, or no Region left. Treat
  it like the endpoint being unavailable.
- For queue-aware spill with vLLM, bound the container's queue (for example
  `--max-num-queued-reqs`) so a saturated endpoint answers 503 quickly and the router moves the
  request.

## Checklist outside the code

- [ ] **IAM.** The caller's role needs `dynamodb:GetItem` on the table, and
      `sagemaker:InvokeEndpoint` (plus `sagemaker:InvokeEndpointWithResponseStream` if you stream)
      on the endpoints and inference components in **every** Region of the workload, not only home.
- [ ] **Table replica.** Add the caller's Region to the stack's `replica_regions`, and set
      `table_region` to it.
- [ ] **Another account.** Assume the inference account's invoker role and pass the session:
      `Router(..., session=boto3.Session(...))`. The router builds every client from it (tested in
      the sandbox; the invoker role needs only the two permissions above).
- [ ] **Same request everywhere.** Every fallback runs the same model and container, so the payload
      works in any Region. The controller only routes to fallbacks whose `xr:model-version` tag
      matches `model_version`.
- [ ] **Network path to every Region.** The router calls the same public, Regional SageMaker
      Runtime API as the SDK (`runtime.sagemaker.<region>.amazonaws.com` over HTTPS, signed with
      SigV4). It uses no internal or special API. What changes is that your application now needs
      a path to the API in every Region of the workload, not only home:

      | How your application reaches SageMaker today | With the router |
      |---|---|
      | Internet gateway or NAT gateway to the public Regional endpoint | Works for every Region with no change. |
      | Interface VPC endpoint `com.amazonaws.<home>.sagemaker.runtime` with private DNS, no internet path | Calls to home still use it. Its private DNS covers only the home Region's hostname, so calls to the other Regions resolve to their public endpoints and time out. Use `[[caller_networks]]` ([Callers in a VPC without internet access](private-callers.md#callers-in-a-vpc-without-internet-access)): `mode = "private"` deploys an interface endpoint per Region on your Transit Gateway, and the router uses its own DNS name (`endpoint_urls`, no Route 53 zone); `mode = "nat"` deploys a Network Firewall allow list for your NAT gateway. Cross-Region PrivateLink does not list SageMaker Runtime or DynamoDB at the time of writing ([supported services](https://docs.aws.amazon.com/vpc/latest/privatelink/aws-services-cross-region-privatelink-support.html)). |
      | VPC endpoint policies or egress firewalls that allow listed hostnames | Add each fallback Region's `runtime.sagemaker.<region>.amazonaws.com`, and DynamoDB in the router's Region. `mode = "nat"` builds that list as a Network Firewall rule group. |

      Check the result from inside the callers' VPC with `python -m xr_overflow.netcheck`.

      **A SageMaker endpoint "in a VPC" does not change this.** A model's `VpcConfig` (set in
      `CreateModel`) attaches network interfaces in your subnets to the model containers, so the
      container can reach resources in your VPC without the internet ([AWS docs](https://docs.aws.amazon.com/sagemaker/latest/dg/host-vpc.html)).
      It is the container's network, not a way to invoke the endpoint: `InvokeEndpoint` still goes
      to the Regional SageMaker Runtime API, over the public endpoint or an interface VPC endpoint.
      A VPC belongs to one Region, so a fallback whose container needs a VPC needs subnets and
      security groups in its own Region: set them per Region in the blueprint
      ([On-demand endpoints in a VPC](configuration.md#on-demand-endpoints-in-a-vpc)).
      Diagram: [networking](architecture-5-networking.png).
- [ ] **Latency and data residency.** The router itself adds no hop and no measurable time
      ([latency.md](latency.md)). Some requests are now served from another Region, within
      `allowed_regions`. Log `res.region` with every request, and check that your latency budget
      allows the extra network distance.
- [ ] **Lambda callers.** Create the router outside the handler so it survives between invocations.
      The routing item is refreshed on the first request after `refresh_seconds`, not by a
      background thread, so an environment that Lambda froze reloads the item before routing. That
      first request pays one DynamoDB `GetItem`. The optional metrics thread pauses while the
      environment is frozen and sends on the next flush. Tested in round 11: the router ran in
      Lambda functions inside a private VPC and a NAT VPC (see the test report). Not tested: long
      freezes between invocations, beyond the minutes between the test's calls.
- [ ] **Many processes.** `max_in_flight` counts per process: set it to about the endpoint's
      concurrency divided by the number of processes.
- [ ] **Metrics (optional).** `metrics_namespace="XrOverflow/Router"` publishes `RequestLatency`,
      `TimeToFirstByte`, `Requests`, `Shed`, `Errors` and `Retries` per Region (needs
      `cloudwatch:PutMetricData`). The controller can use them as a trigger, and the dashboard shows
      them.

## Rolling it out

1. Deploy the controller in dry run. Routers then see 100% home, so switching a caller to the
   router changes nothing yet. Check that `res.region` is home for every call.
2. Move callers one service at a time, and watch their errors and latency.
3. Turn the controller live (`-c dry_run=false`) once every caller of the workload uses the router.
   A caller left on the plain SDK keeps loading home during a spill, so the spill relieves less.

All router options are in [Use the router](router.md#use-the-router).
