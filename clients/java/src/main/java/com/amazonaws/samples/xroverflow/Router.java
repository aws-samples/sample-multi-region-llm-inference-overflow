// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
package com.amazonaws.samples.xroverflow;

import java.net.ConnectException;
import java.net.NoRouteToHostException;
import java.net.URI;
import java.net.UnknownHostException;
import java.time.Duration;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.HashMap;
import java.util.Iterator;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.NoSuchElementException;
import java.util.Set;
import java.util.TreeMap;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.CompletionException;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.Executors;
import java.util.concurrent.LinkedBlockingQueue;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.Semaphore;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicReference;
import java.util.function.Consumer;
import java.util.function.DoubleSupplier;
import java.util.function.Function;
import java.util.function.Supplier;
import java.util.logging.Level;
import java.util.logging.Logger;

import org.reactivestreams.Subscriber;
import org.reactivestreams.Subscription;

import software.amazon.awssdk.auth.credentials.AwsCredentialsProvider;
import software.amazon.awssdk.awscore.exception.AwsServiceException;
import software.amazon.awssdk.awscore.retry.AwsRetryStrategy;
import software.amazon.awssdk.core.SdkBytes;
import software.amazon.awssdk.core.client.config.ClientOverrideConfiguration;
import software.amazon.awssdk.core.exception.SdkClientException;
import software.amazon.awssdk.http.apache.ApacheHttpClient;
import software.amazon.awssdk.http.nio.netty.NettyNioAsyncHttpClient;
import software.amazon.awssdk.regions.Region;
import software.amazon.awssdk.services.cloudwatch.CloudWatchClient;
import software.amazon.awssdk.services.cloudwatch.model.Dimension;
import software.amazon.awssdk.services.cloudwatch.model.MetricDatum;
import software.amazon.awssdk.services.cloudwatch.model.StandardUnit;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.GetItemResponse;
import software.amazon.awssdk.services.sagemakerruntime.SageMakerRuntimeAsyncClient;
import software.amazon.awssdk.services.sagemakerruntime.SageMakerRuntimeClient;
import software.amazon.awssdk.services.sagemakerruntime.model.InvokeEndpointRequest;
import software.amazon.awssdk.services.sagemakerruntime.model.InvokeEndpointResponse;
import software.amazon.awssdk.services.sagemakerruntime.model.InvokeEndpointWithResponseStreamRequest;
import software.amazon.awssdk.services.sagemakerruntime.model.InvokeEndpointWithResponseStreamResponseHandler;
import software.amazon.awssdk.services.sagemakerruntime.model.ModelErrorException;
import software.amazon.awssdk.services.sagemakerruntime.model.PayloadPart;
import software.amazon.awssdk.services.sagemakerruntime.model.ResponseStream;

/**
 * Client-side router for the multi-Region overflow sample: a Java port of {@code xr_overflow.router}.
 *
 * <pre>{@code
 * try (Router router = Router.builder().workloadId("chat-eu").tableName("xr-overflow-state")
 *         .tableRegion("eu-central-1").build()) {
 *     Router.Result res = router.invoke(payload, Router.Options.json());
 *     res.body(); res.region(); res.retried();
 * }
 * }</pre>
 *
 * <p>Per request, as in Python:
 * <ol>
 *   <li>Use the cached routing item (refreshed on the first request after {@code refreshSeconds}; an item
 *       older than {@code staleSeconds}, or none, means 100% home).</li>
 *   <li>Pick a Region by weight, skipping open circuits and Regions at {@code maxInFlight} (per process).</li>
 *   <li>Invoke. Retry once in another Region only if the model certainly did not run.</li>
 * </ol>
 * Thread-safe.
 */
public final class Router implements AutoCloseable {

    /** One Region's endpoint, and its inference component if it uses one. */
    public record Target(String region, String endpoint, String inferenceComponent, String url, String auth) {
        public Target(String region, String endpoint, String inferenceComponent) {
            this(region, endpoint, inferenceComponent, null, "none");
        }
        public Target(String region, String endpoint) { this(region, endpoint, null); }
    }

    /** The response of a non-streaming call to an EKS target. */
    public record HttpReply(byte[] body, String contentType) {}

    /**
     * One EKS Region's HTTPS entry point (a Target with a {@code url}); see {@link HttpTransport}. Failures
     * are exceptions shaped like the SageMaker ones, so retry and circuit rules apply unchanged.
     */
    public interface HttpTarget extends AutoCloseable {
        HttpReply post(byte[] body, String contentType, String accept);

        /** Like {@link Transport#openStream}: returns once the stream is open, throws if it cannot be. */
        void openStream(byte[] body, String contentType, String accept, StreamSink sink);

        @Override default void close() {}
    }

    /** The response of {@link #invoke}. {@code reason} is the routing reason published by the controller. */
    public record Result(byte[] body, String region, String contentType, boolean retried, String reason) {}

    /** No Region can take the request (no routing item and no defaults, or every Region broken). */
    public static final class NoRouteException extends RuntimeException {
        public NoRouteException(String message) { super(message); }
    }

    /**
     * Per-call options. {@code customize} sets any other request field (for example customAttributes);
     * it must not set the fields the router owns.
     */
    public record Options(String contentType, String accept,
                          Consumer<InvokeEndpointRequest.Builder> customize,
                          Consumer<InvokeEndpointWithResponseStreamRequest.Builder> customizeStream) {
        public static Options json() { return new Options("application/json", null, null, null); }
        public Options withAccept(String a) { return new Options(contentType, a, customize, customizeStream); }
        public Options withCustomize(Consumer<InvokeEndpointRequest.Builder> c) {
            return new Options(contentType, accept, c, customizeStream);
        }
        public Options withCustomizeStream(Consumer<InvokeEndpointWithResponseStreamRequest.Builder> c) {
            return new Options(contentType, accept, customize, c);
        }
    }

    /**
     * Receives the events of one response stream. A transport should call {@link #subscription} first: the
     * router then requests at most {@link Stream#CAPACITY} unread chunks ahead and cancels on close. Without
     * it, {@link #chunk} blocks while that many chunks are unread, so call it from another thread.
     */
    public interface StreamSink {
        void chunk(byte[] bytes);
        void end();
        void error(Throwable t);
        /** The response's content type, once the stream is open. */
        default void contentType(String contentType) {}
        /** How the router asks for more chunks and stops the stream (cancel stops the model generating). */
        default void subscription(Subscription subscription) {}
    }

    /** Where the router reports a table outage (once per outage), circuit opens and retries (FINE). */
    @FunctionalInterface
    public interface Log {
        void log(Level level, String message, Throwable error);
    }

    /** How the router reaches SageMaker Runtime. The default uses the AWS SDK; tests pass fakes. */
    public interface Transport extends AutoCloseable {
        InvokeEndpointResponse invoke(String region, InvokeEndpointRequest request);

        /**
         * Starts a response stream. Returns once the stream is open and throws if the call fails before
         * that; events after that go to {@code sink}, possibly on another thread.
         */
        void openStream(String region, InvokeEndpointWithResponseStreamRequest request, StreamSink sink);

        @Override default void close() {}
    }

