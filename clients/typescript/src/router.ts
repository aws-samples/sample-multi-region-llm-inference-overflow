// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
/**
 * Client-side router for the multi-Region overflow sample: a TypeScript port of xr_overflow.router.
 *
 *   const router = new Router({ workloadId: "chat-eu", tableName: "xr-overflow-state", tableRegion: "eu-central-1" });
 *   const res = await router.invoke(new TextEncoder().encode(JSON.stringify(payload)));
 *   res.body, res.region, res.retried
 *
 * Per request, as in Python:
 *  1. Use the cached routing item (refreshed on the first request after refreshSeconds; an item
 *     older than staleSeconds, or none, means 100% home).
 *  2. Pick a Region by weight, skipping open circuits and Regions at maxInFlight (per process).
 *  3. Invoke. Retry once in another Region only if the model certainly did not run.
 *
 * Call `close()` at shutdown: it sends the last metrics and frees the HTTP connections.
 */
import { InvokeEndpointCommand, InvokeEndpointWithResponseStreamCommand, SageMakerRuntimeClient } from "@aws-sdk/client-sagemaker-runtime";
import { DynamoDBClient, GetItemCommand } from "@aws-sdk/client-dynamodb";
import { unmarshall } from "@aws-sdk/util-dynamodb";
import { NodeHttpHandler } from "@smithy/node-http-handler";
import { HttpTarget, type HttpTargetLike } from "./http.js";
import type { AwsCredentialIdentity, AwsCredentialIdentityProvider } from "@smithy/types";

/** `url` (https, POSTed to) makes it an EKS target; `auth` is "none", "mtls" or "sigv4:<service>". Without `url`: InvokeEndpoint. */
export interface Target { region: string; endpoint: string; inferenceComponent?: string; url?: string; auth?: string }

export interface InvokeResult {
  body: Uint8Array; region: string; contentType?: string; retried: boolean; reason: string;
}

/**
 * The result of invokeStream. Iterate `chunks`; the in-flight slot is released when the stream ends,
 * when you stop iterating (break, return), or when you call `close()` (also `await using`).
 * Stopping early is not a failure of the Region.
 */
export interface StreamResult {
  region: string; retried: boolean; reason: string; contentType?: string;
  chunks: AsyncGenerator<Uint8Array, void, undefined>;
  close(): Promise<void>;
  [Symbol.asyncDispose](): Promise<void>;
}

/** The subset of a SageMaker Runtime client the router uses; tests pass fakes. */
export interface RuntimeClient { send(command: unknown, options?: { abortSignal?: AbortSignal }): Promise<any>; destroy?(): void }

export interface RouterOptions {
  workloadId: string;
  tableName: string;
  tableRegion: string;
  refreshSeconds?: number;      // default 10
  staleSeconds?: number;        // default 300: older routing items are ignored (100% home)
  maxInFlight?: number;         // per Region, per process; undefined = no admission control
  breakerFailures?: number;     // consecutive failures (connection, read, 5xx) that open a circuit, default 3
  breakerSeconds?: number;      // default 30
  /**
   * Outlier detection (per process): over outlierWindowSeconds (60), a Region with at least outlierMinRequests
   * (20) requests whose failure rate (5xx from the model, connection and read failures, answers slower than
   * outlierSlowSeconds when set) is at least outlierRate (0.2) AND at least outlierGap (0.15) above the best
   * other Region it shares traffic with keeps outlierProbeShare (0.05) of its weight; the rest goes to the other
   * serving Regions. The share doubles back each clear window. outlierWindowSeconds 0 disables it.
   */
  outlierWindowSeconds?: number;
  outlierMinRequests?: number;
  outlierRate?: number;
  outlierGap?: number;
  outlierProbeShare?: number;
  outlierSlowSeconds?: number;
  /** Retry a 5xx from the model once elsewhere. Off by default: the model may have run the request. */
  retryModelErrors?: boolean;
  defaultTargets?: Record<string, Target>;  // used only if the table is unreachable at start
  defaultHome?: string;
  /** Credentials for every AWS call (the Python `session`): for example an assumed invoker role. */
  credentials?: AwsCredentialIdentity | AwsCredentialIdentityProvider;
  /** Per-Region SageMaker Runtime URLs (interface endpoints). Default: XR_ENDPOINT_URLS (JSON). */
  endpointUrls?: Record<string, string>;
  /** EKS targets, mTLS: client certificate and key (file paths). Default: XR_CLIENT_CERT and XR_CLIENT_KEY. */
  clientCert?: string;
  clientKey?: string;
  /** EKS targets: trust this CA file instead of the system roots (tests, private CAs). */
  caFile?: string;
  /** Optional CloudWatch metrics (RequestLatency, TimeToFirstByte, Requests, Shed, Errors, Retries). */
  metricsNamespace?: string;
  metricsRegion?: string;
  metricsIntervalSeconds?: number;
  /** Receives retries, opened circuits and routing-item refresh failures. Default: console.warn. */
  logger?: (message: string) => void;
  // Injection points for tests.
  clientFactory?: (region: string) => RuntimeClient;
  httpFactory?: (target: Target) => HttpTargetLike;
  loadItem?: () => Promise<Record<string, any> | undefined>;
  metricsSink?: (data: MetricDatum[]) => Promise<void>;
  clock?: () => number;         // seconds
  rng?: () => number;
}

