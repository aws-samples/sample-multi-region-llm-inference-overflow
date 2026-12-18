// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
// EKS targets: the same cases as tests/test_http_transport.py. Fakes for routing, a local HTTPS server for the socket path.
import { test, before, after } from "node:test";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";
import https from "node:https";
import type { AddressInfo } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { HttpTarget, httpError, type HttpTargetLike } from "../src/http.js";
import { Router, circuitOutcome, overloaded, retryable, type Target } from "../src/router.js";

const NOW = 1_000_000;
const BODY = new TextEncoder().encode("{}");
const enc = (s: string) => new TextEncoder().encode(s);
const dec = (b: Uint8Array) => new TextDecoder().decode(b);

function item(weights: Record<string, number>, serving = ["eu-central-1", "eu-north-1"]) {
  return {
    workload_id: "llm", home: "eu-central-1", reason: "test", updated_at: NOW, weights, serving,
    targets: { "eu-central-1": { kind: "eks", url: "https://euc1.example/v1/chat/completions", auth: "none", endpoint: "gemma" },
               "eu-north-1": { kind: "eks", url: "https://eun1.example/v1/chat/completions", auth: "sigv4:vpc-lattice-svcs", endpoint: "gemma" },
               "eu-west-1": { endpoint: "sm-euw1" } },
  };
}

type Script = Record<string, Error | Uint8Array[] | undefined>;

class FakeHttp implements HttpTargetLike {
  calls: { contentType?: string; accept?: string; stream: boolean }[] = [];
  closed = false;
  constructor(readonly target: Target, readonly script: Script) {}
  async post(_body: Uint8Array, contentType?: string, accept?: string) {
    this.calls.push({ contentType, accept, stream: false });
    const o = this.script[this.target.region];
    if (o instanceof Error) throw o;
    return { status: 200, headers: { "content-type": "application/json" }, body: enc(`ok-${this.target.region}`) };
  }
  async stream(_body: Uint8Array, contentType?: string, accept?: string) {
    this.calls.push({ contentType, accept, stream: true });
    const o = this.script[this.target.region];
    if (o instanceof Error) throw o;
    const chunks = o ?? [enc("data: a\n\n"), enc("data: [DONE]\n\n")];
    const self = this;
    async function* events() { for (const c of chunks) yield { PayloadPart: { Bytes: c } }; }
    return { contentType: "text/event-stream", events: events(), close() { self.closed = true; } };
  }
}

function makeRouter(routingItem: any, script: Script = {}, extra: Record<string, unknown> = {}) {
  const fakes: Record<string, FakeHttp> = {};
  const sm: any[] = [];
  const r = new Router({ workloadId: "llm", tableName: "t", tableRegion: "eu-central-1",
    httpFactory: (t) => (fakes[t.region] = new FakeHttp(t, script)),
    clientFactory: () => ({ async send(cmd: any) { sm.push(cmd.input); return { Body: enc("ok-sm"), ContentType: "application/json" }; } }),
    loadItem: async () => routingItem, clock: () => NOW, endpointUrls: {}, ...extra });
  const health = (region: string) => (r as any).health.get(region);
  return { r, fakes, sm, health };
}

test("status classification", () => {
  // status: [retried, circuit]
  const cases: Record<number, [boolean, string]> = {
    503: [true, "neutral"], 429: [true, "neutral"], 502: [true, "failed"], 504: [false, "failed"],
    500: [false, "failed"], 400: [false, "neutral"], 403: [false, "neutral"], 401: [false, "neutral"] };
  for (const [status, [retry, circuit]] of Object.entries(cases)) {
    const e = httpError(Number(status), "x", "https://h/v1");
    assert.equal(retryable(e), retry, `retryable ${status}`);
    assert.equal(circuitOutcome(e), circuit, `circuit ${status}`);
  }
  assert.ok(overloaded(httpError(503, "", "u")));
  assert.ok(!overloaded(httpError(502, "", "u")));
  assert.equal(httpError(403, "", "u").name, "AccessDeniedException");
  assert.equal(httpError(504, "", "u").name, "GatewayTimeout");
  assert.ok(!httpError(500, "", "https://h/v1?token=secret").message.includes("secret"));
  // Round 19: SageMaker runtime in front of a HyperPod model answers 424 and names the model's status
  const shed = httpError(424, '{"ErrorCode":"INTERNAL_FAILURE_FROM_MODEL","Message":"Received server error (503) from primary"}', "u");
  assert.equal(shed.name, "ModelError"); assert.ok(retryable(shed) && overloaded(shed)); assert.equal(circuitOutcome(shed), "neutral");
  const broken = httpError(424, '{"Message":"Received server error (500) from primary"}', "u");
  assert.ok(!retryable(broken)); assert.equal(circuitOutcome(broken), "failed");
  assert.equal((httpError(424, "no status here", "u") as any).OriginalStatusCode, 500);
});