    // Errors returned before the model ran: safe to send the same request elsewhere.
    static final Set<String> RETRYABLE_CODES = Set.of("ThrottlingException", "ModelNotReadyException",
            "ServiceUnavailable", "ServiceUnavailableException", "InternalDependencyException");
    // A container that sheds load (for example vLLM with a bounded queue) answers 503/429,
    // which SageMaker surfaces as ModelError with OriginalStatusCode set.
    static final Set<Integer> SHED_STATUS = Set.of(429, 503);
    static final String NO_CAPACITY = "has no capacity to process this request";
    // GatewayTimeout: an HTTP 504 from an EKS entry point (HttpTransport); the model may have run.
    static final Set<String> SERVICE_ERRORS = Set.of("ModelNotReadyException", "InternalDependencyException",
            "InternalFailure", "InternalServerError", "GatewayTimeout");

    /** What a request's end says about its Region's circuit. */
    enum Outcome { OK, FAILED, NEUTRAL }
    // HTTP connections per Region client: at least maxInFlight, so admission control and not the pool limits.
    static final int DEFAULT_POOL = 64;

    private final Builder cfg;
    private final Map<String, String> endpointUrls;
    private final Transport transport;
    private final Map<String, HttpTarget> httpTargets = new HashMap<>();
    private final Map<String, Target> httpTargetKeys = new HashMap<>();
    private final Supplier<Map<String, Object>> loadItem;
    private final DoubleSupplier clock;
    private final DoubleSupplier rng;
    private final Log logger;
    private final Map<String, Health> health = new HashMap<>();
    private final Metrics metrics;
    private final ScheduledExecutorService metricsLoop;
    private final List<AutoCloseable> owned = new ArrayList<>();
    private Route route;
    private boolean tableDown;

    private Router(Builder b) {
        this.cfg = b;
        this.endpointUrls = b.endpointUrls != null ? Map.copyOf(b.endpointUrls)
                : endpointUrlsFromEnv(System.getenv("XR_ENDPOINT_URLS"));
        this.clock = b.clock != null ? b.clock : () -> System.currentTimeMillis() / 1000.0;
        this.rng = b.rng != null ? b.rng : () -> java.util.concurrent.ThreadLocalRandom.current().nextDouble();
        if (b.logger != null) {
            this.logger = b.logger;
        } else {
            Logger jul = Logger.getLogger(Router.class.getName());
            this.logger = jul::log;
        }
        if (b.transport != null) {
            this.transport = b.transport;
        } else {
            this.transport = new SdkTransport(b.credentialsProvider, endpointUrls,
                    Math.max(DEFAULT_POOL, b.maxInFlight != null ? b.maxInFlight : 0));
            owned.add(transport);
        }
        if (b.itemLoader != null) {
            this.loadItem = b.itemLoader;
        } else {
            // Explicit HTTP client: no "multiple HTTP implementations" error if the application adds another one.
            // Short timeouts: a table that is down must not hold requests for the SDK defaults.
            var ddb = DynamoDbClient.builder().region(Region.of(b.tableRegion))
                    .httpClientBuilder(ApacheHttpClient.builder().connectionTimeout(Duration.ofSeconds(2))
                            .socketTimeout(Duration.ofSeconds(5)))
                    .overrideConfiguration(Router::shortCalls);
            if (b.credentialsProvider != null) ddb.credentialsProvider(b.credentialsProvider);
            DynamoDbClient client = ddb.build();
            owned.add(client);
            this.loadItem = () -> {
                GetItemResponse r = client.getItem(g -> g.tableName(b.tableName)
                        .key(Map.of("workload_id", AttributeValue.fromS(b.workloadId))));
                return r.hasItem() ? plain(r.item()) : null;
            };
        }
        if (b.metricsNamespace != null) {
            Consumer<List<MetricDatum>> sink = b.metricsSink;
            if (sink == null) {
                var cw = CloudWatchClient.builder()
                        .region(Region.of(b.metricsRegion != null ? b.metricsRegion : b.tableRegion))
                        .httpClientBuilder(ApacheHttpClient.builder().connectionTimeout(Duration.ofSeconds(2))
                                .socketTimeout(Duration.ofSeconds(5)))
                        .overrideConfiguration(Router::shortCalls);
                if (b.credentialsProvider != null) cw.credentialsProvider(b.credentialsProvider);
                CloudWatchClient client = cw.build();
                owned.add(client);
                sink = data -> {
                    for (int i = 0; i < data.size(); i += 1000) {
                        List<MetricDatum> part = data.subList(i, Math.min(data.size(), i + 1000));
                        client.putMetricData(p -> p.namespace(b.metricsNamespace).metricData(part));
                    }
                };
            }
            this.metrics = new Metrics(b.workloadId, sink);
            if (b.metricsIntervalSeconds > 0) {
                metricsLoop = Executors.newSingleThreadScheduledExecutor(r -> {
                    Thread t = new Thread(r, "xr-router-metrics");
                    t.setDaemon(true);
                    return t;
                });
                long ms = (long) (b.metricsIntervalSeconds * 1000);
                metricsLoop.scheduleAtFixedRate(metrics::flush, ms, ms, TimeUnit.MILLISECONDS);
            } else {
                metricsLoop = null;
            }
        } else {
            this.metrics = null;
            this.metricsLoop = null;
        }
    }

    public static Builder builder() { return new Builder(); }

    /** The metrics recorder, or null when {@code metricsNamespace} is not set. */
    public Metrics metrics() { return metrics; }

    /** InvokeEndpoint through the router. */
    public Result invoke(byte[] body, Options options) {
        Options o = options != null ? options : Options.json();
        checkOwned(o);
        return routeCall(t -> {
            if (t.url() != null) {
                HttpReply r = httpTarget(t).post(body, contentType(o), o.accept());
                return new Result(r.body(), t.region(), r.contentType(), false, "");
            }
            InvokeEndpointRequest.Builder rb = InvokeEndpointRequest.builder();
            if (o.customize() != null) o.customize().accept(rb);
            rb.endpointName(t.endpoint()).body(SdkBytes.fromByteArray(body)).contentType(contentType(o));
            if (o.accept() != null) rb.accept(o.accept());
            if (t.inferenceComponent() != null) rb.inferenceComponentName(t.inferenceComponent());
            InvokeEndpointResponse r = transport.invoke(t.region(), rb.build());
            return new Result(r.body() != null ? r.body().asByteArray() : new byte[0], t.region(),
                    r.contentType(), false, "");
        }, false).result;
    }

    public Result invoke(byte[] body) { return invoke(body, Options.json()); }

    /**
     * InvokeEndpointWithResponseStream. Retries happen only if the call fails before the stream opens. The
     * in-flight slot is held until the stream is drained, fails or is closed, so close it (try-with-resources):
     * closing early cancels the response (the model stops generating) and is not counted as a failure.
     */
    public Stream invokeStream(byte[] body, Options options) {
        Options o = options != null ? options : Options.json();
        checkOwned(o);
        double started = monotonic();
        Stream[] holder = new Stream[1];
        Attempt a = routeCall(t -> {
            if (t.url() != null) {
                Stream s = new Stream(t.region(), started);
                httpTarget(t).openStream(body, contentType(o), o.accept() != null ? o.accept() : "text/event-stream",
                        s.sink);
                holder[0] = s;
                return new Result(new byte[0], t.region(), null, false, "");
            }
            InvokeEndpointWithResponseStreamRequest.Builder rb = InvokeEndpointWithResponseStreamRequest.builder();
            if (o.customizeStream() != null) o.customizeStream().accept(rb);
            rb.endpointName(t.endpoint()).body(SdkBytes.fromByteArray(body)).contentType(contentType(o));
            if (o.accept() != null) rb.accept(o.accept());
            if (t.inferenceComponent() != null) rb.inferenceComponentName(t.inferenceComponent());
            Stream s = new Stream(t.region(), started);
            transport.openStream(t.region(), rb.build(), s.sink);
            holder[0] = s;
            return new Result(new byte[0], t.region(), null, false, "");
        }, true);
        Stream s = holder[0];
        s.retried = a.result.retried();
        s.reason = a.result.reason();
        return s;
    }

