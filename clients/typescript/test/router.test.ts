// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
// The same cases as tests/test_router.py, against fake SageMaker Runtime clients. No AWS access.
import { test } from "node:test";
import assert from "node:assert/strict";
import { setFlagsFromString } from "node:v8";
import { runInNewContext } from "node:vm";
import { NodeHttpHandler } from "@smithy/node-http-handler";
import { NoRouteError, Router, circuitOutcome, endpointUrlsFromEnv, overloaded, retryable, runtimeHandlerOptions,
         type RouterOptions } from "../src/router.js";

const NOW = 1_000_000;

function svcError(name: string, message = "", originalStatus?: number) {
  return Object.assign(new Error(message || name), { name, $metadata: { httpStatusCode: 400 }, $fault: "client",
                                                     ...(originalStatus ? { OriginalStatusCode: originalStatus } : {}) });
}

function item(weights: Record<string, number>, updatedAt = NOW, serving = ["eu-central-1", "eu-south-2"]) {
  return {
    workload_id: "chat-eu", home: "eu-central-1", reason: "test", updated_at: updatedAt, weights, serving,
    targets: { "eu-central-1": { endpoint: "chat-euc1", inference_component: "chat-euc1-ic" },
               "eu-south-2": { endpoint: "chat-eus2", inference_component: "chat-eus2-ic" },
               "eu-north-1": { endpoint: "chat-eun1" } },
  };
}

class FakeRuntime {
  calls: any[] = [];
  hook?: () => Promise<void>;  // a test can make a call wait
  constructor(readonly region: string, readonly script: Record<string, Error | undefined>) {}
  async send(cmd: any) {
    this.calls.push(cmd.input);
    if (this.hook) await this.hook();
    const outcome = this.script[this.region];
    if (outcome) throw outcome;
    if (cmd.constructor.name === "InvokeEndpointWithResponseStreamCommand") {
      async function* body() { yield { PayloadPart: { Bytes: new TextEncoder().encode("a") } };
                               yield { PayloadPart: { Bytes: new TextEncoder().encode("b") } }; }
      return { Body: body(), ContentType: "text/event-stream" };
    }
    return { Body: new TextEncoder().encode(`ok-${this.region}`), ContentType: "application/json" };
  }
}

function makeRouter(routingItem: any, script: Record<string, Error | undefined> = {}, extra: Partial<RouterOptions> = {}) {
  const clients: Record<string, FakeRuntime> = {};
  let seed = 7;
  const rng = () => { seed = (seed * 16807) % 2147483647; return seed / 2147483647; };
  const r = new Router({ workloadId: "chat-eu", tableName: "xr-overflow-state", tableRegion: "eu-central-1",
    clientFactory: (region) => (clients[region] = new FakeRuntime(region, script)),
    loadItem: async () => routingItem, clock: () => NOW, rng, endpointUrls: {}, ...extra });
  return { r, clients };
}

const BODY = new TextEncoder().encode("{}");
const text = (b: Uint8Array) => new TextDecoder().decode(b);

test("weighted split", async () => {
  const { r } = makeRouter(item({ "eu-central-1": 0.8, "eu-south-2": 0.2, "eu-north-1": 0 }));
  const served: Record<string, number> = {};
  for (let i = 0; i < 2000; i++) { const res = await r.invoke(BODY); served[res.region] = (served[res.region] ?? 0) + 1; }
  assert.ok(Math.abs((served["eu-south-2"] ?? 0) / 2000 - 0.2) < 0.03);
  assert.equal(served["eu-north-1"], undefined);
});

test("migration example: arguments, response and stream", async () => {
  const { r, clients } = makeRouter(item({ "eu-central-1": 1 }));
  const res = await r.invoke(new TextEncoder().encode('{"inputs": "hi"}'),
                             { contentType: "application/json", accept: "application/json", extra: { CustomAttributes: "trace=1" } });
  assert.deepEqual([text(res.body), res.region, res.contentType, res.retried], ["ok-eu-central-1", "eu-central-1", "application/json", false]);
  const call = clients["eu-central-1"].calls[0];
  assert.equal(call.EndpointName, "chat-euc1");
  assert.equal(call.InferenceComponentName, "chat-euc1-ic");
  assert.equal(call.Accept, "application/json");
  assert.equal(call.CustomAttributes, "trace=1");
  const s = await r.invokeStream(BODY);
  let out = ""; for await (const c of s.chunks) out += text(c);
  assert.deepEqual([s.region, out], ["eu-central-1", "ab"]);
});