export class NoRouteError extends Error { name = "NoRouteError"; }

const RETRYABLE_CODES = new Set(["ThrottlingException", "ModelNotReadyException", "ServiceUnavailable",
  "ServiceUnavailableException", "InternalDependencyException"]);
const SHED_STATUS = new Set([429, 503]);
const NO_CAPACITY = "has no capacity to process this request";
// Errors raised before the request reached SageMaker: safe to send elsewhere.
const CONNECT_ERRORS = new Set(["ECONNREFUSED", "ENOTFOUND", "EAI_AGAIN", "EHOSTUNREACH", "ENETUNREACH"]);
const OWNED = ["EndpointName", "InferenceComponentName", "Body", "ContentType", "Accept"];
const DEFAULT_MAX_SOCKETS = 64;

/**
 * The HTTP handler settings for SageMaker Runtime. Short connect timeout so a broken Region fails fast;
 * 120 s request and socket-inactivity timeouts for LLM calls. `throwOnRequestTimeout` is needed:
 * without it @smithy/node-http-handler only logs a warning when requestTimeout passes.
 */
export function runtimeHandlerOptions(maxInFlight?: number) {
  return { connectionTimeout: 2000, socketTimeout: 120000, requestTimeout: 120000, throwOnRequestTimeout: true,
           httpsAgent: { keepAlive: true, maxSockets: Math.max(DEFAULT_MAX_SOCKETS, maxInFlight ?? 0) } };
}

const SERVICE_ERRORS = new Set(["ModelNotReadyException", "InternalDependencyException", "InternalFailure",
  "InternalServerError", "GatewayTimeout"]);  // GatewayTimeout: an HTTP 504 from an EKS entry point (http.ts)
const TRANSPORT_CODES = new Set(["ECONNRESET", "EPIPE", "ETIMEDOUT", "ECONNABORTED"]);

/** The destination refused the request because it is busy (shed, throttled, no capacity, the service's own 503), not because it is broken. */
export function overloaded(e: any): boolean {
  if (!e || (!e.$metadata && !e.$fault)) return false;
  if (e.name === "ThrottlingException" || e.name === "ServiceUnavailable" || e.name === "ServiceUnavailableException") return true;
  if ((e.name === "ValidationError" || e.name === "ValidationException") && String(e.message).includes(NO_CAPACITY)) return true;
  return (e.name === "ModelError" || e.name === "ModelErrorException") && SHED_STATUS.has(Number(e.OriginalStatusCode));
}

/** True only when the request certainly did not run on the model. */
export function retryable(e: any): boolean {
  if (!e) return false;
  const code = e.code ?? e.cause?.code;
  if (CONNECT_ERRORS.has(code)) return true;
  if ((e.syscall ?? e.cause?.syscall) === "connect") return true;  // the OS failed the TCP connect (for example ETIMEDOUT)
  if (e.name === "TimeoutError") {
    // @smithy/node-http-handler 4.x raises its connect timeout as a plain TimeoutError with no code,
    // so the message is the only signal. Request timeouts (code ETIMEDOUT) and socket-inactivity
    // timeouts are not safe: the model may have run.
    return code === undefined && String(e.message).includes("did not establish a connection");
  }
  if (!e.$metadata && !e.$fault) return false;  // not a service response
  if (RETRYABLE_CODES.has(e.name)) return true;
  if ((e.name === "ValidationError" || e.name === "ValidationException") && String(e.message).includes(NO_CAPACITY)) {
    return true;  // an inference component at zero copies refuses before any model runs
  }
  if (e.name === "ModelError" || e.name === "ModelErrorException") return SHED_STATUS.has(Number(e.OriginalStatusCode));
  return false;
}

