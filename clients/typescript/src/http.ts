// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
/**
 * HTTP transport for EKS targets: a TypeScript port of xr_overflow.http_transport.
 *
 * POSTs to an OpenAI-compatible server over HTTPS (Node's `https`, one connection per request, 2 s
 * connect timeout, 120 s request and socket-inactivity timeouts), signs with SigV4 when the target
 * says so ("sigv4:vpc-lattice-svcs", "sigv4:execute-api"), presents a client certificate for mTLS,
 * and turns failures into errors the router's `retryable`, `overloaded` and `circuitOutcome` already
 * understand:
 *
 *   429, 503            ModelError + OriginalStatusCode: shed, retried elsewhere, neutral for the circuit
 *   424                 SageMaker runtime wrapping a HyperPod model's error: ModelError with the model's
 *                       own status parsed from the message ("server error (503)"), 500 if absent
 *   502                 InternalDependencyException: retried elsewhere, counts as a failure
 *   504                 GatewayTimeout: the model may have run, not retried, counts
 *   other 5xx           ModelError: not retried, counts
 *   401, 403            AccessDeniedException: not retried, neutral
 *   other 4xx           ValidationError: not retried, neutral
 *   connect failures    ECONNREFUSED, ENOTFOUND, ... or ETIMEDOUT with syscall "connect": retried, count
 *   after the request   TimeoutError (ETIMEDOUT) or ECONNRESET: not retried, count
 */
import { createHash, createHmac } from "node:crypto";
import { readFileSync } from "node:fs";
import tls from "node:tls";
import https from "node:https";
import type { IncomingMessage } from "node:http";
import type { AwsCredentialIdentity, AwsCredentialIdentityProvider } from "@smithy/types";

export const CONNECT_TIMEOUT_MS = 2000;
export const REQUEST_TIMEOUT_MS = 120000;

export interface HttpTargetOptions {
  url: string; region: string; auth?: string;
  credentials?: AwsCredentialIdentity | AwsCredentialIdentityProvider;  // SigV4 only; default: the AWS default chain
  clientCert?: string; clientKey?: string;  // file paths; default env XR_CLIENT_CERT / XR_CLIENT_KEY
  caFile?: string;                          // trust this CA file instead of the system roots (tests, private CAs)
  connectTimeoutMs?: number; timeoutMs?: number;
}

export interface HttpResponse { status: number; headers: Record<string, string>; body: Uint8Array }
export interface HttpStream {
  contentType?: string;
  events: AsyncGenerator<{ PayloadPart: { Bytes: Uint8Array } }, void, undefined>;
  close(): void;
}
/** What the router needs from an HTTP target; tests inject fakes. */
export interface HttpTargetLike {
  post(body: Uint8Array, contentType?: string, accept?: string): Promise<HttpResponse>;
  stream(body: Uint8Array, contentType?: string, accept?: string, signal?: AbortSignal): Promise<HttpStream>;
}

/** A non-2xx response, shaped like an SDK service exception so the router's classifiers apply. */
export function httpError(status: number, body: Uint8Array | string, url: string): Error {
  const text = (typeof body === "string" ? body : Buffer.from(body).toString("utf8")).slice(0, 300);
  let name: string;
  let original = status;
  if (status === 424) {  // SageMaker runtime in front of a HyperPod model: the model's status is in the text
    name = "ModelError";
    const m = /server error \((\d{3})\)/.exec(text);
    original = m ? Number(m[1]) : 500;
  } else if (status === 429 || status === 503) name = "ModelError";  // shed (bounded queue, a gateway's 429)
  else if (status === 502) name = "InternalDependencyException";  // no healthy pod: retry elsewhere, counts
  else if (status === 504) name = "GatewayTimeout";  // the model may have run: not retried, counts
  else if (status >= 500) name = "ModelError";
  else if (status === 401 || status === 403) name = "AccessDeniedException";
  else name = "ValidationError";
  return Object.assign(new Error(`HTTP ${status} from ${displayUrl(url)}: ${text}`),
    { name, $metadata: { httpStatusCode: status }, $fault: status >= 500 || status === 424 ? "server" : "client", OriginalStatusCode: original });
}