test("arguments kept from a plain call are rejected before sending", async () => {
  const { r, clients } = makeRouter(item({ "eu-central-1": 0.5, "eu-south-2": 0.5 }));
  for (const k of ["EndpointName", "InferenceComponentName", "Body", "ContentType", "Accept"]) {
    await assert.rejects(r.invoke(BODY, { extra: { [k]: "x" } }), /Router sets/);
    await assert.rejects(r.invokeStream(BODY, { extra: { [k]: "x" } }), /Router sets/);
  }
  assert.equal(Object.values(clients).flatMap((c) => c.calls).length, 0);
});

test("endpoint URLs from the environment", () => {
  assert.deepEqual(endpointUrlsFromEnv({ XR_ENDPOINT_URLS: '{"eu-north-1": "https://vpce-1.example"}' }), { "eu-north-1": "https://vpce-1.example" });
  assert.deepEqual(endpointUrlsFromEnv({}), {});
  assert.throws(() => endpointUrlsFromEnv({ XR_ENDPOINT_URLS: '{"eu-north-1": "http://plain"}' }), /XR_ENDPOINT_URLS/);
});

test("retry once when the model did not run", async () => {
  const { r } = makeRouter(item({ "eu-central-1": 1, "eu-south-2": 0 }), { "eu-central-1": svcError("ThrottlingException") });
  const res = await r.invoke(BODY);
  assert.equal(res.retried, true);
  assert.notEqual(res.region, "eu-central-1");
});

test("a container shedding load (503) is retried", async () => {
  const { r } = makeRouter(item({ "eu-central-1": 1 }), { "eu-central-1": svcError("ModelError", "", 503) });
  assert.equal((await r.invoke(BODY)).retried, true);
});

test("a component without capacity is retried", async () => {
  const msg = "Inference Component has no capacity to process this request. ApplicationAutoScaling may be in-progress";
  const { r } = makeRouter(item({ "eu-central-1": 1 }), { "eu-central-1": svcError("ValidationError", msg) });
  const res = await r.invoke(BODY);
  assert.deepEqual([res.retried, res.region], [true, "eu-south-2"]);
});

test("no retry when the model may have run", async () => {
  const requestTimeout = Object.assign(new Error("@smithy/node-http-handler - [ERROR] a request has exceeded the configured 120000 ms requestTimeout."),
                                       { name: "TimeoutError", code: "ETIMEDOUT" });
  for (const err of [requestTimeout, svcError("ModelError", "", 500), svcError("ValidationError")]) {
    const { r, clients } = makeRouter(item({ "eu-central-1": 1 }), { "eu-central-1": err });
    await assert.rejects(r.invoke(BODY));
    assert.deepEqual(Object.keys(clients), ["eu-central-1"], `${err.message} must not be retried`);
  }
});

test("connection errors are retryable, request timeouts are not", () => {
  const connect = Object.assign(new Error("@smithy/node-http-handler - the request socket did not establish a connection with the server within the configured timeout of 2000 ms."), { name: "TimeoutError" });
  const inactivity = Object.assign(new Error("@smithy/node-http-handler - the request socket timed out after 120000 ms of inactivity"), { name: "TimeoutError" });
  assert.equal(retryable(connect), true);
  assert.equal(retryable(Object.assign(new Error("getaddrinfo ENOTFOUND"), { code: "ENOTFOUND" })), true);
  assert.equal(retryable(inactivity), false);
  assert.equal(retryable(new Error("anything else")), false);
});

test("the stream holds its in-flight slot until done", async () => {
  const { r } = makeRouter(item({ "eu-central-1": 1 }), {}, { maxInFlight: 1 });
  const s = await r.invokeStream(BODY);
  // The slot is held: with maxInFlight 1, the next call spills to the other serving Region.
  assert.equal((await r.invoke(BODY)).region, "eu-south-2");
  for await (const _ of s.chunks) { /* drain */ }
  assert.equal((await r.invoke(BODY)).region, "eu-central-1");  // released at the end
});

test("a cold Region is never used for a retry", async () => {
  const { r, clients } = makeRouter(item({ "eu-central-1": 1 }, NOW, ["eu-central-1"]), { "eu-central-1": svcError("ThrottlingException") });
  await assert.rejects(r.invoke(BODY), { name: "ThrottlingException" });
  assert.deepEqual(Object.keys(clients), ["eu-central-1"]);
});