/**
 * What a failed request says about its Region: "failed" (broken: connection or read failure, timeout, 5xx
 * from the model or the service) or "neutral" (busy, or the caller's own error: nothing about the Region).
 */
export function circuitOutcome(e: any): "failed" | "neutral" {
  if (!e || overloaded(e)) return "neutral";
  if (retryable(e)) return "failed";  // connection never made
  const code = e.code ?? e.cause?.code;
  if (e.name === "TimeoutError" || TRANSPORT_CODES.has(code) || (e.syscall ?? e.cause?.syscall)) return "failed";
  if (!e.$metadata && !e.$fault) return "neutral";  // raised locally: not the Region's doing
  if (SERVICE_ERRORS.has(e.name)) return "failed";
  if (e.name === "ModelError" || e.name === "ModelErrorException") {
    const status = e.OriginalStatusCode;
    return status === undefined || status === null || Number(status) >= 500 ? "failed" : "neutral";
  }
  return "neutral";
}

type Outcome = "ok" | "failed" | "neutral";

interface Route {
  home: string; targets: Record<string, Target>; weights: Record<string, number>; serving: string[];
  reason: string; loadedAt: number; updatedAt: number;
}

// failures: consecutive, only a success resets it. openUntil > now: open; set and <= now: half-open, one probe at a time.
interface Health {
  inFlight: number; failures: number; openUntil: number; probing: boolean;
  buckets: Map<number, [number, number]>;  // outlier window: bucket start -> [requests, failures]
  shift: number;                           // share of this Region's weight it still gets (1 = none moved away)
  shiftAt: number;
}

/** [requests, failures] over the last `seconds`, dropping buckets that fell out of the window. */
function window(h: Health, now: number, seconds: number): [number, number] {
  const floor = Math.floor(now) - Math.floor(seconds);
  let req = 0, fail = 0;
  for (const [k, v] of h.buckets) {
    if (k < floor) { h.buckets.delete(k); continue; }
    req += v[0]; fail += v[1];
  }
  return [req, fail];
}

/** A 5xx from the model itself (not a shed 503/429): retried only with retryModelErrors. */
export function modelError5xx(e: any): boolean {
  if (!e || (e.name !== "ModelError" && e.name !== "ModelErrorException")) return false;
  const status = Number(e.OriginalStatusCode);
  return !Number.isNaN(status) && status >= 500 && !SHED_STATUS.has(status);
}

export function endpointUrlsFromEnv(env: Record<string, string | undefined> = process.env): Record<string, string> {
  const raw = (env.XR_ENDPOINT_URLS ?? "").trim();
  if (!raw) return {};
  const urls = JSON.parse(raw);  // a malformed value fails at start, not at the first spill
  if (typeof urls !== "object" || urls === null || Array.isArray(urls) ||
      !Object.values(urls).every((v) => typeof v === "string" && v.startsWith("https://"))) {
    throw new Error("XR_ENDPOINT_URLS must be a JSON object of Region to https:// URL");
  }
  return urls;
}

export class Router {
  readonly opts: Required<Pick<RouterOptions, "refreshSeconds" | "staleSeconds" | "breakerFailures" | "breakerSeconds" |
    "outlierWindowSeconds" | "outlierMinRequests" | "outlierRate" | "outlierGap" | "outlierProbeShare">> & RouterOptions;
  readonly endpointUrls: Record<string, string>;
  private route?: Route;
  private health = new Map<string, Health>();
  private clients = new Map<string, RuntimeClient>();
  private https = new Map<string, { url?: string; auth?: string; target: HttpTargetLike }>();
  private loadItem: () => Promise<Record<string, any> | undefined>;
  private clock: () => number;
  private rng: () => number;
  private log: (message: string) => void;
  private refreshing?: Promise<Route>;
  private refreshFailing = false;
  private ddb?: DynamoDBClient;
  private flushTimer?: ReturnType<typeof setInterval>;
  // Backstop for a stream that is dropped without being iterated to the end or closed.
  private streams = new FinalizationRegistry<(outcome: "closed") => void>((release) => release("closed"));
  readonly metrics?: RouterMetrics;