    public Stream invokeStream(byte[] body) { return invokeStream(body, Options.json()); }

    /** A response stream: iterate for payload chunks. Not for concurrent iteration; close may come from any thread. */
    public final class Stream implements Iterable<byte[]>, AutoCloseable {
        /** Unread chunks the router lets the transport deliver ahead of the reader. */
        public static final int CAPACITY = 256;
        private static final Object END = new Object();
        private static final Object CLOSED = new Object();
        private final String region;
        private final double started;
        // At most CAPACITY chunks plus one END, error or CLOSED marker: permits count the free chunk places.
        private final LinkedBlockingQueue<Object> events = new LinkedBlockingQueue<>();
        private final Semaphore room = new Semaphore(CAPACITY);
        private final AtomicBoolean released = new AtomicBoolean();
        private volatile Subscription subscription;
        private volatile String contentType;
        private boolean retried;
        private String reason;
        private boolean first = true;

        final StreamSink sink = new StreamSink() {
            @Override public void chunk(byte[] bytes) {
                if (released.get()) return;
                room.acquireUninterruptibly();  // never waits when the transport honours the subscription
                if (!released.get()) events.add(bytes);
            }
            @Override public void end() { if (!released.get()) events.add(END); }
            @Override public void error(Throwable t) { if (!released.get()) events.add(t); }
            @Override public void contentType(String ct) { contentType = ct; }
            @Override public void subscription(Subscription s) {
                subscription = s;
                if (released.get()) s.cancel(); else s.request(CAPACITY);
            }
        };

        private Stream(String region, double started) { this.region = region; this.started = started; }

        public String region() { return region; }
        /** The response's content type (null if the transport did not report one). */
        public String contentType() { return contentType; }
        public boolean retried() { return retried; }
        public String reason() { return reason; }

        @Override public Iterator<byte[]> iterator() {
            return new Iterator<>() {
                private byte[] next;

                @Override public boolean hasNext() {
                    if (next != null) return true;
                    if (released.get()) return false;
                    Object e;
                    try {
                        e = events.take();
                    } catch (InterruptedException ie) {
                        Thread.currentThread().interrupt();
                        close();  // the caller stopped reading: not a failure of the Region
                        throw new IllegalStateException("interrupted while reading the stream", ie);
                    }
                    if (e == CLOSED) return false;
                    if (e == END) { release(Boolean.FALSE); return false; }
                    if (e instanceof Throwable t) {
                        release(Boolean.TRUE);  // the transport or the model failed mid-stream
                        throw t instanceof RuntimeException re ? re : new CompletionException(t);
                    }
                    room.release();
                    Subscription s = subscription;
                    if (s != null) s.request(1);
                    next = (byte[]) e;
                    return true;
                }

                @Override public byte[] next() {
                    if (!hasNext()) throw new NoSuchElementException();
                    byte[] b = next;
                    next = null;
                    if (first && metrics != null) metrics.ttfb(region, monotonic() - started);
                    first = false;
                    return b;
                }
            };
        }

        /**
         * Releases the in-flight slot. Before the end it cancels the response so the model stops generating;
         * that is neither a breaker failure nor an Errors metric. Idempotent.
         */
        @Override public void close() { release(null); }

        // failed: TRUE stream error, FALSE ended normally, null closed by the caller.
        private void release(Boolean failed) {
            if (!released.compareAndSet(false, true)) return;
            if (failed == null) {
                Subscription s = subscription;
                if (s != null) {
                    try { s.cancel(); } catch (RuntimeException ignored) { /* already gone */ }
                }
                events.clear();
                events.add(CLOSED);       // wakes a reader blocked on another thread
                room.release(CAPACITY);   // and a transport blocked in chunk()
            }
            exit(region, failed == null ? Outcome.NEUTRAL : failed ? Outcome.FAILED : Outcome.OK, monotonic() - started);
            if (metrics != null) {
                metrics.request(region, monotonic() - started,
                        failed == null ? "cancelled" : failed ? "error" : "ok");
            }
        }
    }

    @Override public void close() {
        if (metricsLoop != null) {
            metricsLoop.shutdown();  // a flush that is running completes; no new one starts
            try {
                if (!metricsLoop.awaitTermination(15, TimeUnit.SECONDS)) metricsLoop.shutdownNow();
            } catch (InterruptedException e) {
                metricsLoop.shutdownNow();
                Thread.currentThread().interrupt();
            }
        }
        if (metrics != null) metrics.flush();
        synchronized (httpTargets) {
            for (HttpTarget h : httpTargets.values()) {
                try { h.close(); } catch (Exception ignored) { /* closing anyway */ }
            }
            httpTargets.clear();
        }
        for (AutoCloseable c : owned) {
            try { c.close(); } catch (Exception ignored) { /* closing anyway */ }
        }
    }

    // ------------------------------------------------------------------ routing

    private record Attempt(Result result) {}

    private Attempt routeCall(Function<Target, Result> call, boolean hold) {
        Route r = currentRoute();
        List<String> tried = new ArrayList<>();
        for (int attempt = 0; attempt < 2; attempt++) {
            String region;
            synchronized (this) {
                region = pick(r, tried);
                if (region == null) break;
                tried.add(region);
                Health h = health(region);
                h.inFlight++;
                if (h.openUntil > 0) h.probing = true;  // half-open: this request is the probe
            }
            double started = monotonic();
            Result out = null;
            RuntimeException error = null;
            boolean again = false;
            Outcome circuit = Outcome.NEUTRAL;
            String outcome = "error";
            try {
                out = call.apply(r.targets.get(region));
                outcome = "ok";
                circuit = Outcome.OK;
            } catch (RuntimeException e) {
                error = e;
                again = retryable(e) || (cfg.retryModelErrors && modelError5xx(e));
                boolean busy = overloaded(e);
                // Overload is retried but doesn't open the circuit (fix 29, see the Python router), and only
                // overload counts as Shed: a broken Region must not look busy to the controller's trigger.
                // Connection, read and 5xx failures count whether or not they can be retried elsewhere.
                circuit = circuitOutcome(e);
                outcome = busy ? "shed" : "error";
            } finally {
                // Always give the slot back (an Error too), except to a stream that opened: it holds it until it ends.
                if (out == null || !hold) {
                    exit(region, circuit, monotonic() - started);
                    if (metrics != null) metrics.request(region, monotonic() - started, outcome);
                }
            }
            if (error != null) {
                boolean canRetry;
                synchronized (this) { canRetry = attempt == 0 && again && pick(r, tried) != null; }
                if (canRetry) {
                    if (metrics != null) metrics.retry(region);
                    log(Level.FINE, "retrying in another Region: " + region + " answered " + code(error), null);
                    continue;
                }
                throw error;
            }
            return new Attempt(new Result(out.body(), out.region(), out.contentType(), attempt == 1, r.reason));
        }
        throw new NoRouteException("no Region available for workload " + cfg.workloadId
                + " (tried " + String.join(", ", tried) + ")");
    }