test("a stale item falls back to home", async () => {
  const { r } = makeRouter(item({ "eu-central-1": 0.5, "eu-south-2": 0.5 }, NOW - 3600));
  const regions = new Set<string>();
  for (let i = 0; i < 50; i++) regions.add((await r.invoke(BODY)).region);
  assert.deepEqual([...regions], ["eu-central-1"]);
});

test("admission control spills when home is full", async () => {
  const { r } = makeRouter(item({ "eu-central-1": 1 }), {}, { maxInFlight: 1 });
  const s = await r.invokeStream(BODY);  // one request in flight at home
  assert.equal((await r.invoke(BODY)).region, "eu-south-2");
  for await (const _ of s.chunks) { /* drain */ }
});

test("the circuit opens after repeated failures", async () => {
  const script: Record<string, Error | undefined> = { "eu-central-1": svcError("InternalDependencyException") };
  const { r, clients } = makeRouter(item({ "eu-central-1": 1 }), script, { breakerFailures: 2 });
  await r.invoke(BODY); await r.invoke(BODY);  // each retried elsewhere
  delete script["eu-central-1"];
  const before = clients["eu-central-1"].calls.length;
  for (let i = 0; i < 5; i++) assert.equal((await r.invoke(BODY)).region, "eu-south-2");  // home skipped while open
  assert.equal(clients["eu-central-1"].calls.length, before);
});

test("a missing item uses the defaults, or fails", async () => {
  let { r } = makeRouter(undefined, {}, { defaultHome: "eu-central-1", defaultTargets: { "eu-central-1": { region: "eu-central-1", endpoint: "chat-euc1" } } });
  assert.equal((await r.invoke(BODY)).region, "eu-central-1");
  ({ r } = makeRouter(undefined));
  await assert.rejects(r.invoke(BODY), NoRouteError);
});

test("metrics: latency, shed, retries and time to first byte", async () => {
  const sent: any[] = [];
  const sink = async (d: any[]) => { sent.push(...d); };
  const { r } = makeRouter(item({ "eu-central-1": 1 }), { "eu-central-1": svcError("ThrottlingException") },
                           { metricsNamespace: "XrOverflow/Router", metricsSink: sink, metricsIntervalSeconds: 0 });
  await r.invoke(BODY);
  const { r: r2 } = makeRouter(item({ "eu-central-1": 1 }), {}, { metricsNamespace: "XrOverflow/Router", metricsSink: sink, metricsIntervalSeconds: 0 });
  const s = await r2.invokeStream(BODY); for await (const _ of s.chunks) { /* drain */ }
  const data = [...await r.metrics!.flush(), ...await r2.metrics!.flush()];
  const by = new Map(data.map((d) => [`${d.MetricName}/${d.Dimensions[1].Value}`, d]));
  assert.equal(by.get("Shed/eu-central-1")!.Value, 1);
  assert.equal(by.get("Retries/eu-central-1")!.Value, 1);
  assert.equal(by.get("RequestLatency/eu-south-2")!.Counts!.reduce((a, b) => a + b, 0), 1);
  assert.ok(by.has("TimeToFirstByte/eu-central-1"));
  assert.deepEqual(await r.metrics!.flush(), []);  // counters reset after each flush
  assert.equal(sent.length, data.length);
});

test("overload is retried but never opens the circuit (fix 29)", async () => {
  const noCap = "Inference Component has no capacity to process this request";
  for (const err of [svcError("ModelError", "", 503), svcError("ThrottlingException"), svcError("ValidationError", noCap)]) {
    assert.equal(overloaded(err), true);
    const { r } = makeRouter(item({ "eu-central-1": 1 }), { "eu-central-1": err }, { breakerFailures: 2 });
    for (let i = 0; i < 5; i++) assert.equal((await r.invoke(BODY)).region, "eu-south-2");
  }
  const script: Record<string, Error | undefined> = { "eu-central-1": svcError("ModelError", "", 503) };
  const { r, clients } = makeRouter(item({ "eu-central-1": 1 }), script, { breakerFailures: 2 });
  for (let i = 0; i < 4; i++) await r.invoke(BODY);
  delete script["eu-central-1"];
  const before = clients["eu-central-1"].calls.length;
  assert.equal((await r.invoke(BODY)).region, "eu-central-1");  // home is still tried: no circuit opened
  assert.equal(clients["eu-central-1"].calls.length, before + 1);
  assert.equal(overloaded(svcError("ServiceUnavailable")), true);  // the service's own 503: busy, not broken
  assert.equal(overloaded(svcError("InternalDependencyException")), false);
});