  constructor(opts: RouterOptions) {
    this.opts = { refreshSeconds: 10, staleSeconds: 300, breakerFailures: 3, breakerSeconds: 30, outlierWindowSeconds: 60,
      outlierMinRequests: 20, outlierRate: 0.2, outlierGap: 0.15, outlierProbeShare: 0.05, ...opts };
    this.endpointUrls = opts.endpointUrls ?? endpointUrlsFromEnv();
    this.clock = opts.clock ?? (() => Date.now() / 1000);
    this.rng = opts.rng ?? Math.random;
    this.log = opts.logger ?? ((m) => console.warn(m));
    if (opts.loadItem) {
      this.loadItem = opts.loadItem;
    } else {
      // Short timeouts and one retry: a slow table must not hold requests (the last route is kept).
      const ddb = this.ddb = new DynamoDBClient({ region: opts.tableRegion, credentials: opts.credentials, maxAttempts: 2,
        requestHandler: new NodeHttpHandler({ connectionTimeout: 2000, requestTimeout: 5000, throwOnRequestTimeout: true }) });
      this.loadItem = async () => {
        const r = await ddb.send(new GetItemCommand({ TableName: opts.tableName, Key: { workload_id: { S: opts.workloadId } } }));
        return r.Item ? unmarshall(r.Item) : undefined;
      };
    }
    if (opts.metricsNamespace) {
      this.metrics = new RouterMetrics(opts.workloadId, opts.metricsNamespace, opts.metricsSink ??
        defaultMetricsSink(opts.metricsRegion ?? opts.tableRegion, opts.metricsNamespace, opts.credentials));
      const interval = opts.metricsIntervalSeconds ?? 60;
      if (interval > 0) this.flushTimer = setInterval(() => { void this.metrics!.flush(); }, interval * 1000).unref();
    }
  }

  /** Stop the metrics timer, send the last metrics and close the SDK clients. */
  async close(): Promise<void> {
    clearInterval(this.flushTimer);
    await this.metrics?.flush();
    for (const c of this.clients.values()) c.destroy?.();
    this.clients.clear();
    this.https.clear();
    this.ddb?.destroy();
  }

  /** InvokeEndpoint through the router. `extra` is passed to the SDK (for example CustomAttributes). */
  async invoke(body: Uint8Array, options: { contentType?: string; accept?: string; extra?: Record<string, unknown> } = {}): Promise<InvokeResult> {
    checkExtra(options.extra);
    return this.routeCall(async (t) => {
      if (t.url) {
        const r = await this.httpTarget(t).post(body, options.contentType, options.accept);
        return { body: r.body, region: t.region, contentType: r.headers["content-type"], retried: false, reason: "" };
      }
      const r = await this.client(t.region).send(new InvokeEndpointCommand(this.args(t, body, options) as any));
      return { body: r.Body as Uint8Array, region: t.region, contentType: r.ContentType, retried: false, reason: "" };
    }, false);
  }

  /**
   * InvokeEndpointWithResponseStream. Retries happen only if the call fails before the stream opens.
   * The in-flight slot is held until the stream ends, the caller stops iterating, or close() is called.
   * Only an error from the stream itself counts against the Region.
   */
  async invokeStream(body: Uint8Array, options: { contentType?: string; accept?: string; extra?: Record<string, unknown> } = {}):
      Promise<StreamResult> {
    checkExtra(options.extra);
    const started = performance.now() / 1000;
    let stream: AsyncIterable<any> | undefined;
    let abort: AbortController | undefined;
    const res = await this.routeCall(async (t) => {
      abort = new AbortController();
      if (t.url) {
        const h = await this.httpTarget(t).stream(body, options.contentType, options.accept, abort.signal);
        stream = h.events;
        return { body: new Uint8Array(), region: t.region, contentType: h.contentType, retried: false, reason: "" };
      }
      const r = await this.client(t.region).send(new InvokeEndpointWithResponseStreamCommand(this.args(t, body, options) as any),
                                                 { abortSignal: abort.signal });
      stream = r.Body as AsyncIterable<any>;
      return { body: new Uint8Array(), region: t.region, contentType: r.ContentType, retried: false, reason: "" };
    }, true);
    const region = res.region, source = stream!, token = {};
    const finish = this.streamFinisher(region, started, abort!, token);
    const self = this;
    async function* generate(): AsyncGenerator<Uint8Array, void, undefined> {
      let outcome: "ok" | "closed" | "error" = "closed";  // stays "closed" if the caller stops early
      let first = true;
      try {
        for await (const event of source) {
          if (event.PayloadPart?.Bytes) {
            if (first) self.metrics?.ttfb(region, performance.now() / 1000 - started);
            first = false;
            yield event.PayloadPart.Bytes as Uint8Array;
          }
        }
        outcome = "ok";
      } catch (e) {
        outcome = "error";
        throw e;
      } finally {
        finish(outcome);
      }
    }
    const chunks = generate();
    this.streams.register(chunks, finish, token);
    const close = async () => { finish("closed"); await chunks.return(undefined); };
    return { region, retried: res.retried, reason: res.reason, contentType: res.contentType, chunks, close,
             [Symbol.asyncDispose]: close };
  }