    // One HttpTarget per Region, rebuilt if the routing item changes its url or auth.
    private HttpTarget httpTarget(Target t) {
        synchronized (httpTargets) {
            Target seen = httpTargetKeys.get(t.region());
            HttpTarget h = httpTargets.get(t.region());
            if (h != null && seen.url().equals(t.url()) && seen.auth().equals(t.auth())) return h;
            if (h != null) {
                try { h.close(); } catch (Exception ignored) { /* replaced */ }
            }
            if (cfg.httpFactory != null) {
                h = cfg.httpFactory.apply(t);
            } else {
                String cert = cfg.clientCert != null ? cfg.clientCert : System.getenv("XR_CLIENT_CERT");
                String key = cfg.clientKey != null ? cfg.clientKey : System.getenv("XR_CLIENT_KEY");
                h = new HttpTransport(t, cfg.credentialsProvider, cert, key, cfg.caFile);
            }
            httpTargets.put(t.region(), h);
            httpTargetKeys.put(t.region(), t);
            return h;
        }
    }

    // Caller holds the lock.
    private String pick(Route r, List<String> exclude) {
        double now = clock.getAsDouble();
        List<Map.Entry<String, Double>> weighted = new ArrayList<>();
        for (Map.Entry<String, Double> e : r.weights.entrySet()) {
            if (e.getValue() > 0 && usable(r, e.getKey(), exclude, now, true)) weighted.add(e);
        }
        if (!weighted.isEmpty()) {
            weighted = shifted(r, weighted, now, exclude);
            double total = 0;
            for (var e : weighted) total += e.getValue();
            double x = rng.getAsDouble() * total;
            for (var e : weighted) {
                x -= e.getValue();
                if (x < 0) return e.getKey();
            }
            return weighted.get(weighted.size() - 1).getKey();
        }
        // Every weighted Region is saturated or broken: spill to home or a serving Region, rather than queue.
        List<String> order = new ArrayList<>();
        order.add(r.home);
        for (String s : r.serving) if (!s.equals(r.home)) order.add(s);
        for (boolean checkCap : new boolean[] {true, false}) {
            for (String region : order) if (usable(r, region, exclude, now, checkCap)) return region;
        }
        return null;
    }

    /**
     * The outlier shift (caller holds the lock). The Regions considered are the weighted ones plus the serving
     * ones the controller reports (warm, weight 0): traffic moved away from an outlier goes only to them, in
     * proportion to their weights (equally if all are 0). A Region is compared with the Regions that have data;
     * failing that, with the warm Regions that get no traffic (taken as healthy); weighted Regions short of data
     * are waited for.
     */
    private List<Map.Entry<String, Double>> shifted(Route r, List<Map.Entry<String, Double>> weighted, double now,
                                                    List<String> exclude) {
        if (cfg.outlierWindowSeconds <= 0 || cfg.outlierMinRequests <= 0) return weighted;
        Map<String, Double> pool = new LinkedHashMap<>();
        for (var e : weighted) pool.put(e.getKey(), e.getValue());
        List<String> warm = new ArrayList<>();
        warm.add(r.home);
        warm.addAll(r.serving);
        for (String region : warm) if (!pool.containsKey(region) && usable(r, region, exclude, now, true)) pool.put(region, 0.0);
        if (pool.size() < 2) return weighted;
        Map<String, Double> rates = new LinkedHashMap<>();  // null: too few requests to judge
        for (String region : pool.keySet()) {
            int[] w = health(region).window(now, cfg.outlierWindowSeconds);
            rates.put(region, w[0] >= cfg.outlierMinRequests ? (double) w[1] / w[0] : null);
        }
        Map<String, Double> out = new LinkedHashMap<>(pool);
        for (var e : rates.entrySet()) {
            String region = e.getKey();
            Double rate = e.getValue();
            Health h = health(region);
            List<Double> others = new ArrayList<>();
            for (var o : rates.entrySet()) if (!o.getKey().equals(region) && o.getValue() != null) others.add(o.getValue());
            if (others.isEmpty()) {
                for (var o : rates.entrySet()) if (!o.getKey().equals(region) && pool.get(o.getKey()) == 0.0) others.add(0.0);
            }
            boolean outlier = rate != null && rate >= cfg.outlierRate && !others.isEmpty()
                    && rate - others.stream().mapToDouble(Double::doubleValue).min().orElse(0) >= cfg.outlierGap;
            if (outlier) {
                if (h.shift > cfg.outlierProbeShare) {
                    h.shift = cfg.outlierProbeShare;
                    h.shiftAt = now;
                    log(Level.WARNING, "outlier " + region + " (workload " + cfg.workloadId + "): " + Math.round(rate * 100)
                            + "% failures in " + Math.round(cfg.outlierWindowSeconds) + " s, keeping "
                            + Math.round(h.shift * 100) + "% of its traffic", null);
                    if (metrics != null) metrics.outlier(region);
                }
            } else if (h.shift < 1.0 && now - h.shiftAt >= cfg.outlierWindowSeconds) {
                h.shift = Math.min(1.0, h.shift * 2);  // one clear window: twice the share
                h.shiftAt = now;
                if (h.shift >= 1.0) log(Level.INFO, "outlier cleared for " + region + " (workload " + cfg.workloadId + "): full share restored", null);
            }
            if (h.shift < 1.0 && !(h.openUntil > 0 && h.openUntil <= now)) {  // half-open: the probe must get through
                // Receivers: the Regions not shifted themselves; with every Region shifted, nothing moves (it would invert the weights).
                Map<String, Double> receivers = new LinkedHashMap<>();
                for (var o : pool.entrySet()) if (!o.getKey().equals(region) && health(o.getKey()).shift >= 1.0) receivers.put(o.getKey(), o.getValue());
                if (receivers.isEmpty()) continue;
                if (metrics != null) metrics.active(region);  // the controller reads it while the shift holds
                double moved = pool.get(region) * (1.0 - h.shift);
                out.merge(region, -moved, Double::sum);
                double total = 0;
                for (double v : receivers.values()) total += v;
                for (var o : receivers.entrySet()) {
                    out.merge(o.getKey(), moved * (total > 0 ? o.getValue() / total : 1.0 / receivers.size()), Double::sum);
                }
            }
        }
        List<Map.Entry<String, Double>> result = new ArrayList<>();
        for (var o : out.entrySet()) if (o.getValue() > 0) result.add(Map.entry(o.getKey(), o.getValue()));
        return result;
    }

    private boolean usable(Route r, String region, List<String> exclude, double now, boolean checkCap) {
        Health h = health(region);
        boolean closedEnough = h.openUntil <= now && !(h.openUntil > 0 && h.probing);  // half-open: one probe at a time
        return !exclude.contains(region) && r.targets.containsKey(region) && closedEnough
                && (!checkCap || cfg.maxInFlight == null || h.inFlight < cfg.maxInFlight);
    }

    private Health health(String region) { return health.computeIfAbsent(region, k -> new Health()); }