// A query string can carry a secret; leave it out of error messages.
function displayUrl(url: string): string { try { const u = new URL(url); return u.origin + u.pathname; } catch { return url; } }

function timeoutError(message: string, connect: boolean): Error {
  return Object.assign(new Error(message), { name: "TimeoutError", code: "ETIMEDOUT", ...(connect ? { syscall: "connect" } : {}) });
}

// A node:crypto SHA-256 in the shape @smithy/signature-v4 expects (no @aws-crypto dependency).
class Sha256 {
  private chunks: Uint8Array[] = [];
  constructor(private secret?: string | Uint8Array) {}
  update(data: string | Uint8Array) { this.chunks.push(typeof data === "string" ? Buffer.from(data) : data); }
  async digest(): Promise<Uint8Array> {
    const h = this.secret === undefined ? createHash("sha256") : createHmac("sha256", this.secret);
    for (const c of this.chunks) h.update(c);
    return h.digest();
  }
  reset() { this.chunks = []; }
}

export class HttpTarget implements HttpTargetLike {
  readonly url: URL;
  readonly region: string;
  readonly auth: string;
  private tls: https.RequestOptions = {};
  private signer?: Promise<{ sign(req: any): Promise<any> }>;
  private connectTimeoutMs: number;
  private timeoutMs: number;

  constructor(private o: HttpTargetOptions) {
    this.url = new URL(o.url);
    if (this.url.protocol !== "https:") throw new Error(`EKS target must be https: ${displayUrl(o.url)}`);
    this.region = o.region;
    this.auth = o.auth ?? "none";
    this.connectTimeoutMs = o.connectTimeoutMs ?? CONNECT_TIMEOUT_MS;
    this.timeoutMs = o.timeoutMs ?? REQUEST_TIMEOUT_MS;
    // The CA file is added to the system roots, not substituted for them: a routing item may mix a Region behind
    // a public certificate (VPC Lattice, API Gateway) with one behind a private or test certificate.
    if (o.caFile) this.tls.ca = [...tls.rootCertificates, readFileSync(o.caFile, "utf8")];
    const cert = o.clientCert ?? process.env.XR_CLIENT_CERT, key = o.clientKey ?? process.env.XR_CLIENT_KEY;
    if (cert && key) { this.tls.cert = readFileSync(cert); this.tls.key = readFileSync(key); }  // harmless if the server does not ask
    else if (this.auth === "mtls") throw new Error("auth 'mtls' needs clientCert and clientKey (or XR_CLIENT_CERT and XR_CLIENT_KEY)");
    if (this.auth.startsWith("sigv4:") && !this.auth.slice(6)) throw new Error("auth 'sigv4:<service>' needs a service name");
  }

  async post(body: Uint8Array, contentType = "application/json", accept = "application/json"): Promise<HttpResponse> {
    const { res, state } = await this.open(body, contentType, accept);
    const status = res.statusCode ?? 0;
    const data = await readAll(res, state);
    if (status >= 400) throw httpError(status, data, this.o.url);
    return { status, headers: flatten(res), body: data };
  }