  /**
   * Releases a stream's slot exactly once. A separate scope on purpose: the closure must not reach
   * the `chunks` generator, or the FinalizationRegistry holding it could never collect the generator.
   */
  private streamFinisher(region: string, started: number, controller: AbortController, token: object) {
    let finished = false;
    return (outcome: "ok" | "closed" | "error") => {
      if (finished) return;
      finished = true;
      this.streams.unregister(token);
      this.exit(region, outcome === "error" ? "failed" : outcome === "ok" ? "ok" : "neutral", performance.now() / 1000 - started);
      if (outcome === "closed") this.metrics?.count(region, "Requests");  // no latency for a partial stream
      else this.metrics?.request(region, performance.now() / 1000 - started, outcome);
      if (outcome !== "ok") controller.abort();  // drops the HTTP connection of an unfinished stream
    };
  }

  // ------------------------------------------------------------------ routing

  private async routeCall(call: (t: Target) => Promise<InvokeResult>, hold: boolean): Promise<InvokeResult> {
    const route = await this.currentRoute();
    const tried: string[] = [];
    for (const attempt of [0, 1]) {
      const region = this.pick(route, tried);
      if (region === undefined) break;
      tried.push(region);
      this.enter(region);
      const started = performance.now() / 1000;
      let outcome: Outcome = "neutral", held = false, out: InvokeResult;
      try {
        out = await call(route.targets[region]);
        outcome = "ok"; held = hold;  // the stream now owns the slot
      } catch (e) {
        const again = retryable(e) || (this.opts.retryModelErrors === true && modelError5xx(e));
        // Overload is retried but doesn't open the circuit (fix 29); connection, read and 5xx failures
        // count whether or not they can be retried elsewhere (see the Python router).
        outcome = circuitOutcome(e);
        this.metrics?.request(region, performance.now() / 1000 - started, overloaded(e) ? "shed" : "error");
        if (attempt === 0 && again && this.pick(route, tried) !== undefined) {
          this.metrics?.retry(region);
          this.log(`workload=${this.opts.workloadId} region=${region} retryable error ${errName(e)}, retrying elsewhere`);
          continue;
        }
        throw e;
      } finally {
        if (!held) this.exit(region, outcome, performance.now() / 1000 - started);
      }
      if (!hold) this.metrics?.request(region, performance.now() / 1000 - started, "ok");
      out.retried = attempt === 1;
      out.reason = route.reason;
      return out;
    }
    throw new NoRouteError(`no Region available for workload ${this.opts.workloadId} (tried ${tried.join(", ")})`);
  }

  private pick(route: Route, exclude: string[]): string | undefined {
    const now = this.clock();
    const usable = (r: string, checkCap: boolean) => {
      const h = this.h(r);
      const closedEnough = h.openUntil <= now && !(h.openUntil && h.probing);  // half-open: one probe at a time
      return !exclude.includes(r) && r in route.targets && closedEnough &&
        (!checkCap || this.opts.maxInFlight === undefined || h.inFlight < this.opts.maxInFlight);
    };
    let weighted = Object.entries(route.weights).filter(([r, w]) => w > 0 && usable(r, true));
    if (weighted.length) {
      weighted = this.shifted(route, weighted, now, usable);
      let x = this.rng() * weighted.reduce((s, [, w]) => s + w, 0);
      for (const [r, w] of weighted) { x -= w; if (x < 0) return r; }
      return weighted[weighted.length - 1][0];
    }
    // Every weighted Region is saturated or broken: spill to home or a serving Region, rather than queue.
    const order = [route.home, ...route.serving.filter((r) => r !== route.home)];
    for (const checkCap of [true, false]) for (const r of order) if (usable(r, checkCap)) return r;
    return undefined;
  }