// ---------------------------------------------------------------------- review fixes (A10, A13, C, F)

const metricsOpts = (sink: (d: any[]) => Promise<void> = async () => {}) =>
  ({ metricsNamespace: "XrOverflow/Router", metricsSink: sink, metricsIntervalSeconds: 0 });
const byName = (data: any[]) => new Map(data.map((d) => [`${d.MetricName}/${d.Dimensions[1].Value}`, d]));

test("the circuit closes again after breakerSeconds", async () => {
  let now = NOW;
  const script: Record<string, Error | undefined> = { "eu-central-1": svcError("InternalDependencyException") };
  const { r } = makeRouter(item({ "eu-central-1": 1 }), script, { breakerFailures: 2, breakerSeconds: 30, clock: () => now });
  await r.invoke(BODY); await r.invoke(BODY);
  delete script["eu-central-1"];
  assert.equal((await r.invoke(BODY)).region, "eu-south-2");
  now += 31;
  assert.equal((await r.invoke(BODY)).region, "eu-central-1");
});

test("NoRouteError when every Region's circuit is open", async () => {
  const err = svcError("InternalDependencyException");
  const { r } = makeRouter(item({ "eu-central-1": 1 }), { "eu-central-1": err, "eu-south-2": err }, { breakerFailures: 1 });
  await assert.rejects(r.invoke(BODY), { name: "InternalDependencyException" });  // opens both
  await assert.rejects(r.invoke(BODY), NoRouteError);
});

test("the retry Region failing too is not retried a third time", async () => {
  const err = svcError("ThrottlingException");
  const { r, clients } = makeRouter(item({ "eu-central-1": 1 }, NOW, ["eu-central-1", "eu-south-2", "eu-north-1"]),
                                    { "eu-central-1": err, "eu-south-2": err });
  await assert.rejects(r.invoke(BODY), { name: "ThrottlingException" });
  assert.equal(Object.values(clients).flatMap((c) => c.calls).length, 2);
  assert.equal(clients["eu-north-1"], undefined);
});

test("ModelError 429, ModelNotReady and InternalDependency are retried", async () => {
  for (const err of [svcError("ModelError", "", 429), svcError("ModelNotReadyException"), svcError("InternalDependencyException")]) {
    const { r } = makeRouter(item({ "eu-central-1": 1 }), { "eu-central-1": err });
    const res = await r.invoke(BODY);
    assert.deepEqual([res.retried, res.region], [true, "eu-south-2"], err.name);
  }
  assert.equal(retryable(svcError("ModelError")), false);  // no OriginalStatusCode: the model ran
});

test("an OS-level connect failure is retryable, a request timeout with code ETIMEDOUT is not", () => {
  assert.equal(retryable(Object.assign(new Error("connect ETIMEDOUT"), { code: "ETIMEDOUT", syscall: "connect" })), true);
  assert.equal(retryable(Object.assign(new Error("read ECONNRESET"), { code: "ECONNRESET", syscall: "read", name: "TimeoutError" })), false);
  assert.equal(retryable(Object.assign(new Error("did not establish a connection"), { name: "TimeoutError", code: "ETIMEDOUT" })), false);
});

test("table down: keeps the last route, backs off one interval, one read at a time", async () => {
  let now = NOW, loads = 0, fail = false, release: () => void = () => {};
  const logs: string[] = [];
  const { r } = makeRouter(undefined, {}, { clock: () => now, logger: (m) => logs.push(m), loadItem: async () => {
    loads += 1;
    if (!fail) return item({ "eu-central-1": 0, "eu-south-2": 1 }, NOW);
    await new Promise<void>((res) => { release = res; });
    throw new Error("connect timeout");
  } });
  assert.equal((await r.invoke(BODY)).region, "eu-south-2");
  fail = true; now += 11;
  const pending = Promise.all(Array.from({ length: 5 }, () => r.invoke(BODY)));
  await new Promise((res) => setImmediate(res));
  release();
  for (const res of await pending) assert.equal(res.region, "eu-south-2");  // last route kept
  assert.equal(loads, 2);                                                   // concurrent refreshes shared one read
  now += 5;
  await r.invoke(BODY);
  assert.equal(loads, 2);                                                   // backed off: no read inside the interval
  now += 6;
  const again = r.invoke(BODY);
  await new Promise((res) => setImmediate(res));
  release();
  await again;
  assert.equal(loads, 3);
  assert.equal(logs.filter((m) => m.includes("cannot refresh")).length, 1);  // once per outage
  fail = false; now += 11;
  await r.invoke(BODY);
  assert.ok(logs.some((m) => m.includes("readable again")));
});