    /**
     * Releases the slot and feeds the circuit. OK resets the failure count and closes a half-open circuit
     * when it was the probe; FAILED counts (or re-opens a half-open circuit at once); NEUTRAL (overload, the
     * caller's error, a stream the caller closed) leaves it alone. Failures while open neither count nor extend.
     */
    private void exit(String region, Outcome outcome, double seconds) {
        String message = null;
        synchronized (this) {
            Health h = health(region);
            double now = clock.getAsDouble();
            boolean probe = h.probing;
            h.inFlight--;
            h.probing = false;
            if (outcome != Outcome.NEUTRAL && cfg.outlierWindowSeconds > 0) {  // the outlier window: OK and FAILED count
                boolean slow = outcome == Outcome.OK && cfg.outlierSlowSeconds != null && seconds > cfg.outlierSlowSeconds;
                int[] b = h.buckets.computeIfAbsent((long) now / 5 * 5, k -> new int[2]);
                b[0]++;
                if (outcome == Outcome.FAILED || slow) b[1]++;
            }
            if (outcome == Outcome.OK) {
                h.failures = 0;
                if (probe) {
                    h.openUntil = 0;
                    message = "circuit closed for " + region + " (workload " + cfg.workloadId + "): probe succeeded";
                }
            } else if (outcome == Outcome.FAILED && h.openUntil <= now) {
                if (probe || h.failures + 1 >= cfg.breakerFailures) {
                    h.openUntil = now + cfg.breakerSeconds;
                    h.failures = 0;
                    if (metrics != null) metrics.circuitOpen(region);
                    if (cfg.outlierWindowSeconds > 0 && h.shift > cfg.outlierProbeShare) {
                        h.shift = cfg.outlierProbeShare;  // comes back at the probe share, not at full weight
                        h.shiftAt = now;
                    }
                    message = "circuit open for " + region + " (workload " + cfg.workloadId + ") for "
                            + cfg.breakerSeconds + " s" + (probe ? ": probe failed" : " after "
                            + cfg.breakerFailures + " consecutive failures");
                } else {
                    h.failures++;
                }
            }
        }
        if (message != null) log(message.startsWith("circuit open") ? Level.WARNING : Level.INFO, message, null);
    }

    private void log(Level level, String message, Throwable error) {
        try {
            logger.log(level, message, error);
        } catch (RuntimeException ignored) {
            // logging must never break requests
        }
    }

    // ------------------------------------------------------------------ routing item cache

    private static final class Route {
        String home;
        Map<String, Target> targets;
        Map<String, Double> weights;
        List<String> serving;
        String reason;
        double loadedAt;
        double updatedAt;

        Route copy() {
            Route c = new Route();
            c.home = home; c.targets = targets; c.weights = weights; c.serving = serving;
            c.reason = reason; c.loadedAt = loadedAt; c.updatedAt = updatedAt;
            return c;
        }
    }

    private static final class Health {
        int inFlight;
        int failures;      // consecutive; only a success resets it
        double openUntil;  // > now: open. > 0 and <= now: half-open, one probe at a time
        boolean probing;
        final Map<Long, int[]> buckets = new HashMap<>();  // outlier window: bucket start -> {requests, failures}
        double shift = 1.0;  // share of this Region's weight it still gets (1 = none moved away)
        double shiftAt;

        /** {requests, failures} over the last {@code seconds}, dropping buckets that fell out of the window. */
        int[] window(double now, double seconds) {
            long floor = (long) now - (long) seconds;
            buckets.keySet().removeIf(k -> k < floor);
            int req = 0, fail = 0;
            for (int[] v : buckets.values()) { req += v[0]; fail += v[1]; }
            return new int[] {req, fail};
        }
    }

    private Route currentRoute() {
        double now = clock.getAsDouble();
        Route r;
        synchronized (this) { r = route; }
        if (r == null || now - r.loadedAt >= cfg.refreshSeconds) {
            Route fresh;
            RuntimeException failure = null;
            try {
                fresh = parse(loadItem.get(), now);
            } catch (NoRouteException e) {
                synchronized (this) {
                    if (route == null) throw e;
                    fresh = backoff(route, now);
                }
            } catch (RuntimeException e) {
                failure = e;
                boolean first;
                synchronized (this) { first = !tableDown; tableDown = true; }
                if (first) {
                    log(Level.WARNING, "cannot read the routing item for workload " + cfg.workloadId
                            + "; keeping the last route and retrying every " + cfg.refreshSeconds + " s", e);
                }
                // Keep serving from the last good route, and wait a refresh interval before the next read:
                // the table being unreachable must neither stop requests nor slow every one of them.
                synchronized (this) { fresh = route != null ? backoff(route, now) : defaultRoute(now); }
            }
            boolean recovered = false;
            synchronized (this) {
                route = fresh;
                if (failure == null && tableDown) { tableDown = false; recovered = true; }
            }
            if (recovered) log(Level.INFO, "routing item for workload " + cfg.workloadId + " readable again", null);
            r = fresh;
        }
        if (now - r.updatedAt > cfg.staleSeconds) {
            Route stale = r.copy();
            stale.weights = Map.of(r.home, 1.0);
            stale.serving = List.of();
            stale.reason = "stale";
            return stale;
        }
        return r;
    }

    private static Route backoff(Route last, double now) {
        Route c = last.copy();
        c.loadedAt = now;
        return c;
    }

    @SuppressWarnings("unchecked")
    private Route parse(Map<String, Object> item, double now) {
        if (item == null) return defaultRoute(now);
        Route r = new Route();
        r.home = (String) item.get("home");
        r.targets = new LinkedHashMap<>();
        for (var e : ((Map<String, Object>) item.get("targets")).entrySet()) {
            Map<String, Object> t = (Map<String, Object>) e.getValue();
            r.targets.put(e.getKey(), new Target(e.getKey(), (String) t.get("endpoint"),
                    (String) t.get("inference_component"), (String) t.get("url"),
                    t.get("auth") != null ? (String) t.get("auth") : "none"));
        }
        r.weights = new LinkedHashMap<>();
        for (var e : ((Map<String, Object>) item.get("weights")).entrySet()) {
            if (r.targets.containsKey(e.getKey())) r.weights.put(e.getKey(), ((Number) e.getValue()).doubleValue());
        }
        r.serving = new ArrayList<>();
        Object serving = item.get("serving");
        if (serving != null) for (Object s : (List<Object>) serving) if (r.targets.containsKey(s)) r.serving.add((String) s);
        Object reason = item.get("reason");
        r.reason = reason != null ? reason.toString() : "";
        r.loadedAt = now;
        r.updatedAt = ((Number) item.get("updated_at")).doubleValue();
        return r;
    }

    private Route defaultRoute(double now) {
        if (cfg.defaultTargets == null || cfg.defaultHome == null) {
            throw new NoRouteException("no routing item for workload " + cfg.workloadId + " and no defaults");
        }
        Route r = new Route();
        r.home = cfg.defaultHome;
        r.targets = new LinkedHashMap<>(cfg.defaultTargets);
        r.weights = Map.of(cfg.defaultHome, 1.0);
        r.serving = List.of();
        r.reason = "default";
        r.loadedAt = now;
        r.updatedAt = now;
        return r;
    }

    // ------------------------------------------------------------------ helpers