  /**
   * The outlier shift. The Regions considered are the weighted ones plus the serving ones the controller
   * reports (warm, weight 0): traffic moved away from an outlier goes only to them, in proportion to their
   * weights (equally if all are 0). A Region is compared with the Regions that have data; failing that,
   * with the warm Regions that get no traffic (taken as healthy); weighted Regions short of data are waited for.
   */
  private shifted(route: Route, weighted: [string, number][], now: number,
                  usable: (r: string, checkCap: boolean) => boolean): [string, number][] {
    const o = this.opts;
    if (!o.outlierWindowSeconds || !o.outlierMinRequests) return weighted;
    const pool = new Map<string, number>(weighted);
    for (const r of [route.home, ...route.serving]) if (!pool.has(r) && usable(r, true)) pool.set(r, 0);
    if (pool.size < 2) return weighted;
    const rates = new Map<string, number | undefined>();
    for (const r of pool.keys()) {
      const [req, fail] = window(this.h(r), now, o.outlierWindowSeconds);
      rates.set(r, req >= o.outlierMinRequests ? fail / req : undefined);
    }
    const out = new Map<string, number>(pool);
    for (const [r, rate] of rates) {
      const h = this.h(r);
      let others = [...rates].filter(([k, v]) => k !== r && v !== undefined).map(([, v]) => v as number);
      if (!others.length) others = [...rates].filter(([k]) => k !== r && pool.get(k) === 0).map(() => 0);
      const outlier = rate !== undefined && rate >= o.outlierRate && others.length > 0 && rate - Math.min(...others) >= o.outlierGap;
      if (outlier) {
        if (h.shift > o.outlierProbeShare) {
          h.shift = o.outlierProbeShare; h.shiftAt = now;
          this.log(`workload=${o.workloadId} region=${r} outlier: ${Math.round(rate * 100)}% failures in ${o.outlierWindowSeconds}s, keeping ${Math.round(h.shift * 100)}% of its traffic`);
          this.metrics?.count(r, "OutlierShift");
        }
      } else if (h.shift < 1 && now - h.shiftAt >= o.outlierWindowSeconds) {
        h.shift = Math.min(1, h.shift * 2); h.shiftAt = now;  // one clear window: twice the share
        if (h.shift >= 1) this.log(`workload=${o.workloadId} region=${r} outlier cleared, full share restored`);
      }
      if (h.shift < 1 && !(h.openUntil && h.openUntil <= now)) {  // half-open: the probe must get through
        // Receivers: the Regions not shifted themselves; with every Region shifted, nothing moves (it would invert the weights).
        const receivers = [...pool].filter(([k]) => k !== r && this.h(k).shift >= 1);
        if (!receivers.length) continue;
        this.metrics?.count(r, "OutlierActive");  // the controller reads it while the shift holds
        const moved = (pool.get(r) ?? 0) * (1 - h.shift);
        out.set(r, (out.get(r) ?? 0) - moved);
        const total = receivers.reduce((s, [, w]) => s + w, 0);
        for (const [k, w] of receivers) out.set(k, (out.get(k) ?? 0) + moved * (total > 0 ? w / total : 1 / receivers.length));
      }
    }
    return [...out].filter(([, w]) => w > 0);
  }

  private h(region: string): Health {
    let h = this.health.get(region);
    if (!h) { h = { inFlight: 0, failures: 0, openUntil: 0, probing: false, buckets: new Map(), shift: 1, shiftAt: 0 }; this.health.set(region, h); }
    return h;
  }

  private enter(region: string) {
    const h = this.h(region);
    h.inFlight += 1;
    if (h.openUntil) h.probing = true;  // half-open: this request is the probe
  }

  /** Releases the slot and feeds the circuit: "ok" closes a half-open one, "failed" opens (a failed probe at once). */
  private exit(region: string, outcome: Outcome, seconds?: number) {
    const h = this.h(region);
    const now = this.clock(), probe = h.probing;
    h.inFlight -= 1;
    h.probing = false;
    if (outcome !== "neutral" && this.opts.outlierWindowSeconds) {  // the outlier window: ok and failed count
      const slow = outcome === "ok" && this.opts.outlierSlowSeconds !== undefined && seconds !== undefined && seconds > this.opts.outlierSlowSeconds;
      const key = Math.floor(now / 5) * 5;
      const b = h.buckets.get(key) ?? [0, 0];
      b[0] += 1; if (outcome === "failed" || slow) b[1] += 1;
      h.buckets.set(key, b);
    }
    if (outcome === "ok") {
      h.failures = 0;
      if (probe) { h.openUntil = 0; this.log(`workload=${this.opts.workloadId} region=${region} circuit closed, probe succeeded`); }
    } else if (outcome === "failed" && h.openUntil <= now) {  // failures while open neither count nor extend
      if (probe || h.failures + 1 >= this.opts.breakerFailures) {
        h.openUntil = now + this.opts.breakerSeconds; h.failures = 0;
        this.log(`workload=${this.opts.workloadId} region=${region} circuit open for ${this.opts.breakerSeconds}s${probe ? " (probe failed)" : ""}`);
        this.metrics?.count(region, "CircuitOpen");
        if (this.opts.outlierWindowSeconds && h.shift > this.opts.outlierProbeShare) {
          h.shift = this.opts.outlierProbeShare; h.shiftAt = now;  // comes back at the probe share, not at full weight
        }
      } else {
        h.failures += 1;
      }
    }
  }