test("an item with a missing or invalid updated_at is unreadable: the last route is kept", async () => {
  for (const bad of [undefined, "not-a-number", null]) {
    let now = NOW, current: any = item({ "eu-central-1": 0, "eu-south-2": 1 });
    const { r } = makeRouter(undefined, {}, { clock: () => now, logger: () => {}, loadItem: async () => current });
    assert.equal((await r.invoke(BODY)).region, "eu-south-2");
    current = { ...item({ "eu-central-1": 1, "eu-south-2": 0 }), updated_at: bad };
    now += 11;
    assert.equal((await r.invoke(BODY)).region, "eu-south-2", `updated_at=${bad}`);
    now += 400;  // the kept route goes stale like any other
    assert.equal((await r.invoke(BODY)).region, "eu-central-1");
  }
  const { r } = makeRouter({ ...item({ "eu-central-1": 1 }), updated_at: undefined }, {}, { logger: () => {} });
  await assert.rejects(r.invoke(BODY), NoRouteError);  // nothing to keep and no defaults
});

test("a caller closing a stream early is not a failure", async () => {
  const { r } = makeRouter(item({ "eu-central-1": 1 }), {}, { breakerFailures: 1, maxInFlight: 1, ...metricsOpts() });
  for (let i = 0; i < 3; i++) {
    const s = await r.invokeStream(BODY);
    for await (const _ of s.chunks) break;
  }
  const s = await r.invokeStream(BODY);
  assert.equal(s.region, "eu-central-1");  // no circuit opened, slot released each time
  await s.chunks.next(); await s.chunks.return(undefined);
  const by = byName(await r.metrics!.flush());
  assert.equal(by.get("Requests/eu-central-1")!.Value, 4);
  assert.equal(by.has("Errors/eu-central-1"), false);
});

test("a never-iterated stream releases its slot on close()", async () => {
  const { r } = makeRouter(item({ "eu-central-1": 1 }), {}, { maxInFlight: 1, breakerFailures: 1 });
  const { region, chunks, close, retried, reason, contentType } = await r.invokeStream(BODY);
  assert.deepEqual([region, retried, reason, contentType], ["eu-central-1", false, "test", "text/event-stream"]);
  assert.equal((await r.invoke(BODY)).region, "eu-south-2");
  await close();
  await close();  // idempotent
  assert.deepEqual(await chunks.next(), { done: true, value: undefined });
  assert.equal((await r.invoke(BODY)).region, "eu-central-1");
  {
    await using s = await r.invokeStream(BODY);
    assert.equal(s.region, "eu-central-1");
  }
  assert.equal((await r.invoke(BODY)).region, "eu-central-1");  // released by await using
});

test("a dropped stream is released by the garbage collector", async () => {
  setFlagsFromString("--expose-gc");
  const gc = runInNewContext("gc") as () => void;
  const { r } = makeRouter(item({ "eu-central-1": 1 }), {}, { maxInFlight: 1 });
  await (async () => { await r.invokeStream(BODY); })();  // result dropped unread
  for (let i = 0; i < 10 && (await r.invoke(BODY)).region !== "eu-central-1"; i++) {
    gc(); await new Promise((res) => setTimeout(res, 10));
  }
  assert.equal((await r.invoke(BODY)).region, "eu-central-1");
});

test("a mid-stream error counts against the Region", async () => {
  const { r, clients } = makeRouter(item({ "eu-central-1": 1 }), {}, { breakerFailures: 1, ...metricsOpts() });
  await r.invoke(BODY);  // creates the client
  const broken = (async function* () { yield { PayloadPart: { Bytes: new Uint8Array([1]) } }; throw new Error("stream reset"); })();
  (clients["eu-central-1"] as any).send = async () => ({ Body: broken });
  const s2 = await r.invokeStream(BODY);
  await assert.rejects((async () => { for await (const _ of s2.chunks) { /* read */ } })(), /stream reset/);
  assert.equal((await r.invoke(BODY)).region, "eu-south-2");  // circuit opened by the stream error
  assert.equal(byName(await r.metrics!.flush()).get("Errors/eu-central-1")!.Value, 1);
});