test("transport errors: connect failures retried, failures after the request are not", () => {
  const connectTimeout = Object.assign(new Error("x"), { name: "TimeoutError", code: "ETIMEDOUT", syscall: "connect" });
  const socketTimeout = Object.assign(new Error("x"), { name: "TimeoutError", code: "ETIMEDOUT" });
  const reset = Object.assign(new Error("x"), { code: "ECONNRESET" });
  for (const code of ["ECONNREFUSED", "ENOTFOUND"]) assert.ok(retryable(Object.assign(new Error("x"), { code })));
  assert.ok(retryable(connectTimeout));
  assert.ok(!retryable(socketTimeout));
  assert.ok(!retryable(reset));
  for (const e of [connectTimeout, socketTimeout, reset, Object.assign(new Error("x"), { code: "ECONNREFUSED" })]) {
    assert.equal(circuitOutcome(e), "failed");
  }
});

test("an EKS and a SageMaker Region in one item", async () => {
  const { r, fakes, sm } = makeRouter(item({ "eu-central-1": 0.5, "eu-west-1": 0.5 }), {}, { rng: (() => { let i = 0; return () => (i++ % 2 ? 0.9 : 0.1); })() });
  const seen = new Set<string>();
  for (let i = 0; i < 10; i++) seen.add((await r.invoke(BODY)).region);
  assert.deepEqual([...seen].sort(), ["eu-central-1", "eu-west-1"]);
  assert.ok(fakes["eu-central-1"].calls.length > 0 && sm.length > 0);
  assert.equal(sm[0].EndpointName, "sm-euw1");
});

test("target url and auth are parsed", async () => {
  const { r, fakes } = makeRouter(item({ "eu-north-1": 1 }));
  await r.invoke(BODY);
  assert.equal(fakes["eu-north-1"].target.url, "https://eun1.example/v1/chat/completions");
  assert.equal(fakes["eu-north-1"].target.auth, "sigv4:vpc-lattice-svcs");
});

test("a shed 503 is retried elsewhere and does not open the circuit", async () => {
  const { r, fakes, health } = makeRouter(item({ "eu-central-1": 1 }), { "eu-central-1": httpError(503, "queue full", "u") }, { breakerFailures: 2 });
  for (let i = 0; i < 5; i++) {
    const res = await r.invoke(BODY);
    assert.deepEqual([res.region, res.retried], ["eu-north-1", true]);
  }
  assert.equal(health("eu-central-1").openUntil, 0);
  assert.equal(fakes["eu-central-1"].calls.length, 5);
});

test("a 502 is retried and opens the circuit after breakerFailures", async () => {
  const { r, fakes, health } = makeRouter(item({ "eu-central-1": 1 }), { "eu-central-1": httpError(502, "no healthy upstream", "u") }, { breakerFailures: 2 });
  await r.invoke(BODY); await r.invoke(BODY);
  assert.ok(health("eu-central-1").openUntil > NOW);
  assert.equal((await r.invoke(BODY)).region, "eu-north-1");
  assert.equal(fakes["eu-central-1"].calls.length, 2);
});

test("a 500 reaches the caller and counts", async () => {
  const { r, health } = makeRouter(item({ "eu-central-1": 1 }), { "eu-central-1": httpError(500, "boom", "u") }, { breakerFailures: 3 });
  for (let i = 0; i < 3; i++) await assert.rejects(r.invoke(BODY), (e: any) => e.OriginalStatusCode === 500);
  assert.ok(health("eu-central-1").openUntil > NOW);
  assert.equal((await r.invoke(BODY)).region, "eu-north-1");
});