    /**
     * What a failed request says about its Region: FAILED (broken: connection or read failure, timeout, 5xx from
     * the model or the service) or NEUTRAL (busy, or the caller's own error: nothing about the Region).
     */
    public static Outcome circuitOutcome(Throwable e) {
        e = unwrap(e);
        if (overloaded(e)) return Outcome.NEUTRAL;
        if (retryable(e)) return Outcome.FAILED;  // no connection was made
        if (e instanceof AwsServiceException ase) {
            String code = ase.awsErrorDetails() != null ? String.valueOf(ase.awsErrorDetails().errorCode()) : "";
            if (SERVICE_ERRORS.contains(code)) return Outcome.FAILED;
            if (ase instanceof ModelErrorException me) {
                Integer status = me.originalStatusCode();
                return status == null || status >= 500 ? Outcome.FAILED : Outcome.NEUTRAL;  // 4xx: the request
            }
            return ase.statusCode() >= 500 ? Outcome.FAILED : Outcome.NEUTRAL;
        }
        if (e instanceof SdkClientException) {
            // Transport trouble after the connection: read timeout, reset, closed connection, API call timeout.
            for (Throwable c = e; c != null; c = c.getCause()) {
                if (c instanceof java.io.IOException || c instanceof java.util.concurrent.TimeoutException
                        || c.getClass().getSimpleName().contains("Timeout")) {
                    return Outcome.FAILED;
                }
                if (c.getCause() == c) break;
            }
        }
        return Outcome.NEUTRAL;  // raised locally (bad parameters, an interrupted thread): not the Region's doing
    }

    /** The destination refused the request because it is busy (shed, throttled, no capacity, the service's own 503), not because it is broken. */
    public static boolean overloaded(Throwable e) {
        e = unwrap(e);
        if (!(e instanceof AwsServiceException ase)) return false;
        String code = ase.awsErrorDetails() != null ? String.valueOf(ase.awsErrorDetails().errorCode()) : "";
        if (code.equals("ThrottlingException") || code.equals("ServiceUnavailable")
                || code.equals("ServiceUnavailableException")) {
            return true;
        }
        if (code.equals("ValidationError") && String.valueOf(ase.getMessage()).contains(NO_CAPACITY)) return true;
        return ase instanceof ModelErrorException me && shedStatus(me);
    }

    /** A 5xx from the model itself (not a shed 503/429): retried only with {@code retryModelErrors}. */
    public static boolean modelError5xx(Throwable e) {
        e = unwrap(e);
        if (!(e instanceof ModelErrorException me)) return false;
        Integer status = me.originalStatusCode();
        return status != null && status >= 500 && !SHED_STATUS.contains(status);
    }

    // A ModelError without OriginalStatusCode is a model failure, not shedding (and Set.of rejects null).
    private static boolean shedStatus(ModelErrorException me) {
        Integer status = me.originalStatusCode();
        return status != null && SHED_STATUS.contains(status);
    }

    private static String code(Throwable e) {
        e = unwrap(e);
        if (e instanceof AwsServiceException ase && ase.awsErrorDetails() != null
                && ase.awsErrorDetails().errorCode() != null) {
            return ase.awsErrorDetails().errorCode();
        }
        return e.getClass().getSimpleName();
    }

    // Table and metrics calls: fail in seconds, not the SDK defaults, so an outage costs little per refresh.
    private static void shortCalls(ClientOverrideConfiguration.Builder o) {
        o.apiCallTimeout(Duration.ofSeconds(5))
                .retryStrategy(AwsRetryStrategy.standardRetryStrategy().toBuilder().maxAttempts(2).build());
    }

    /** True only when the request certainly did not run on the model. */
    public static boolean retryable(Throwable e) {
        e = unwrap(e);
        if (e instanceof AwsServiceException ase) {
            String code = ase.awsErrorDetails() != null ? String.valueOf(ase.awsErrorDetails().errorCode()) : "";
            if (RETRYABLE_CODES.contains(code)) return true;
            if (code.equals("ValidationError") && String.valueOf(ase.getMessage()).contains(NO_CAPACITY)) {
                return true;  // an inference component at zero copies refuses before any model runs
            }
            if (ase instanceof ModelErrorException me) return shedStatus(me);
            return false;
        }
        if (e instanceof SdkClientException) {
            // Connection failures (refused, DNS, unreachable, connect timeout) mean nothing was sent.
            // A read timeout is not safe: the model may have run.
            for (Throwable c = e; c != null; c = c.getCause()) {
                if (c instanceof ConnectException || c instanceof UnknownHostException
                        || c instanceof NoRouteToHostException
                        || c instanceof java.net.http.HttpConnectTimeoutException
                        || c instanceof javax.net.ssl.SSLHandshakeException
                        || c.getClass().getSimpleName().equals("ConnectTimeoutException")) {
                    return true;
                }
                if (c.getCause() == c) break;
            }
        }
        return false;
    }

    private static Throwable unwrap(Throwable e) {
        while ((e instanceof CompletionException || e instanceof ExecutionException) && e.getCause() != null) {
            e = e.getCause();
        }
        return e;
    }

    private static String contentType(Options o) { return o.contentType() != null ? o.contentType() : "application/json"; }

    private static void checkOwned(Options o) {
        List<String> found = new ArrayList<>();
        if (o.customize() != null) {
            InvokeEndpointRequest.Builder probe = InvokeEndpointRequest.builder();
            o.customize().accept(probe);
            InvokeEndpointRequest p = probe.build();
            owned(found, p.endpointName(), p.inferenceComponentName(), p.body(), p.contentType(), p.accept());
        }
        if (o.customizeStream() != null) {
            InvokeEndpointWithResponseStreamRequest.Builder probe = InvokeEndpointWithResponseStreamRequest.builder();
            o.customizeStream().accept(probe);
            InvokeEndpointWithResponseStreamRequest p = probe.build();
            owned(found, p.endpointName(), p.inferenceComponentName(), p.body(), p.contentType(), p.accept());
        }
        if (!found.isEmpty()) {
            throw new IllegalArgumentException("Router sets " + String.join(", ", new java.util.TreeSet<>(found))
                    + " itself: pass the body as the first argument, contentType and accept as options,"
                    + " and remove the others");
        }
    }

    private static void owned(List<String> found, Object endpoint, Object component, Object body, Object ct, Object accept) {
        if (endpoint != null) found.add("EndpointName");
        if (component != null) found.add("InferenceComponentName");
        if (body != null) found.add("Body");
        if (ct != null) found.add("ContentType");
        if (accept != null) found.add("Accept");
    }

    private static double monotonic() { return System.nanoTime() / 1e9; }

    /** Parses XR_ENDPOINT_URLS: a JSON object of Region to https:// URL. A malformed value fails at start. */
    public static Map<String, String> endpointUrlsFromEnv(String raw) {
        if (raw == null || raw.isBlank()) return Map.of();
        Map<String, String> urls = new LinkedHashMap<>();
        String s = raw.strip();
        if (!s.startsWith("{") || !s.endsWith("}")) throw badUrls();
        String inner = s.substring(1, s.length() - 1).strip();
        if (!inner.isEmpty()) {
            // Region names and URLs contain no quotes, commas or colons-in-keys, so a flat split is enough.
            for (String pair : inner.split(",")) {
                int colon = pair.indexOf(':');
                if (colon < 0) throw badUrls();
                String k = unquote(pair.substring(0, colon));
                String v = unquote(pair.substring(colon + 1));
                if (!v.startsWith("https://")) throw badUrls();
                URI.create(v);
                urls.put(k, v);
            }
        }
        return Collections.unmodifiableMap(urls);
    }

    private static String unquote(String s) {
        s = s.strip();
        if (s.length() < 2 || s.charAt(0) != '"' || s.charAt(s.length() - 1) != '"') throw badUrls();
        return s.substring(1, s.length() - 1);
    }

    private static IllegalArgumentException badUrls() {
        return new IllegalArgumentException("XR_ENDPOINT_URLS must be a JSON object of Region to https:// URL");
    }