  async stream(body: Uint8Array, contentType = "application/json", accept = "text/event-stream", signal?: AbortSignal): Promise<HttpStream> {
    // A SageMaker runtime URL (a HyperPod model's endpoint, or any endpoint addressed by URL): /invocations returns
    // a stream whole once the model has finished (rounds 19 and 25); the response-stream API sends it as it is
    // produced, framed as an AWS event stream. Streams go there.
    const eventStream = this.auth === "sigv4:sagemaker" && this.url.pathname.endsWith("/invocations");
    const { res, req, state } = await this.open(body, contentType, accept, signal, eventStream ? this.url.pathname + "-response-stream" : undefined);
    const status = res.statusCode ?? 0;
    if (status >= 400) throw httpError(status, await readAll(res, state), this.o.url);
    const close = () => { req.destroy(); };
    const framed = eventStream || (flatten(res)["content-type"] ?? "").includes("vnd.amazon.eventstream");
    const url = this.o.url;
    const events = async function* (): AsyncGenerator<{ PayloadPart: { Bytes: Uint8Array } }, void, undefined> {
      let buf = Buffer.alloc(0);
      try {
        for await (const chunk of res as AsyncIterable<Buffer>) {
          buf = Buffer.concat([buf, chunk]);
          if (framed) {
            // Frame: total length (4), headers length (4), prelude CRC (4), headers, payload, message CRC (4).
            while (buf.length >= 12 && buf.length >= buf.readUInt32BE(0)) {
              const total = buf.readUInt32BE(0), hlen = buf.readUInt32BE(4);
              const headers = eventHeaders(buf.subarray(12, 12 + hlen)), payload = buf.subarray(12 + hlen, total - 4);
              buf = buf.subarray(total);
              if (headers[":message-type"] === "exception" || headers[":message-type"] === "error") {
                throw httpError(500, payload.length ? payload : (headers[":exception-type"] ?? "StreamError"), `${url} (${headers[":exception-type"] ?? headers[":error-code"] ?? "stream error"})`);
              }
              if (headers[":event-type"] === "PayloadPart" && payload.length) yield { PayloadPart: { Bytes: new Uint8Array(payload) } };
            }
            continue;
          }
          for (let end = eventEnd(buf); end > 0; end = eventEnd(buf)) {  // one SSE event per item, up to the blank line
            yield { PayloadPart: { Bytes: new Uint8Array(buf.subarray(0, end)) } };
            buf = buf.subarray(end);
          }
        }
        if (buf.length && !framed) yield { PayloadPart: { Bytes: new Uint8Array(buf) } };
      } catch (e: any) {
        if (e && e.$metadata) throw e;  // an exception frame from the stream: already shaped as a service error
        throw state.error ?? asTransportError(e);
      } finally {
        close();  // stops the server generating
      }
    }();
    return { contentType: flatten(res)["content-type"], events, close };
  }

  /** Send the request and resolve when the response headers arrive. */
  private async open(body: Uint8Array, contentType: string, accept: string, signal?: AbortSignal, pathOverride?: string) {
    const headers: Record<string, string> = { "Content-Type": contentType, "User-Agent": "xr-overflow-router",
                                              "Content-Length": String(body.length) };
    if (pathOverride) headers["X-Amzn-SageMaker-Accept"] = accept; else headers.Accept = accept;
    if (this.auth.startsWith("sigv4:")) Object.assign(headers, await this.sign(body, headers, pathOverride));
    const state: { error?: Error } = {};
    return new Promise<{ res: IncomingMessage; req: ReturnType<typeof https.request>; state: typeof state }>((resolve, reject) => {
      const u = this.url;
      const req = https.request({ method: "POST", hostname: u.hostname, port: u.port || 443, path: (pathOverride ?? u.pathname) + u.search, headers,
                                  agent: false, ...this.tls });
      const fail = (e: Error) => { state.error ??= e; req.destroy(e); };
      // Connect timeout covers TCP and TLS; the request timeout is the wait for response headers.
      const connectTimer = setTimeout(() => fail(timeoutError(`${displayUrl(this.o.url)} did not establish a connection in ${this.connectTimeoutMs} ms`, true)), this.connectTimeoutMs);
      const headerTimer = setTimeout(() => fail(timeoutError(`no response from ${displayUrl(this.o.url)} in ${this.timeoutMs} ms`, false)), this.timeoutMs);
      req.on("socket", (s) => { s.once("secureConnect", () => clearTimeout(connectTimer)); });
      req.setTimeout(this.timeoutMs, () => fail(timeoutError(`socket to ${displayUrl(this.o.url)} idle for ${this.timeoutMs} ms`, false)));
      const onAbort = () => req.destroy(new Error("aborted"));
      if (signal) { if (signal.aborted) onAbort(); else signal.addEventListener("abort", onAbort, { once: true }); }
      req.on("error", (e) => { clearTimeout(connectTimer); clearTimeout(headerTimer); reject(state.error ?? e); });
      req.on("response", (res) => { clearTimeout(connectTimer); clearTimeout(headerTimer); resolve({ res, req, state }); });
      req.end(body);
    });
  }