test("stream events flow and an early close releases the slot", async () => {
  const { r, fakes, health } = makeRouter(item({ "eu-central-1": 1 }), { "eu-central-1": [enc('data: {"x":1}\n\n'), enc("data: [DONE]\n\n")] }, { maxInFlight: 1 });
  const s = await r.invokeStream(BODY);
  assert.deepEqual([s.region, s.contentType], ["eu-central-1", "text/event-stream"]);
  assert.equal(health("eu-central-1").inFlight, 1);
  const out: string[] = [];
  for await (const c of s.chunks) out.push(dec(c));
  assert.deepEqual(out, ['data: {"x":1}\n\n', "data: [DONE]\n\n"]);
  assert.equal(health("eu-central-1").inFlight, 0);
  assert.equal(fakes["eu-central-1"].calls[0].accept, undefined);  // HttpTarget defaults Accept to text/event-stream

  const s2 = await r.invokeStream(BODY);
  await s2.chunks.next();
  await s2.close();
  assert.equal(health("eu-central-1").inFlight, 0);
  assert.equal(health("eu-central-1").failures, 0);
});

test("a stream that fails to open is retried", async () => {
  const refused = Object.assign(new Error("refused"), { code: "ECONNREFUSED" });
  const { r } = makeRouter(item({ "eu-central-1": 1 }), { "eu-central-1": refused });
  const s = await r.invokeStream(BODY);
  assert.deepEqual([s.region, s.retried], ["eu-north-1", true]);
  let n = 0; for await (const _ of s.chunks) n++;
  assert.equal(n, 2);
});

test("a changed url builds a new HTTP target", async () => {
  const it = item({ "eu-central-1": 1 });
  const { r, fakes } = makeRouter(it, {}, { refreshSeconds: 0 });
  await r.invoke(BODY);
  const first = fakes["eu-central-1"];
  it.targets["eu-central-1"].url = "https://new.example/v1/chat/completions";
  await r.invoke(BODY);
  assert.notEqual(fakes["eu-central-1"], first);
  assert.equal(fakes["eu-central-1"].target.url, "https://new.example/v1/chat/completions");
});

test("an http:// url and mtls without a certificate are refused", () => {
  assert.throws(() => new HttpTarget({ url: "http://plain.example/v1", region: "eu-central-1" }), /must be https/);
  const saved = [process.env.XR_CLIENT_CERT, process.env.XR_CLIENT_KEY];
  delete process.env.XR_CLIENT_CERT; delete process.env.XR_CLIENT_KEY;
  try { assert.throws(() => new HttpTarget({ url: "https://h.example/v1", region: "eu-central-1", auth: "mtls" }), /mtls/); }
  finally {
    if (saved[0] !== undefined) process.env.XR_CLIENT_CERT = saved[0];
    if (saved[1] !== undefined) process.env.XR_CLIENT_KEY = saved[1];
  }
});

// ---------------------------------------------------------------------- a real HTTPS server

const dir = mkdtempSync(join(process.env.TMPDIR ?? tmpdir(), "xr-http-"));
const crt = join(dir, "s.crt"), key = join(dir, "s.key");
const haveOpenssl = spawnSync("openssl", ["version"]).status === 0 &&
  spawnSync("openssl", ["req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", crt, "-days", "1",
    "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost"]).status === 0;
const seenStream: [string, string][] = [];
/** One AWS event-stream frame (CRCs left at zero: the transport does not check them). */
function esFrame(headers: Record<string, string>, payload = ""): Buffer {
  const h = Buffer.concat(Object.entries(headers).map(([k, v]) => {
    const len = Buffer.alloc(2); len.writeUInt16BE(Buffer.byteLength(v));
    return Buffer.concat([Buffer.from([k.length]), Buffer.from(k), Buffer.from([7]), len, Buffer.from(v)]);
  }));
  const p = Buffer.from(payload), pre = Buffer.alloc(12);
  pre.writeUInt32BE(12 + h.length + p.length + 4, 0); pre.writeUInt32BE(h.length, 4);
  return Buffer.concat([pre, h, p, Buffer.alloc(4)]);
}
let server: https.Server, port = 0;
let serverSawClose: Promise<void> | undefined, markClosed = () => {};
const serverOpts = { skip: !haveOpenssl && "openssl not available" };