test("Shed counts only overload; other retryable errors count as Errors", async () => {
  const { r } = makeRouter(item({ "eu-central-1": 1 }), { "eu-central-1": svcError("InternalDependencyException") },
                           { ...metricsOpts(), logger: () => {} });
  await r.invoke(BODY);
  const { r: r2 } = makeRouter(item({ "eu-central-1": 1 }), { "eu-central-1": svcError("ModelError", "", 429) }, metricsOpts());
  await r2.invoke(BODY);
  const a = byName(await r.metrics!.flush()), b = byName(await r2.metrics!.flush());
  assert.equal(a.get("Errors/eu-central-1")!.Value, 1);
  assert.equal(a.has("Shed/eu-central-1"), false);
  assert.equal(a.get("Retries/eu-central-1")!.Value, 1);
  assert.equal(b.get("Shed/eu-central-1")!.Value, 1);
  assert.equal(b.has("Errors/eu-central-1"), false);
});

test("retries and opened circuits are logged", async () => {
  const logs: string[] = [];
  const { r } = makeRouter(item({ "eu-central-1": 1 }), { "eu-central-1": svcError("InternalDependencyException") },
                           { breakerFailures: 1, logger: (m) => logs.push(m) });
  await r.invoke(BODY);
  assert.ok(logs.some((m) => m.includes("region=eu-central-1 retryable error InternalDependencyException")));
  assert.ok(logs.some((m) => m.includes("region=eu-central-1 circuit open for 30s")));
});

// ---------------------------------------------------------------------- breaker: half-open probe, what counts

function transportError(name: string, code?: string) {
  const e: any = new Error(name); e.name = name; if (code) e.code = code; return e;
}

test("a half-open circuit lets one probe through; a failed probe re-opens at once, a success closes", async () => {
  let now = NOW;
  const script: Record<string, Error | undefined> = { "eu-central-1": transportError("Error", "ECONNREFUSED") };
  // outlierWindowSeconds 0: the breaker alone (with it on, a closed circuit returns at the probe share, tested below)
  const { r, clients } = makeRouter(item({ "eu-central-1": 1 }), script, { breakerFailures: 3, breakerSeconds: 30, clock: () => now, logger: () => {}, outlierWindowSeconds: 0 });
  for (let i = 0; i < 3; i++) await r.invoke(BODY);
  now += 31;
  assert.equal((await r.invoke(BODY)).region, "eu-south-2");  // the probe failed, retried elsewhere
  assert.equal(clients["eu-central-1"].calls.length, 4);
  for (let i = 0; i < 3; i++) await r.invoke(BODY);
  assert.equal(clients["eu-central-1"].calls.length, 4);  // re-opened by that one failure
  now += 31;
  delete script["eu-central-1"];
  assert.equal((await r.invoke(BODY)).region, "eu-central-1");  // probe succeeded: closed
  for (let i = 0; i < 3; i++) assert.equal((await r.invoke(BODY)).region, "eu-central-1");
});

test("only one request probes a half-open Region at a time", async () => {
  let now = NOW;
  let release!: () => void;
  const gate = new Promise<void>((res) => { release = res; });
  const script: Record<string, Error | undefined> = { "eu-central-1": transportError("Error", "ECONNREFUSED") };
  const { r, clients } = makeRouter(item({ "eu-central-1": 1 }), script, { breakerFailures: 1, breakerSeconds: 30, clock: () => now, logger: () => {}, outlierWindowSeconds: 0 });
  await r.invoke(BODY);
  now += 31;
  delete script["eu-central-1"];
  clients["eu-central-1"].hook = () => gate;  // the probe hangs until released
  const probe = r.invoke(BODY);
  await new Promise((res) => setImmediate(res));
  assert.equal((await r.invoke(BODY)).region, "eu-south-2");  // not a second probe
  release();
  assert.equal((await probe).region, "eu-central-1");
  assert.equal((await r.invoke(BODY)).region, "eu-central-1");  // closed now
});