    /** DynamoDB attribute values to plain Java values (Map, List, String, BigDecimal, Boolean, null). */
    static Map<String, Object> plain(Map<String, AttributeValue> item) {
        Map<String, Object> out = new LinkedHashMap<>();
        item.forEach((k, v) -> out.put(k, plain(v)));
        return out;
    }

    private static Object plain(AttributeValue v) {
        if (v.s() != null) return v.s();
        if (v.n() != null) return new java.math.BigDecimal(v.n());
        if (v.bool() != null) return v.bool();
        if (Boolean.TRUE.equals(v.nul())) return null;
        if (v.hasM()) return plain(v.m());
        if (v.hasL()) {
            List<Object> l = new ArrayList<>();
            for (AttributeValue x : v.l()) l.add(plain(x));
            return l;
        }
        if (v.hasSs()) return new ArrayList<Object>(v.ss());
        return null;
    }

    // ------------------------------------------------------------------ SDK transport

    private static final class SdkTransport implements Transport {
        private final AwsCredentialsProvider credentials;
        private final Map<String, String> endpointUrls;
        private final Map<String, SageMakerRuntimeClient> sync = new ConcurrentHashMap<>();
        private final Map<String, SageMakerRuntimeAsyncClient> async = new ConcurrentHashMap<>();
        private final int maxConnections;

        SdkTransport(AwsCredentialsProvider credentials, Map<String, String> endpointUrls, int maxConnections) {
            this.credentials = credentials;
            this.endpointUrls = endpointUrls;
            this.maxConnections = maxConnections;
        }

        @Override public InvokeEndpointResponse invoke(String region, InvokeEndpointRequest request) {
            return sync.computeIfAbsent(region, r -> {
                var b = SageMakerRuntimeClient.builder().region(Region.of(r))
                        .overrideConfiguration(o -> o.retryStrategy(AwsRetryStrategy.doNotRetry()))
                        // Short connect timeout so a broken Region fails fast; long socket timeout for LLM calls.
                        .httpClientBuilder(ApacheHttpClient.builder().connectionTimeout(Duration.ofSeconds(2))
                                .socketTimeout(Duration.ofSeconds(120)).maxConnections(maxConnections));
                if (credentials != null) b.credentialsProvider(credentials);
                if (endpointUrls.containsKey(r)) b.endpointOverride(URI.create(endpointUrls.get(r)));
                return b.build();
            }).invokeEndpoint(request);
        }

        @Override public void openStream(String region, InvokeEndpointWithResponseStreamRequest request, StreamSink sink) {
            SageMakerRuntimeAsyncClient client = async.computeIfAbsent(region, r -> {
                var b = SageMakerRuntimeAsyncClient.builder().region(Region.of(r))
                        .overrideConfiguration(o -> o.retryStrategy(AwsRetryStrategy.doNotRetry()))
                        .httpClientBuilder(NettyNioAsyncHttpClient.builder().connectionTimeout(Duration.ofSeconds(2))
                                .readTimeout(Duration.ofSeconds(120)).maxConcurrency(maxConnections));
                if (credentials != null) b.credentialsProvider(credentials);
                if (endpointUrls.containsKey(r)) b.endpointOverride(URI.create(endpointUrls.get(r)));
                return b.build();
            });
            CompletableFuture<Void> opened = new CompletableFuture<>();
            AtomicReference<CompletableFuture<Void>> call = new AtomicReference<>();
            var handler = InvokeEndpointWithResponseStreamResponseHandler.builder()
                    .onResponse(r -> { sink.contentType(r.contentType()); opened.complete(null); })
                    .onError(e -> { if (!opened.completeExceptionally(e)) sink.error(e); })
                    .onComplete(sink::end)
                    .subscriber(() -> new Subscriber<ResponseStream>() {
                        private Subscription upstream;

                        @Override public void onSubscribe(Subscription s) {
                            upstream = s;
                            // Demand comes from the reader; cancel also drops the connection so the model stops.
                            sink.subscription(new Subscription() {
                                @Override public void request(long n) { s.request(n); }
                                @Override public void cancel() {
                                    s.cancel();
                                    CompletableFuture<Void> f = call.get();
                                    if (f != null) f.cancel(true);
                                }
                            });
                        }

                        @Override public void onNext(ResponseStream event) {
                            if (event instanceof PayloadPart p) sink.chunk(p.bytes().asByteArray());
                            else upstream.request(1);  // not a chunk: keep the reader's demand whole
                        }

                        @Override public void onError(Throwable t) { /* reported by the handler's onError */ }
                        @Override public void onComplete() { /* reported by the handler's onComplete */ }
                    })
                    .build();
            call.set(client.invokeEndpointWithResponseStream(request, handler));
            try {
                opened.join();
            } catch (CompletionException e) {
                Throwable c = unwrap(e);
                throw c instanceof RuntimeException re ? re : SdkClientException.create(c.getMessage(), c);
            }
        }

        @Override public void close() {
            sync.values().forEach(SageMakerRuntimeClient::close);
            async.values().forEach(SageMakerRuntimeAsyncClient::close);
        }
    }

    // ------------------------------------------------------------------ metrics

    /**
     * What callers see, per Region: RequestLatency, TimeToFirstByte (streams), Requests, Shed (overload only:
     * throttling, 429/503 from the container, no capacity), Errors (every other failure), Retries.
     * Published with PutMetricData so the controller can use them as triggers.
     */
    public static final class Metrics {
        private final String workloadId;
        private final Consumer<List<MetricDatum>> sink;
        private Map<String, TreeMap<Double, Integer>> latency = new TreeMap<>();
        private Map<String, TreeMap<Double, Integer>> ttfbs = new TreeMap<>();
        private Map<String, Integer> counts = new LinkedHashMap<>();

        Metrics(String workloadId, Consumer<List<MetricDatum>> sink) { this.workloadId = workloadId; this.sink = sink; }

        synchronized void request(String region, double seconds, String outcome) {
            // outcome: ok, shed (overload), error, or cancelled (a stream the caller closed early: neither).
            if (outcome.equals("ok")) bump(latency, region, seconds);
            count(region, "Requests");
            if (outcome.equals("shed")) count(region, "Shed");
            else if (outcome.equals("error")) count(region, "Errors");
        }

        synchronized void ttfb(String region, double seconds) { bump(ttfbs, region, seconds); }

        synchronized void retry(String region) { count(region, "Retries"); }
        synchronized void outlier(String region) { count(region, "OutlierShift"); }
        synchronized void circuitOpen(String region) { count(region, "CircuitOpen"); }
        synchronized void active(String region) { count(region, "OutlierActive"); }

        private void count(String region, String name) { counts.merge(region + "\u0000" + name, 1, Integer::sum); }

        private static void bump(Map<String, TreeMap<Double, Integer>> m, String region, double seconds) {
            m.computeIfAbsent(region, k -> new TreeMap<>()).merge(Math.round(seconds * 100) / 100.0, 1, Integer::sum);
        }