  // ------------------------------------------------------------------ routing item cache

  private async currentRoute(): Promise<Route> {
    const now = this.clock();
    let route = this.route;
    if (!route || now - route.loadedAt >= this.opts.refreshSeconds) {
      // One table read at a time: concurrent requests wait for the same refresh.
      this.refreshing ??= this.refresh(now).finally(() => { this.refreshing = undefined; });
      route = await this.refreshing;
    }
    if (now - route.updatedAt > this.opts.staleSeconds) {
      return { ...route, weights: { [route.home]: 1 }, serving: [], reason: "stale" };
    }
    return route;
  }

  private async refresh(now: number): Promise<Route> {
    try {
      this.route = this.parse(await this.loadItem(), now);
      if (this.refreshFailing) this.log(`workload=${this.opts.workloadId} routing item readable again`);
      this.refreshFailing = false;
    } catch (e) {
      if (!this.refreshFailing) {
        this.log(`workload=${this.opts.workloadId} cannot refresh routing item, keeping the last route: ${errName(e)}`);
      }
      this.refreshFailing = true;
      if (e instanceof NoRouteError && !this.route) throw e;
      // Keep serving from the last good route; try the table again after one refresh interval.
      this.route = { ...(this.route ?? this.defaultRoute(now)), loadedAt: now };
    }
    return this.route;
  }

  private parse(item: Record<string, any> | undefined, now: number): Route {
    if (!item) return this.defaultRoute(now);
    const targets: Record<string, Target> = {};
    for (const [r, t] of Object.entries<any>(item.targets)) {
      targets[r] = { region: r, endpoint: t.endpoint, inferenceComponent: t.inference_component ?? undefined,
                     url: t.url ?? undefined, auth: t.auth ?? "none" };
    }
    const weights: Record<string, number> = {};
    for (const [r, w] of Object.entries<any>(item.weights)) if (r in targets) weights[r] = Number(w);
    const updatedAt = item.updated_at === undefined || item.updated_at === null ? NaN : Number(item.updated_at);
    if (!Number.isFinite(updatedAt)) throw new Error(`routing item for ${this.opts.workloadId} has no valid updated_at`);
    return { home: item.home, targets, weights, serving: (item.serving ?? []).filter((r: string) => r in targets),
             reason: item.reason ?? "", loadedAt: now, updatedAt };
  }

  private defaultRoute(now: number): Route {
    const { defaultTargets, defaultHome } = this.opts;
    if (!defaultTargets || !defaultHome) throw new NoRouteError(`no routing item for workload ${this.opts.workloadId} and no defaults`);
    return { home: defaultHome, targets: { ...defaultTargets }, weights: { [defaultHome]: 1 }, serving: [],
             reason: "default", loadedAt: now, updatedAt: now };
  }

  // ------------------------------------------------------------------ helpers

  private client(region: string): RuntimeClient {
    let c = this.clients.get(region);
    if (!c) {
      c = this.opts.clientFactory ? this.opts.clientFactory(region) : new SageMakerRuntimeClient({
        region, credentials: this.opts.credentials, maxAttempts: 1, endpoint: this.endpointUrls[region],
        requestHandler: new NodeHttpHandler(runtimeHandlerOptions(this.opts.maxInFlight)),
      });
      this.clients.set(region, c);
    }
    return c;
  }

  /** One HTTP target per Region, rebuilt when the routing item changes its URL or auth. */
  private httpTarget(t: Target): HttpTargetLike {
    const known = this.https.get(t.region);
    if (known && known.url === t.url && known.auth === t.auth) return known.target;
    const target = this.opts.httpFactory ? this.opts.httpFactory(t) : new HttpTarget({
      url: t.url!, region: t.region, auth: t.auth, credentials: this.opts.credentials,
      clientCert: this.opts.clientCert, clientKey: this.opts.clientKey, caFile: this.opts.caFile });
    this.https.set(t.region, { url: t.url, auth: t.auth, target });
    return target;
  }