test("read timeouts, resets and 5xx from the model count toward the circuit even though they are not retried", async () => {
  for (const err of [transportError("TimeoutError", "ETIMEDOUT"), transportError("Error", "ECONNRESET"),
                     svcError("ModelError", "", 500), svcError("ModelError")]) {
    const { r, clients } = makeRouter(item({ "eu-central-1": 1 }), { "eu-central-1": err }, { breakerFailures: 3, logger: () => {} });
    assert.equal(circuitOutcome(err), "failed", err.name);
    for (let i = 0; i < 3; i++) await assert.rejects(r.invoke(BODY));
    assert.equal((await r.invoke(BODY)).region, "eu-south-2", err.name);  // circuit open: home skipped
    assert.equal(clients["eu-central-1"].calls.length, 3);
  }
});

test("the caller's errors and overload are neutral: no count, no reset", async () => {
  for (const err of [svcError("ModelError", "", 400), svcError("ValidationError", "bad body"), svcError("ServiceUnavailable"),
                     svcError("ModelError", "", 503), new Error("local")]) {
    assert.equal(circuitOutcome(err), "neutral", err.name);
  }
  const script: Record<string, Error | undefined> = { "eu-central-1": transportError("Error", "ECONNREFUSED") };
  const { r, clients } = makeRouter(item({ "eu-central-1": 1 }), script, { breakerFailures: 2, logger: () => {} });
  await r.invoke(BODY);  // failure 1
  script["eu-central-1"] = svcError("ModelError", "", 503);
  await r.invoke(BODY);  // shed: neutral, count stays
  script["eu-central-1"] = transportError("Error", "ECONNREFUSED");
  await r.invoke(BODY);  // failure 2: open
  delete script["eu-central-1"];
  assert.equal((await r.invoke(BODY)).region, "eu-south-2");
  assert.equal(clients["eu-central-1"].calls.length, 3);
});

test("close() sends the last metrics", async () => {
  const sent: any[] = [];
  const { r } = makeRouter(item({ "eu-central-1": 1 }), {}, { metricsNamespace: "XrOverflow/Router",
    metricsSink: async (d) => { sent.push(...d); }, metricsIntervalSeconds: 60 });
  await r.invoke(BODY);
  assert.equal(sent.length, 0);
  await r.close();
  assert.equal(byName(sent).get("Requests/eu-central-1")!.Value, 1);
});

test("default SageMaker Runtime handler: socket and request timeouts that throw, pool >= maxInFlight", async () => {
  assert.equal(runtimeHandlerOptions().httpsAgent.maxSockets, 64);
  assert.equal(runtimeHandlerOptions(200).httpsAgent.maxSockets, 200);
  const r = new Router({ workloadId: "chat-eu", tableName: "t", tableRegion: "eu-central-1", endpointUrls: {},
                         loadItem: async () => undefined, maxInFlight: 100 });
  const handler: any = (r as any).client("eu-central-1").config.requestHandler;
  assert.ok(handler instanceof NodeHttpHandler);
  const cfg = await (handler as any).configProvider;  // internal to @smithy/node-http-handler 4.x
  assert.deepEqual([cfg.connectionTimeout, cfg.socketTimeout, cfg.requestTimeout, cfg.throwOnRequestTimeout],
                   [2000, 120000, 120000, true]);
  assert.equal(cfg.httpsAgent.maxSockets, 100);
  await r.close();
});

// ---------------------------------------------------------------- outlier detection (error failover in the router)

async function runN(r: Router, n: number) {
  const regions: string[] = [];
  for (let i = 0; i < n; i++) {
    try { regions.push((await r.invoke(BODY)).region); } catch { regions.push("error"); }
  }
  return regions;
}

function outlierRouter(script: Record<string, Error | undefined>, now: { v: number }, weights: Record<string, number> = { "eu-central-1": 1 },
                       extra: Partial<RouterOptions> = {}) {
  return makeRouter(item(weights), script, { breakerFailures: 1000, staleSeconds: 3600, outlierWindowSeconds: 60,
                                             outlierMinRequests: 10, clock: () => now.v, logger: () => {}, ...extra });
}