before(async () => {
  if (!haveOpenssl) return;
  const { readFileSync } = await import("node:fs");
  server = https.createServer({ cert: readFileSync(crt), key: readFileSync(key) }, (req, res) => {
    const chunks: Buffer[] = [];
    req.on("data", (c) => chunks.push(c));
    req.on("end", () => {
      const body = Buffer.concat(chunks).toString();
      if (req.url!.endsWith("/shed")) { res.writeHead(503, { "Content-Type": "application/json" }); res.end('{"error":"queue full"}'); return; }
      if (req.url!.endsWith("/invocations-response-stream")) {  // SageMaker's response-stream API: AWS event-stream frames
        seenStream.push([req.url!, String(req.headers["x-amzn-sagemaker-accept"])]);
        res.writeHead(200, { "Content-Type": "application/vnd.amazon.eventstream" });
        const part = { ":message-type": "event", ":event-type": "PayloadPart" };
        const f0 = esFrame(part, 'data: {"i": 0}\n\n'), f1 = esFrame(part, 'data: {"i": 1}\n\n');
        res.write(Buffer.concat([f0, f1.subarray(0, 7)]));  // a frame split across writes
        setTimeout(() => {
          res.write(f1.subarray(7));
          if (req.url!.includes("boom")) res.write(esFrame({ ":message-type": "exception", ":exception-type": "ModelStreamError" }, '{"Message":"model died"}'));
          res.end();
        }, 20);
        return;
      }
      if (req.url!.endsWith("/hang")) return;  // never answers
      if (req.url!.endsWith("/forever")) {
        res.writeHead(200, { "Content-Type": "text/event-stream" });
        res.on("close", markClosed);
        const t = setInterval(() => res.write("data: tick\n\n"), 10);
        res.on("close", () => clearInterval(t));
        return;
      }
      if (req.headers.accept === "text/event-stream") {
        res.writeHead(200, { "Content-Type": "text/event-stream" });
        res.write('data: {"i": 0}\n');  // an event split across writes
        setTimeout(() => { res.write("\ndata: {\"i\": 1}\n\n"); res.end("data: [DONE]\n\n"); }, 20);
        return;
      }
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ echo: body, headers: req.headers }));
    });
  });
  await new Promise<void>((ok) => server.listen(0, "127.0.0.1", ok));
  port = (server.address() as AddressInfo).port;
});
after(async () => {
  server?.closeAllConnections();
  await new Promise<void>((ok) => (server ? server.close(() => ok()) : ok()));
  rmSync(dir, { recursive: true, force: true });
});

const base = () => `https://localhost:${port}`;
const target = (path = "/v1/chat/completions", extra: Record<string, unknown> = {}) =>
  new HttpTarget({ url: base() + path, region: "eu-central-1", auth: "none", caFile: crt, ...extra });

test("real server: POST and SSE events", serverOpts, async () => {
  const res = await target().post(enc('{"model":"m"}'));
  assert.equal(res.status, 200);
  assert.equal(res.headers["content-type"], "application/json");
  assert.equal(JSON.parse(dec(res.body)).echo, '{"model":"m"}');
  const s = await target().stream(enc('{"stream":true}'));
  assert.equal(s.contentType, "text/event-stream");
  const events: string[] = [];
  for await (const e of s.events) events.push(dec(e.PayloadPart.Bytes));
  assert.deepEqual(events, ['data: {"i": 0}\n\n', 'data: {"i": 1}\n\n', "data: [DONE]\n\n"]);
});

test("real server: a SageMaker runtime URL streams through the response-stream API", serverOpts, async () => {
  const credentials = { accessKeyId: "AKIAEXAMPLE", secretAccessKey: "EXAMPLE".repeat(5) };  // pragma: allowlist secret (fake test credentials)
  const sm = (name: string) => new HttpTarget({ url: `${base()}/endpoints/${name}/invocations`, region: "eu-central-1",
                                                auth: "sigv4:sagemaker", caFile: crt, credentials });
  const s = await sm("m").stream(enc('{"stream":true}'));
  assert.equal(s.contentType, "application/vnd.amazon.eventstream");
  const events: string[] = [];
  for await (const e of s.events) events.push(dec(e.PayloadPart.Bytes));
  assert.deepEqual(events, ['data: {"i": 0}\n\n', 'data: {"i": 1}\n\n']);
  assert.deepEqual(seenStream[0], ["/endpoints/m/invocations-response-stream", "text/event-stream"]);
  const res = await sm("m").post(enc('{"x":1}'));  // not a stream: the plain path
  assert.equal(JSON.parse(dec(res.body)).echo, '{"x":1}');
  const bad = await sm("boom").stream(enc('{"stream":true}'));
  await assert.rejects((async () => { for await (const _ of bad.events) { /* drain */ } })(),
    (e: any) => e.name === "ModelError" && e.OriginalStatusCode === 500 && /ModelStreamError/.test(e.message));
});