  private args(t: Target, body: Uint8Array, o: { contentType?: string; accept?: string; extra?: Record<string, unknown> }) {
    const a: Record<string, unknown> = { EndpointName: t.endpoint, Body: body, ContentType: o.contentType ?? "application/json", ...(o.extra ?? {}) };
    if (o.accept) a.Accept = o.accept;
    if (t.inferenceComponent) a.InferenceComponentName = t.inferenceComponent;
    return a;
  }
}

function errName(e: any): string { return e?.name ?? String(e); }

function checkExtra(extra?: Record<string, unknown>) {
  const owned = OWNED.filter((k) => extra && k in extra).sort();
  if (owned.length) {
    throw new TypeError(`Router sets ${owned.join(", ")} itself: pass the body as the first argument, ` +
      "contentType and accept as options, and remove the others");
  }
}

// ---------------------------------------------------------------------- metrics

export interface MetricDatum {
  MetricName: string; Dimensions: { Name: string; Value: string }[]; Unit: string;
  Values?: number[]; Counts?: number[]; Value?: number;
}

export class RouterMetrics {
  private latency = new Map<string, Map<number, number>>();
  private ttfbs = new Map<string, Map<number, number>>();
  private counts = new Map<string, number>();

  constructor(readonly workloadId: string, readonly namespace: string, private sink: (d: MetricDatum[]) => Promise<void>) {}

  request(region: string, seconds: number, outcome: "ok" | "shed" | "error") {
    if (outcome === "ok") bump(this.latency, region, Math.round(seconds * 100) / 100);
    this.count(region, "Requests");
    if (outcome !== "ok") this.count(region, outcome === "shed" ? "Shed" : "Errors");
  }

  ttfb(region: string, seconds: number) { bump(this.ttfbs, region, Math.round(seconds * 100) / 100); }

  retry(region: string) { this.count(region, "Retries"); }

  count(region: string, name: string) {
    const k = `${region}\u0000${name}`;
    this.counts.set(k, (this.counts.get(k) ?? 0) + 1);
  }

  async flush(): Promise<MetricDatum[]> {
    const latency = this.latency, ttfbs = this.ttfbs, counts = this.counts;
    this.latency = new Map(); this.ttfbs = new Map(); this.counts = new Map();
    const dims = (region: string) => [{ Name: "Workload", Value: this.workloadId }, { Name: "Region", Value: region }];
    const data: MetricDatum[] = [];
    for (const [name, series] of [["RequestLatency", latency], ["TimeToFirstByte", ttfbs]] as const) {
      for (const [region, bucket] of series) {
        const items = [...bucket.entries()].sort((a, b) => a[0] - b[0]);
        for (let i = 0; i < items.length; i += 150) {  // PutMetricData allows 150 values per datum
          const chunk = items.slice(i, i + 150);
          data.push({ MetricName: name, Dimensions: dims(region), Unit: "Seconds",
                      Values: chunk.map(([v]) => v), Counts: chunk.map(([, c]) => c) });
        }
      }
    }
    for (const [k, n] of counts) {
      const [region, name] = k.split("\u0000");
      data.push({ MetricName: name, Dimensions: dims(region), Unit: "Count", Value: n });
    }
    try {
      if (data.length) await this.sink(data);
    } catch { /* metrics must never break requests */ }
    return data;
  }
}

function bump(m: Map<string, Map<number, number>>, region: string, key: number) {
  let b = m.get(region);
  if (!b) { b = new Map(); m.set(region, b); }
  b.set(key, (b.get(key) ?? 0) + 1);
}

function defaultMetricsSink(region: string, namespace: string, credentials?: RouterOptions["credentials"]) {
  let client: any;
  return async (data: MetricDatum[]) => {
    // Loaded on first use, so callers without metrics do not need the CloudWatch client installed.
    const cw = await import("@aws-sdk/client-cloudwatch" as string);
    client ??= new cw.CloudWatchClient({ region, credentials });
    for (let i = 0; i < data.length; i += 1000) {
      await client.send(new cw.PutMetricDataCommand({ Namespace: namespace, MetricData: data.slice(i, i + 1000) }));
    }
  };
}