test("outlier: a failing home sends most traffic to the serving Region, keeps a probe share, never a cold Region", async () => {
  const now = { v: NOW };
  const script: Record<string, Error | undefined> = { "eu-central-1": svcError("ModelError", "boom", 500) };
  const { r, clients } = outlierRouter(script, now);
  await runN(r, 10);
  assert.equal(clients["eu-central-1"].calls.length, 10);
  const regions = await runN(r, 200);
  assert.ok(regions.filter((x) => x === "eu-south-2").length > 170, regions.slice(0, 20).join(","));
  assert.ok(regions.filter((x) => x === "error").length > 2);
  assert.equal((r as any).h("eu-central-1").shift, 0.05);
  assert.equal(clients["eu-north-1"], undefined);
  await r.close();
});

test("outlier: the share grows back as the window clears", async () => {
  const now = { v: NOW };
  const script: Record<string, Error | undefined> = { "eu-central-1": svcError("ModelError", "boom", 500) };
  const { r } = outlierRouter(script, now);
  await runN(r, 30);
  assert.equal((r as any).h("eu-central-1").shift, 0.05);
  delete script["eu-central-1"];
  now.v += 61; await runN(r, 40);
  assert.equal((r as any).h("eu-central-1").shift, 0.1);
  for (let i = 0; i < 5; i++) { now.v += 61; await runN(r, 40); }
  assert.equal((r as any).h("eu-central-1").shift, 1);
  assert.deepEqual(new Set(await runN(r, 50)), new Set(["eu-central-1"]));
  await r.close();
});

test("outlier: shed requests do not count; everything failing is not an outlier; disabled", async () => {
  const now = { v: NOW };
  const shed: Record<string, Error | undefined> = { "eu-central-1": svcError("ModelError", "busy", 503) };
  const { r: r1 } = outlierRouter(shed, now);
  await runN(r1, 40);
  assert.equal((r1 as any).h("eu-central-1").shift, 1);
  assert.equal((r1 as any).h("eu-central-1").buckets.size, 0);
  await r1.close();
  const both: Record<string, Error | undefined> = { "eu-central-1": svcError("ModelError", "boom", 500), "eu-south-2": svcError("ModelError", "boom", 500) };
  const { r: r2 } = outlierRouter(both, now, { "eu-central-1": 0.5, "eu-south-2": 0.5 });
  await runN(r2, 60);
  assert.equal((r2 as any).h("eu-central-1").shift, 1);
  assert.equal((r2 as any).h("eu-south-2").shift, 1);
  await r2.close();
  const { r: r3 } = outlierRouter({ "eu-central-1": svcError("ModelError", "boom", 500) }, now, { "eu-central-1": 1 }, { outlierWindowSeconds: 0 });
  assert.deepEqual(new Set(await runN(r3, 30)), new Set(["error"]));
  await r3.close();
});

test("retryModelErrors: a 5xx is retried only when opted in; a shed 503 always", async () => {
  const script: Record<string, Error | undefined> = { "eu-central-1": svcError("ModelError", "boom", 500) };
  const { r } = makeRouter(item({ "eu-central-1": 1 }), script, { logger: () => {} });
  await assert.rejects(r.invoke(BODY));
  const { r: r2 } = makeRouter(item({ "eu-central-1": 1 }), script, { retryModelErrors: true, logger: () => {} });
  const res = await r2.invoke(BODY);
  assert.deepEqual([res.region, res.retried], ["eu-south-2", true]);
  script["eu-central-1"] = svcError("ModelError", "busy", 503);
  assert.equal((await r.invoke(BODY)).region, "eu-south-2");
  await r.close(); await r2.close();
});

test("outlier: an opened circuit brings the Region back at the probe share, the half-open probe still goes through", async () => {
  const now = { v: NOW };
  const script: Record<string, Error | undefined> = { "eu-central-1": svcError("ModelError", "boom", 500) };
  const { r, clients } = makeRouter(item({ "eu-central-1": 1 }), script, { breakerFailures: 3, breakerSeconds: 30, staleSeconds: 3600,
                                                                          outlierWindowSeconds: 60, outlierMinRequests: 10, clock: () => now.v, logger: () => {} });
  await runN(r, 3);
  const h = (r as any).h("eu-central-1");
  assert.ok(h.openUntil > NOW);
  assert.equal(h.shift, 0.05);
  delete script["eu-central-1"];
  now.v += 31;
  const before = clients["eu-central-1"].calls.length;
  const regions = await runN(r, 100);
  assert.equal(h.openUntil, 0);
  assert.ok(clients["eu-central-1"].calls.length > before);          // the probe went home
  assert.ok(regions.filter((x) => x === "eu-south-2").length > 85);  // then ~5% home, not 100%
  await r.close();
});