test("real server: 503 is an overload error, refused connection is retryable", serverOpts, async () => {
  await assert.rejects(target("/v1/shed").post(BODY), (e: any) => overloaded(e) && retryable(e) && e.OriginalStatusCode === 503);
  const gone = new HttpTarget({ url: "https://127.0.0.1:1/v1", region: "eu-central-1" });
  await assert.rejects(gone.post(BODY), (e: any) => e.code === "ECONNREFUSED" && retryable(e) && circuitOutcome(e) === "failed");
});

test("real server: a silent server times out after the request was sent and is not retried", serverOpts, async () => {
  await assert.rejects(target("/v1/hang", { timeoutMs: 150 }).post(BODY),
    (e: any) => e.name === "TimeoutError" && !retryable(e) && circuitOutcome(e) === "failed");
});

test("real server: closing a stream destroys the connection", serverOpts, async () => {
  serverSawClose = new Promise<void>((ok) => { markClosed = ok; });
  const s = await target("/v1/forever").stream(BODY);
  await s.events.next();
  s.close();
  await Promise.race([serverSawClose, new Promise((_, no) => setTimeout(() => no(new Error("server never saw the close")), 2000))]);
});

test("real server: SigV4 sends the body hash and the service scope", serverOpts, async () => {
  const t = target("/v1/chat/completions", { auth: "sigv4:vpc-lattice-svcs",
    credentials: { accessKeyId: "AKIAEXAMPLE", secretAccessKey: "secret", sessionToken: "tok" } });  // pragma: allowlist secret (fake test credentials)
  const body = enc('{"model":"m"}');
  const h = JSON.parse(dec((await t.post(body)).body)).headers;
  assert.match(h.authorization, /^AWS4-HMAC-SHA256 Credential=AKIAEXAMPLE\/\d{8}\/eu-central-1\/vpc-lattice-svcs\/aws4_request/);
  assert.match(h.authorization, /x-amz-content-sha256/);
  assert.equal(h["x-amz-content-sha256"], "UNSIGNED-PAYLOAD");  // Lattice refuses signed payloads (round 18)
  assert.equal(h["x-amz-security-token"], "tok");
  const t2 = target("/v1/chat/completions", { auth: "sigv4:execute-api",
    credentials: { accessKeyId: "AKIAEXAMPLE", secretAccessKey: "secret", sessionToken: "tok" } });  // pragma: allowlist secret (fake test credentials)
  const h2 = JSON.parse(dec((await t2.post(body)).body)).headers;
  assert.equal(h2["x-amz-content-sha256"].length, 64);  // API Gateway: the signed body hash
});

test("real server: the router retries from the shedding Region to the other one", serverOpts, async () => {
  const it = { workload_id: "llm", home: "eu-central-1", reason: "t", updated_at: NOW, weights: { "eu-central-1": 1 },
               serving: ["eu-central-1", "eu-north-1"], targets: {
                 "eu-central-1": { url: `${base()}/v1/shed`, auth: "none", endpoint: "a" },
                 "eu-north-1": { url: `${base()}/v1/chat/completions`, auth: "none", endpoint: "b" } } };
  const r = new Router({ workloadId: "llm", tableName: "t", tableRegion: "eu-central-1", loadItem: async () => it,
    clock: () => NOW, caFile: crt, endpointUrls: {} });
  const res = await r.invoke(BODY);
  assert.deepEqual([res.region, res.retried], ["eu-north-1", true]);
  const s = await r.invokeStream(enc('{"stream":true}'));
  assert.equal(s.region, "eu-north-1");
  let n = 0; for await (const _ of s.chunks) n++;
  assert.equal(n, 3);
  await r.close();
});