        /** Sends and resets the counters. Returns what was sent. Never throws: metrics must not break requests. */
        public List<MetricDatum> flush() {
            Map<String, TreeMap<Double, Integer>> lat, tt;
            Map<String, Integer> cnt;
            synchronized (this) {
                lat = latency; tt = ttfbs; cnt = counts;
                latency = new TreeMap<>(); ttfbs = new TreeMap<>(); counts = new LinkedHashMap<>();
            }
            List<MetricDatum> data = new ArrayList<>();
            for (var series : List.of(Map.entry("RequestLatency", lat), Map.entry("TimeToFirstByte", tt))) {
                for (var e : series.getValue().entrySet()) {
                    List<Map.Entry<Double, Integer>> items = new ArrayList<>(e.getValue().entrySet());
                    for (int i = 0; i < items.size(); i += 150) {  // PutMetricData allows 150 values per datum
                        List<Map.Entry<Double, Integer>> chunk = items.subList(i, Math.min(items.size(), i + 150));
                        data.add(MetricDatum.builder().metricName(series.getKey()).dimensions(dims(e.getKey()))
                                .unit(StandardUnit.SECONDS)
                                .values(chunk.stream().map(Map.Entry::getKey).toList())
                                .counts(chunk.stream().map(x -> (double) x.getValue()).toList()).build());
                    }
                }
            }
            for (var e : cnt.entrySet()) {
                String[] k = e.getKey().split("\u0000");
                data.add(MetricDatum.builder().metricName(k[1]).dimensions(dims(k[0])).unit(StandardUnit.COUNT)
                        .value((double) e.getValue()).build());
            }
            try {
                if (!data.isEmpty()) sink.accept(data);
            } catch (RuntimeException ignored) {
                // metrics must never break requests
            }
            return data;
        }

        private List<Dimension> dims(String region) {
            return Arrays.asList(Dimension.builder().name("Workload").value(workloadId).build(),
                    Dimension.builder().name("Region").value(region).build());
        }
    }

    // ------------------------------------------------------------------ builder

    public static final class Builder {
        private String workloadId;
        private String tableName;
        private String tableRegion;
        private double refreshSeconds = 10;
        private double staleSeconds = 300;
        private Integer maxInFlight;
        private int breakerFailures = 3;
        private double breakerSeconds = 30;
        private double outlierWindowSeconds = 60;
        private int outlierMinRequests = 20;
        private double outlierRate = 0.2;
        private double outlierGap = 0.15;
        private double outlierProbeShare = 0.05;
        private Double outlierSlowSeconds;
        private boolean retryModelErrors;
        private Map<String, Target> defaultTargets;
        private String defaultHome;
        private AwsCredentialsProvider credentialsProvider;
        private Map<String, String> endpointUrls;
        private String metricsNamespace;
        private String metricsRegion;
        private double metricsIntervalSeconds = 60;
        private Transport transport;
        private Function<Target, HttpTarget> httpFactory;
        private String clientCert;
        private String clientKey;
        private String caFile;
        private Supplier<Map<String, Object>> itemLoader;
        private Consumer<List<MetricDatum>> metricsSink;
        private DoubleSupplier clock;
        private DoubleSupplier rng;
        private Log logger;

        public Builder workloadId(String v) { workloadId = v; return this; }
        public Builder tableName(String v) { tableName = v; return this; }
        public Builder tableRegion(String v) { tableRegion = v; return this; }
        public Builder refreshSeconds(double v) { refreshSeconds = v; return this; }
        /** Older routing items are ignored (100% home). */
        public Builder staleSeconds(double v) { staleSeconds = v; return this; }
        /**
         * Per Region, per process; null (default) means no admission control. Each Region's HTTP pool has
         * max(64, maxInFlight) connections.
         */
        public Builder maxInFlight(Integer v) { maxInFlight = v; return this; }
        /** Consecutive failures (connection, read, 5xx) that open a circuit; overload never counts. */
        public Builder breakerFailures(int v) { breakerFailures = v; return this; }
        public Builder breakerSeconds(double v) { breakerSeconds = v; return this; }
        /**
         * Outlier detection (per process): over outlierWindowSeconds (60), a Region with at least
         * outlierMinRequests (20) requests whose failure rate (5xx from the model, connection and read failures,
         * answers slower than outlierSlowSeconds when set) is at least outlierRate (0.2) AND at least outlierGap
         * (0.15) above the best other Region it shares traffic with keeps outlierProbeShare (0.05) of its weight;
         * the rest goes to the other serving Regions. The share doubles back each clear window. 0 disables it.
         */
        public Builder outlierWindowSeconds(double v) { outlierWindowSeconds = v; return this; }
        public Builder outlierMinRequests(int v) { outlierMinRequests = v; return this; }
        public Builder outlierRate(double v) { outlierRate = v; return this; }
        public Builder outlierGap(double v) { outlierGap = v; return this; }
        public Builder outlierProbeShare(double v) { outlierProbeShare = v; return this; }
        public Builder outlierSlowSeconds(Double v) { outlierSlowSeconds = v; return this; }
        /** Retry a 5xx from the model once elsewhere. Off by default: the model may have run the request. */
        public Builder retryModelErrors(boolean v) { retryModelErrors = v; return this; }
        /** Used only if the table has no item or is unreachable at start. */
        public Builder defaults(String home, Map<String, Target> targets) { defaultHome = home; defaultTargets = targets; return this; }
        /** Credentials for every AWS call (the Python {@code session}): for example an assumed invoker role. */
        public Builder credentialsProvider(AwsCredentialsProvider v) { credentialsProvider = v; return this; }
        /** Per-Region SageMaker Runtime URLs (interface endpoints). Default: XR_ENDPOINT_URLS (JSON). */
        public Builder endpointUrls(Map<String, String> v) { endpointUrls = v; return this; }
        /** Publishes caller-side metrics to this CloudWatch namespace. Needs cloudwatch:PutMetricData. */
        public Builder metricsNamespace(String v) { metricsNamespace = v; return this; }
        public Builder metricsRegion(String v) { metricsRegion = v; return this; }
        /** 0 disables the background flush (call {@code metrics().flush()} yourself). */
        public Builder metricsIntervalSeconds(double v) { metricsIntervalSeconds = v; return this; }
        /** Where to log table outages, circuit opens and retries. Default: java.util.logging, logger Router. */
        public Builder logger(Log v) { logger = v; return this; }
        /**
         * Client certificate chain and PKCS#8 key (PEM file paths) for EKS targets with auth "mtls".
         * Default: the XR_CLIENT_CERT and XR_CLIENT_KEY environment variables.
         */
        public Builder clientCert(String certPath, String keyPath) { clientCert = certPath; clientKey = keyPath; return this; }
        /** PEM file of CA certificates to trust for EKS targets instead of the JDK's (for tests and private CAs). */
        public Builder caFile(String path) { caFile = path; return this; }
        // Injection points for tests.
        public Builder transport(Transport v) { transport = v; return this; }
        /** Makes the {@link HttpTarget} for a Region that has a url; default {@link HttpTransport}. */
        public Builder httpTargetFactory(Function<Target, HttpTarget> v) { httpFactory = v; return this; }
        public Builder itemLoader(Supplier<Map<String, Object>> v) { itemLoader = v; return this; }
        public Builder metricsSink(Consumer<List<MetricDatum>> v) { metricsSink = v; return this; }
        public Builder clock(DoubleSupplier v) { clock = v; return this; }
        public Builder rng(DoubleSupplier v) { rng = v; return this; }

        public Router build() {
            if (workloadId == null) throw new IllegalArgumentException("workloadId is required");
            if (itemLoader == null && (tableName == null || tableRegion == null)) {
                throw new IllegalArgumentException("tableName and tableRegion are required");
            }
            return new Router(this);
        }
    }
}