  private async sign(body: Uint8Array, headers: Record<string, string>, pathOverride?: string): Promise<Record<string, string>> {
    this.signer ??= (async () => {
      const { SignatureV4 } = await import("@smithy/signature-v4");
      const credentials = this.o.credentials ?? (await import("@aws-sdk/credential-provider-node")).defaultProvider();
      return new SignatureV4({ service: this.auth.slice(6), region: this.region, credentials, sha256: Sha256 as any });
    })();
    const u = this.url;
    const query: Record<string, string> = {};
    u.searchParams.forEach((v, k) => { query[k] = v; });
    // VPC Lattice requires x-amz-content-sha256 and refuses signed payloads: UNSIGNED-PAYLOAD there (round 18);
    // API Gateway accepts the signed hash. The signer takes the header's value as the payload hash.
    const hash = this.auth === "sigv4:vpc-lattice-svcs" ? "UNSIGNED-PAYLOAD" : createHash("sha256").update(body).digest("hex");
    const signed = await (await this.signer).sign({
      method: "POST", protocol: "https:", hostname: u.hostname, port: u.port ? Number(u.port) : undefined, path: pathOverride ?? u.pathname, query,
      headers: { host: u.host, "content-type": headers["Content-Type"], "x-amz-content-sha256": hash }, body });
    const out: Record<string, string> = {};
    for (const [k, v] of Object.entries<string>(signed.headers)) {
      if (["authorization", "x-amz-date", "x-amz-security-token", "x-amz-content-sha256"].includes(k.toLowerCase())) out[k] = v;
    }
    return out;
  }
}

/** String headers of one event-stream frame (name length, name, type 7, value length, value); other types are skipped. */
function eventHeaders(raw: Buffer): Record<string, string> {
  const out: Record<string, string> = {};
  const sizes: Record<number, number> = { 0: 0, 1: 0, 2: 1, 3: 2, 4: 4, 5: 8, 8: 8, 9: 16 };
  let i = 0;
  while (i < raw.length) {
    const n = raw[i];
    const name = raw.subarray(i + 1, i + 1 + n).toString("utf8");
    i += 1 + n;
    const kind = raw[i++];
    if (kind === 6 || kind === 7) {
      const len = raw.readUInt16BE(i);
      if (kind === 7) out[name] = raw.subarray(i + 2, i + 2 + len).toString("utf8");
      i += 2 + len;
    } else {
      i += sizes[kind] ?? 0;
    }
  }
  return out;
}

/** The end (exclusive) of the first complete SSE event in buf, or 0. */
function eventEnd(buf: Buffer): number {
  const lf = buf.indexOf("\n\n"), crlf = buf.indexOf("\r\n\r\n");
  if (lf < 0 && crlf < 0) return 0;
  return lf >= 0 && (crlf < 0 || lf < crlf) ? lf + 2 : crlf + 4;
}

async function readAll(res: IncomingMessage, state: { error?: Error }): Promise<Uint8Array> {
  const parts: Buffer[] = [];
  try {
    for await (const c of res as AsyncIterable<Buffer>) parts.push(c);
  } catch (e) {
    throw state.error ?? asTransportError(e);
  }
  return new Uint8Array(Buffer.concat(parts));
}

// A response cut short without a system error code (for example "aborted") is a dropped connection.
function asTransportError(e: any): Error {
  if (e && !e.code) e.code = "ECONNRESET";
  return e;
}

function flatten(res: IncomingMessage): Record<string, string> {
  const out: Record<string, string> = {};
  for (const [k, v] of Object.entries(res.headers)) if (v !== undefined) out[k] = Array.isArray(v) ? v.join(", ") : v;
  return out;
}
