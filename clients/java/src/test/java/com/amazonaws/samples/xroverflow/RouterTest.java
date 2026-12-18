// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
// The same cases as tests/test_router.py, against a fake SageMaker Runtime transport. No AWS access.
package com.amazonaws.samples.xroverflow;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNotEquals;
import static org.junit.jupiter.api.Assertions.assertSame;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import java.net.ConnectException;
import java.net.SocketTimeoutException;
import java.net.UnknownHostException;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.function.Consumer;
import java.util.logging.Level;

import org.reactivestreams.Subscription;

import org.junit.jupiter.api.Test;

import software.amazon.awssdk.awscore.exception.AwsErrorDetails;
import software.amazon.awssdk.awscore.exception.AwsServiceException;
import software.amazon.awssdk.core.SdkBytes;
import software.amazon.awssdk.core.exception.SdkClientException;
import software.amazon.awssdk.services.cloudwatch.model.MetricDatum;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.sagemakerruntime.model.InvokeEndpointRequest;
import software.amazon.awssdk.services.sagemakerruntime.model.InvokeEndpointResponse;
import software.amazon.awssdk.services.sagemakerruntime.model.InvokeEndpointWithResponseStreamRequest;
import software.amazon.awssdk.services.sagemakerruntime.model.ModelErrorException;

class RouterTest {
    static final double NOW = 1_000_000;
    static final byte[] BODY = "{}".getBytes(StandardCharsets.UTF_8);

    static AwsServiceException svcError(String code, String message) {
        return AwsServiceException.builder().message(message)
                .awsErrorDetails(AwsErrorDetails.builder().errorCode(code).errorMessage(message).build()).build();
    }

    static AwsServiceException modelErrorWithoutStatus() {
        return ModelErrorException.builder().message("model error")
                .awsErrorDetails(AwsErrorDetails.builder().errorCode("ModelError").build()).build();
    }

    static AwsServiceException modelError(int originalStatus) {
        return ModelErrorException.builder().originalStatusCode(originalStatus).message("model error")
                .awsErrorDetails(AwsErrorDetails.builder().errorCode("ModelError").build()).build();
    }

    static Map<String, Object> item(Map<String, Object> weights, double updatedAt, List<String> serving) {
        Map<String, Object> targets = new LinkedHashMap<>();
        targets.put("eu-central-1", Map.of("endpoint", "chat-euc1", "inference_component", "chat-euc1-ic"));
        targets.put("eu-south-2", Map.of("endpoint", "chat-eus2", "inference_component", "chat-eus2-ic"));
        targets.put("eu-north-1", Map.of("endpoint", "chat-eun1"));
        Map<String, Object> i = new HashMap<>();
        i.put("workload_id", "chat-eu");
        i.put("home", "eu-central-1");
        i.put("reason", "test");
        i.put("updated_at", updatedAt);
        i.put("weights", weights);
        i.put("serving", serving);
        i.put("targets", targets);
        return i;
    }

    static Map<String, Object> item(Map<String, Object> weights) {
        return item(weights, NOW, List.of("eu-central-1", "eu-south-2"));
    }

    static Map<String, Object> weights(Object... kv) {
        Map<String, Object> m = new LinkedHashMap<>();
        for (int i = 0; i < kv.length; i += 2) m.put((String) kv[i], kv[i + 1]);
        return m;
    }

    /** Records every request; throws the scripted error for a Region, else answers ok-REGION. */
    static final class FakeTransport implements Router.Transport {
        final Map<String, RuntimeException> script;
        final Map<String, List<Object>> calls = new LinkedHashMap<>();
        Consumer<Router.StreamSink> stream;  // what an opened stream does; default: chunks a, b and the end

        FakeTransport(Map<String, RuntimeException> script) { this.script = script; }

        int count(String region) { return calls.getOrDefault(region, List.of()).size(); }

        @Override public InvokeEndpointResponse invoke(String region, InvokeEndpointRequest request) {
            calls.computeIfAbsent(region, k -> new ArrayList<>()).add(request);
            RuntimeException e = script.get(region);
            if (e != null) throw e;
            return InvokeEndpointResponse.builder().body(SdkBytes.fromUtf8String("ok-" + region))
                    .contentType("application/json").build();
        }

        @Override public void openStream(String region, InvokeEndpointWithResponseStreamRequest request,
                                         Router.StreamSink sink) {
            calls.computeIfAbsent(region, k -> new ArrayList<>()).add(request);
            RuntimeException e = script.get(region);
            if (e != null) throw e;
            if (stream != null) { stream.accept(sink); return; }
            sink.chunk("a".getBytes(StandardCharsets.UTF_8));
            sink.chunk("b".getBytes(StandardCharsets.UTF_8));
            sink.end();
        }
    }

    record Made(Router router, FakeTransport transport) {}

    static Made make(Map<String, Object> routingItem, Map<String, RuntimeException> script, Consumer<Router.Builder> extra) {
        FakeTransport t = new FakeTransport(script);
        long[] seed = {7};
        Router.Builder b = Router.builder().workloadId("chat-eu").tableName("xr-overflow-state").tableRegion("eu-central-1")
                .logger(QUIET).transport(t).itemLoader(() -> routingItem).clock(() -> NOW).endpointUrls(Map.of())
                .rng(() -> { seed[0] = (seed[0] * 16807) % 2147483647; return seed[0] / 2147483647.0; });
        if (extra != null) extra.accept(b);
        return new Made(b.build(), t);
    }

    static Made make(Map<String, Object> routingItem) { return make(routingItem, new HashMap<>(), null); }

    static final Router.Log QUIET = (level, message, error) -> {};

    /** Records what the router logs. */
    static final class Logged implements Router.Log {
        final List<String> lines = new ArrayList<>();
        @Override public synchronized void log(Level level, String message, Throwable error) { lines.add(level + " " + message); }
        synchronized long count(String part) { return lines.stream().filter(l -> l.contains(part)).count(); }
    }

    /** A subscription that records demand and cancellation. */
    static final class Sub implements Subscription {
        final AtomicInteger requested = new AtomicInteger();
        volatile boolean cancelled;
        @Override public void request(long n) { requested.addAndGet((int) n); }
        @Override public void cancel() { cancelled = true; }
    }

    static Map<String, Double> counts(List<MetricDatum> data) {
        Map<String, Double> by = new HashMap<>();
        for (MetricDatum d : data) {
            if (d.value() != null) by.merge(d.metricName() + "/" + d.dimensions().get(1).value(), d.value(), Double::sum);
        }
        return by;
    }

    static final Consumer<Router.Builder> METRICS = b -> b.metricsNamespace("XrOverflow/Router")
            .metricsSink(d -> {}).metricsIntervalSeconds(0);

    static String text(byte[] b) { return new String(b, StandardCharsets.UTF_8); }

    static String drain(Router.Stream s) {
        StringBuilder out = new StringBuilder();
        for (byte[] c : s) out.append(text(c));
        return out.toString();
    }

    @Test void weightedSplit() {
        Router r = make(item(weights("eu-central-1", 0.8, "eu-south-2", 0.2, "eu-north-1", 0))).router();
        Map<String, Integer> served = new HashMap<>();
        for (int i = 0; i < 2000; i++) served.merge(r.invoke(BODY).region(), 1, Integer::sum);
        assertTrue(Math.abs(served.getOrDefault("eu-south-2", 0) / 2000.0 - 0.2) < 0.03, served.toString());
        assertFalse(served.containsKey("eu-north-1"));
    }

    @Test void migrationExampleArgumentsResponseAndStream() {
        Made m = make(item(weights("eu-central-1", 1)));
        Router.Result res = m.router().invoke("{\"inputs\": \"hi\"}".getBytes(StandardCharsets.UTF_8),
                Router.Options.json().withAccept("application/json").withCustomize(b -> b.customAttributes("trace=1")));
        assertEquals("ok-eu-central-1", text(res.body()));
        assertEquals("eu-central-1", res.region());
        assertEquals("application/json", res.contentType());
        assertFalse(res.retried());
        InvokeEndpointRequest call = (InvokeEndpointRequest) m.transport().calls.get("eu-central-1").get(0);
        assertEquals("chat-euc1", call.endpointName());
        assertEquals("chat-euc1-ic", call.inferenceComponentName());
        assertEquals("application/json", call.accept());
        assertEquals("trace=1", call.customAttributes());
        try (Router.Stream s = m.router().invokeStream(BODY)) {
            assertEquals("eu-central-1", s.region());
            assertEquals("ab", drain(s));
        }
    }

    @Test void ownedArgumentsAreRejectedBeforeSending() {
        Made m = make(item(weights("eu-central-1", 0.5, "eu-south-2", 0.5)));
        List<Consumer<InvokeEndpointRequest.Builder>> plain = List.of(b -> b.endpointName("x"),
                b -> b.inferenceComponentName("x"), b -> b.body(SdkBytes.fromUtf8String("x")),
                b -> b.contentType("x"), b -> b.accept("x"));
        for (var c : plain) {
            var e = assertThrows(IllegalArgumentException.class,
                    () -> m.router().invoke(BODY, Router.Options.json().withCustomize(c)));
            assertTrue(e.getMessage().startsWith("Router sets"));
        }
        assertThrows(IllegalArgumentException.class, () -> m.router().invokeStream(BODY,
                Router.Options.json().withCustomizeStream(b -> b.endpointName("x"))));
        assertTrue(m.transport().calls.isEmpty());
    }

    @Test void endpointUrlsFromTheEnvironment() {
        assertEquals(Map.of("eu-north-1", "https://vpce-1.example"),
                Router.endpointUrlsFromEnv("{\"eu-north-1\": \"https://vpce-1.example\"}"));
        assertEquals(Map.of(), Router.endpointUrlsFromEnv(null));
        assertEquals(Map.of(), Router.endpointUrlsFromEnv("{}"));
        assertThrows(IllegalArgumentException.class, () -> Router.endpointUrlsFromEnv("{\"eu-north-1\": \"http://plain\"}"));
        assertThrows(IllegalArgumentException.class, () -> Router.endpointUrlsFromEnv("not json"));
    }

    @Test void retryOnceWhenTheModelDidNotRun() {
        Made m = make(item(weights("eu-central-1", 1, "eu-south-2", 0)),
                new HashMap<>(Map.of("eu-central-1", svcError("ThrottlingException", "slow down"))), null);
        Router.Result res = m.router().invoke(BODY);
        assertTrue(res.retried());
        assertNotEquals("eu-central-1", res.region());
    }

    @Test void aContainerSheddingLoadIsRetried() {
        Made m = make(item(weights("eu-central-1", 1)), new HashMap<>(Map.of("eu-central-1", modelError(503))), null);
        assertTrue(m.router().invoke(BODY).retried());
    }

    @Test void aComponentWithoutCapacityIsRetried() {
        String msg = "Inference Component has no capacity to process this request. ApplicationAutoScaling may be in-progress";
        Made m = make(item(weights("eu-central-1", 1)),
                new HashMap<>(Map.of("eu-central-1", svcError("ValidationError", msg))), null);
        Router.Result res = m.router().invoke(BODY);
        assertTrue(res.retried());
        assertEquals("eu-south-2", res.region());
    }

    @Test void noRetryWhenTheModelMayHaveRun() {
        RuntimeException readTimeout = SdkClientException.create("Unable to execute HTTP request: Read timed out",
                new SocketTimeoutException("Read timed out"));
        for (RuntimeException err : List.of(readTimeout, modelError(500), svcError("ValidationError", "bad input"))) {
            Made m = make(item(weights("eu-central-1", 1)), new HashMap<>(Map.of("eu-central-1", err)), null);
            assertSame(err, assertThrows(RuntimeException.class, () -> m.router().invoke(BODY)));
            assertEquals(Set.of("eu-central-1"), m.transport().calls.keySet(), err.getMessage() + " must not be retried");
        }
    }

    @Test void connectionErrorsAreRetryableReadTimeoutsAreNot() {
        assertTrue(Router.retryable(SdkClientException.create("connect", new ConnectException("Connection refused"))));
        assertTrue(Router.retryable(SdkClientException.create("dns", new UnknownHostException("runtime.sagemaker.x"))));
        class ConnectTimeoutException extends java.io.InterruptedIOException {}
        assertTrue(Router.retryable(SdkClientException.create("timeout", new ConnectTimeoutException())));
        assertTrue(Router.retryable(new java.util.concurrent.CompletionException(
                SdkClientException.create("connect", new ConnectException("refused")))));
        assertFalse(Router.retryable(SdkClientException.create("read", new SocketTimeoutException("Read timed out"))));
        assertFalse(Router.retryable(new RuntimeException("anything else")));
    }

    @Test void theStreamHoldsItsInFlightSlotUntilDone() {
        Router r = make(item(weights("eu-central-1", 1)), new HashMap<>(), b -> b.maxInFlight(1)).router();
        Router.Stream s = r.invokeStream(BODY);
        // The slot is held: with maxInFlight 1, the next call spills to the other serving Region.
        assertEquals("eu-south-2", r.invoke(BODY).region());
        drain(s);
        assertEquals("eu-central-1", r.invoke(BODY).region());  // released at the end
    }

    @Test void closingAStreamEarlyReleasesTheSlot() {
        Router r = make(item(weights("eu-central-1", 1)), new HashMap<>(), b -> b.maxInFlight(1)).router();
        Router.Stream s = r.invokeStream(BODY);
        s.close();
        s.close();  // idempotent
        assertEquals("eu-central-1", r.invoke(BODY).region());
    }

    @Test void aColdRegionIsNeverUsedForARetry() {
        AwsServiceException throttle = svcError("ThrottlingException", "slow down");
        Made m = make(item(weights("eu-central-1", 1), NOW, List.of("eu-central-1")),
                new HashMap<>(Map.of("eu-central-1", throttle)), null);
        assertSame(throttle, assertThrows(AwsServiceException.class, () -> m.router().invoke(BODY)));
        assertEquals(Set.of("eu-central-1"), m.transport().calls.keySet());
    }

    @Test void aStaleItemFallsBackToHome() {
        Router r = make(item(weights("eu-central-1", 0.5, "eu-south-2", 0.5), NOW - 3600,
                List.of("eu-central-1", "eu-south-2"))).router();
        Set<String> regions = new LinkedHashSet<>();
        for (int i = 0; i < 50; i++) regions.add(r.invoke(BODY).region());
        assertEquals(Set.of("eu-central-1"), regions);
    }

    @Test void admissionControlSpillsWhenHomeIsFull() {
        Router r = make(item(weights("eu-central-1", 1)), new HashMap<>(), b -> b.maxInFlight(1)).router();
        try (Router.Stream s = r.invokeStream(BODY)) {  // one request in flight at home
            assertEquals("eu-south-2", r.invoke(BODY).region());
        }
    }

    @Test void theCircuitOpensAfterRepeatedFailures() {
        Map<String, RuntimeException> script = new HashMap<>(Map.of("eu-central-1", svcError("InternalDependencyException", "down")));
        Made m = make(item(weights("eu-central-1", 1)), script, b -> b.breakerFailures(2));
        m.router().invoke(BODY);
        m.router().invoke(BODY);  // each retried elsewhere
        script.remove("eu-central-1");
        int before = m.transport().count("eu-central-1");
        for (int i = 0; i < 5; i++) assertEquals("eu-south-2", m.router().invoke(BODY).region());  // home skipped while open
        assertEquals(before, m.transport().count("eu-central-1"));
    }

    @Test void overloadIsRetriedButNeverOpensTheCircuit() {
        // Round 15 (fix 29): two Regions shedding 503s under load opened both circuits and refused 83% of requests.
        String noCap = "Inference Component has no capacity to process this request";
        for (RuntimeException err : List.of(modelError(503), svcError("ThrottlingException", "slow down"),
                svcError("ValidationError", noCap))) {
            assertTrue(Router.overloaded(err));
            Made m = make(item(weights("eu-central-1", 1)), new HashMap<>(Map.of("eu-central-1", err)), b -> b.breakerFailures(2));
            for (int i = 0; i < 5; i++) assertEquals("eu-south-2", m.router().invoke(BODY).region());
        }
        Map<String, RuntimeException> script = new HashMap<>(Map.of("eu-central-1", modelError(503)));
        Made m = make(item(weights("eu-central-1", 1)), script, b -> b.breakerFailures(2));
        for (int i = 0; i < 4; i++) m.router().invoke(BODY);
        script.remove("eu-central-1");
        int before = m.transport().count("eu-central-1");
        assertEquals("eu-central-1", m.router().invoke(BODY).region());  // home still tried: no circuit opened
        assertEquals(before + 1, m.transport().count("eu-central-1"));
        assertTrue(Router.overloaded(svcError("ServiceUnavailable", "down")));  // the service's own 503: busy, not broken
        assertFalse(Router.overloaded(svcError("InternalDependencyException", "down")));
    }

    @Test void aMissingItemUsesTheDefaultsOrFails() {
        Router r = make(null, new HashMap<>(), b -> b.defaults("eu-central-1",
                Map.of("eu-central-1", new Router.Target("eu-central-1", "chat-euc1")))).router();
        assertEquals("eu-central-1", r.invoke(BODY).region());
        assertThrows(Router.NoRouteException.class, () -> make(null).router().invoke(BODY));
    }

    @Test void anUnreachableTableKeepsTheLastGoodRoute() {
        double[] now = {NOW};
        boolean[] fail = {false};
        Map<String, Object> it = item(weights("eu-central-1", 0, "eu-south-2", 1));
        int[] reads = {0};
        Logged log = new Logged();
        Router r = Router.builder().workloadId("chat-eu").transport(new FakeTransport(new HashMap<>())).logger(log)
                .itemLoader(() -> { reads[0]++; if (fail[0]) throw new RuntimeException("table down"); return it; })
                .clock(() -> now[0]).endpointUrls(Map.of()).build();
        assertEquals("eu-south-2", r.invoke(BODY).region());
        fail[0] = true;
        now[0] += 20;  // past refreshSeconds, before staleSeconds
        for (int i = 0; i < 5; i++) assertEquals("eu-south-2", r.invoke(BODY).region());
        assertEquals(2, reads[0], "a failed read waits a refresh interval before the next one");
        now[0] += 10;
        assertEquals("eu-south-2", r.invoke(BODY).region());
        assertEquals(3, reads[0]);
        assertEquals(1, log.count("WARNING cannot read the routing item"), log.lines.toString());  // once per outage
        fail[0] = false;
        now[0] += 10;
        r.invoke(BODY);
        assertEquals(1, log.count("readable again"));
        fail[0] = true;
        now[0] += 10;
        r.invoke(BODY);
        assertEquals(2, log.count("WARNING cannot read the routing item"));  // a new outage logs again
    }

    @Test void aModelErrorWithoutStatusIsNotRetriedAndReleasesTheSlot() {
        AwsServiceException err = modelErrorWithoutStatus();
        assertFalse(Router.retryable(err));
        assertFalse(Router.overloaded(err));
        Map<String, RuntimeException> script = new HashMap<>(Map.of("eu-central-1", err));
        Made m = make(item(weights("eu-central-1", 1)), script, METRICS.andThen(b -> b.maxInFlight(1).breakerFailures(2)));
        assertSame(err, assertThrows(AwsServiceException.class, () -> m.router().invoke(BODY)));
        assertEquals(Set.of("eu-central-1"), m.transport().calls.keySet());
        assertEquals(1.0, counts(m.router().metrics().flush()).get("Errors/eu-central-1"));
        script.clear();
        assertEquals("eu-central-1", m.router().invoke(BODY).region());  // slot back (one failure counted, circuit still closed)
    }

    @Test void anOpenCircuitRecoversAfterBreakerSeconds() {
        double[] now = {NOW};
        Map<String, RuntimeException> script = new HashMap<>(Map.of("eu-central-1", svcError("InternalDependencyException", "down")));
        Made m = make(item(weights("eu-central-1", 1)), script, b -> b.breakerFailures(1).breakerSeconds(30).clock(() -> now[0]).outlierWindowSeconds(0));
        assertEquals("eu-south-2", m.router().invoke(BODY).region());  // opens home, retried
        script.clear();
        now[0] += 29;
        assertEquals("eu-south-2", m.router().invoke(BODY).region());
        now[0] += 1;
        assertEquals("eu-central-1", m.router().invoke(BODY).region());
    }

    @Test void everyCircuitOpenRaisesNoRoute() {
        AwsServiceException down = svcError("InternalDependencyException", "down");
        Logged log = new Logged();
        Made m = make(item(weights("eu-central-1", 1)), new HashMap<>(Map.of("eu-central-1", down, "eu-south-2", down)),
                b -> b.breakerFailures(1).logger(log));
        assertSame(down, assertThrows(AwsServiceException.class, () -> m.router().invoke(BODY)));
        assertEquals(2, log.count("WARNING circuit open"), log.lines.toString());
        assertThrows(Router.NoRouteException.class, () -> m.router().invoke(BODY));
    }

    @Test void theRetryRegionFailingTooRaisesItsErrorAndReleasesBothSlots() {
        AwsServiceException throttle = svcError("ThrottlingException", "slow down");
        AwsServiceException down = svcError("InternalDependencyException", "down");
        Map<String, RuntimeException> script = new HashMap<>(Map.of("eu-central-1", throttle, "eu-south-2", down));
        Made m = make(item(weights("eu-central-1", 1)), script, b -> b.maxInFlight(1));
        assertSame(down, assertThrows(AwsServiceException.class, () -> m.router().invoke(BODY)));
        assertEquals(1, m.transport().count("eu-central-1"));
        assertEquals(1, m.transport().count("eu-south-2"));  // one retry only
        script.clear();
        assertEquals("eu-central-1", m.router().invoke(BODY).region());
        try (Router.Stream s = m.router().invokeStream(BODY)) {
            assertEquals("eu-south-2", m.router().invoke(BODY).region());  // home's slot held by s, south free
        }
    }

    @Test void modelError429ModelNotReadyAndInternalDependencyAreRetried() {
        for (RuntimeException err : List.of(modelError(429), svcError("ModelNotReadyException", "loading"),
                svcError("InternalDependencyException", "dependency"))) {
            Made m = make(item(weights("eu-central-1", 1)), new HashMap<>(Map.of("eu-central-1", err)), null);
            Router.Result res = m.router().invoke(BODY);
            assertTrue(res.retried(), err.getMessage());
            assertEquals("eu-south-2", res.region());
        }
        assertTrue(Router.overloaded(modelError(429)));
        assertFalse(Router.overloaded(svcError("ModelNotReadyException", "loading")));
        assertFalse(Router.overloaded(svcError("InternalDependencyException", "dependency")));
    }

    @Test void shedCountsOnlyOverloadOtherRetryableErrorsCountAsErrors() {
        Made busy = make(item(weights("eu-central-1", 1)),
                new HashMap<>(Map.of("eu-central-1", svcError("ThrottlingException", "slow down"))), METRICS);
        busy.router().invoke(BODY);
        Map<String, Double> b = counts(busy.router().metrics().flush());
        assertEquals(1.0, b.get("Shed/eu-central-1"));
        assertFalse(b.containsKey("Errors/eu-central-1"));
        Made broken = make(item(weights("eu-central-1", 1)),
                new HashMap<>(Map.of("eu-central-1", svcError("InternalDependencyException", "down"))), METRICS);
        broken.router().invoke(BODY);
        Map<String, Double> e = counts(broken.router().metrics().flush());
        assertEquals(1.0, e.get("Errors/eu-central-1"));
        assertEquals(1.0, e.get("Retries/eu-central-1"));
        assertFalse(e.containsKey("Shed/eu-central-1"));
    }

    // ---------------------------------------------------------------- breaker: half-open probe, what counts

    static RuntimeException refused() {
        return SdkClientException.create("connect", new ConnectException("Connection refused"));
    }

    @Test void aHalfOpenCircuitLetsOneProbeThrough() {
        // After breakerSeconds one request probes the Region; a failed probe re-opens at once, a success closes.
        double[] now = {NOW};
        Map<String, RuntimeException> script = new HashMap<>(Map.of("eu-central-1", refused()));
        // outlierWindowSeconds 0: the breaker alone (with it on, a closed circuit returns at the probe share, tested below)
        Made m = make(item(weights("eu-central-1", 1)), script, b -> b.breakerFailures(3).breakerSeconds(30).clock(() -> now[0]).outlierWindowSeconds(0));
        for (int i = 0; i < 3; i++) m.router().invoke(BODY);
        now[0] += 31;
        assertEquals("eu-south-2", m.router().invoke(BODY).region());  // the probe failed, retried elsewhere
        assertEquals(4, m.transport().count("eu-central-1"));
        for (int i = 0; i < 3; i++) m.router().invoke(BODY);
        assertEquals(4, m.transport().count("eu-central-1"));  // re-opened by that one failure
        now[0] += 31;
        script.clear();
        assertEquals("eu-central-1", m.router().invoke(BODY).region());  // probe succeeded: closed
        for (int i = 0; i < 3; i++) assertEquals("eu-central-1", m.router().invoke(BODY).region());
    }

    @Test void onlyOneRequestProbesAHalfOpenRegion() throws Exception {
        double[] now = {NOW};
        Map<String, RuntimeException> script = new HashMap<>(Map.of("eu-central-1", refused()));
        Made m = make(item(weights("eu-central-1", 1)), script, b -> b.breakerFailures(1).breakerSeconds(30).clock(() -> now[0]).outlierWindowSeconds(0));
        m.router().invoke(BODY);
        now[0] += 31;
        script.clear();
        try (Router.Stream probe = m.router().invokeStream(BODY)) {  // the probe is in flight while the stream is open
            assertEquals("eu-central-1", probe.region());
            assertEquals("eu-south-2", m.router().invoke(BODY).region());  // not a second probe
            drain(probe);
        }
        assertEquals("eu-central-1", m.router().invoke(BODY).region());  // closed by the probe's success
    }

    @Test void readTimeoutsAnd5xxCountTowardTheCircuitThoughNotRetried() {
        RuntimeException readTimeout = SdkClientException.create("Unable to execute HTTP request: Read timed out",
                new SocketTimeoutException("Read timed out"));
        for (RuntimeException err : List.of(readTimeout, SdkClientException.create("reset", new java.io.IOException("Connection reset")),
                modelError(500), modelErrorWithoutStatus())) {
            assertEquals(Router.Outcome.FAILED, Router.circuitOutcome(err), err.getMessage());
            Made m = make(item(weights("eu-central-1", 1)), new HashMap<>(Map.of("eu-central-1", err)), b -> b.breakerFailures(3));
            for (int i = 0; i < 3; i++) assertThrows(RuntimeException.class, () -> m.router().invoke(BODY));
            assertEquals("eu-south-2", m.router().invoke(BODY).region(), err.getMessage());  // circuit open: home skipped
            assertEquals(3, m.transport().count("eu-central-1"));
        }
    }

    @Test void callersErrorsAndOverloadAreNeutralForTheCircuit() {
        for (RuntimeException err : List.of(modelError(400), svcError("ValidationError", "bad input"),
                svcError("ServiceUnavailable", "down"), modelError(503), new IllegalStateException("local"))) {
            assertEquals(Router.Outcome.NEUTRAL, Router.circuitOutcome(err), err.getMessage());
        }
        Map<String, RuntimeException> script = new HashMap<>(Map.of("eu-central-1", refused()));
        Made m = make(item(weights("eu-central-1", 1)), script, b -> b.breakerFailures(2));
        m.router().invoke(BODY);  // failure 1
        script.put("eu-central-1", modelError(503));
        m.router().invoke(BODY);  // shed: neutral, the count stays
        script.put("eu-central-1", refused());
        m.router().invoke(BODY);  // failure 2: open
        script.clear();
        assertEquals("eu-south-2", m.router().invoke(BODY).region());
        assertEquals(3, m.transport().count("eu-central-1"));
    }

    @Test void aMidStreamErrorCountsAsAFailure() {
        Made m = make(item(weights("eu-central-1", 1)), new HashMap<>(), METRICS.andThen(b -> b.breakerFailures(1)));
        RuntimeException broke = SdkClientException.create("connection reset");
        m.transport().stream = sink -> { sink.chunk("a".getBytes(StandardCharsets.UTF_8)); sink.error(broke); };
        Router.Stream s = m.router().invokeStream(BODY);
        assertSame(broke, assertThrows(RuntimeException.class, () -> drain(s)));
        s.close();
        m.transport().stream = null;
        assertEquals("eu-south-2", m.router().invoke(BODY).region());  // home's circuit opened
        assertEquals(1.0, counts(m.router().metrics().flush()).get("Errors/eu-central-1"));
    }

    @Test void closingAStreamEarlyIsNotAFailureAndCancelsIt() {
        Made m = make(item(weights("eu-central-1", 1)), new HashMap<>(), METRICS.andThen(b -> b.breakerFailures(1).maxInFlight(1)));
        Sub sub = new Sub();
        m.transport().stream = sink -> {
            sink.subscription(sub);
            sink.contentType("text/event-stream");
            sink.chunk("a".getBytes(StandardCharsets.UTF_8));  // and never ends
        };
        for (int i = 0; i < 3; i++) {
            try (Router.Stream s = m.router().invokeStream(BODY)) {
                assertEquals("text/event-stream", s.contentType());
                assertEquals("a", text(s.iterator().next()));
            }
            assertTrue(sub.cancelled, "close cancels the response so the model stops");
            sub.cancelled = false;
        }
        m.transport().stream = null;
        assertEquals("eu-central-1", m.router().invoke(BODY).region());  // no circuit opened, slot back
        Map<String, Double> c = counts(m.router().metrics().flush());
        assertFalse(c.containsKey("Errors/eu-central-1"), c.toString());
        assertEquals(4.0, c.get("Requests/eu-central-1"));
    }

    @Test void aStreamNeverReadReleasesItsSlotOnClose() {
        Made m = make(item(weights("eu-central-1", 1)), new HashMap<>(), b -> b.breakerFailures(1).maxInFlight(1));
        Sub sub = new Sub();
        m.transport().stream = sink -> sink.subscription(sub);
        Router.Stream s = m.router().invokeStream(BODY);
        assertEquals("eu-south-2", m.router().invoke(BODY).region());
        s.close();
        assertTrue(sub.cancelled);
        assertFalse(s.iterator().hasNext());
        m.transport().stream = null;
        assertEquals("eu-central-1", m.router().invoke(BODY).region());
    }

    @Test void theStreamAsksForABoundedNumberOfChunks() throws Exception {
        Made m = make(item(weights("eu-central-1", 1)), new HashMap<>(), null);
        Sub sub = new Sub();
        Router.StreamSink[] sinkRef = new Router.StreamSink[1];
        m.transport().stream = sink -> { sink.subscription(sub); sinkRef[0] = sink; };
        try (Router.Stream s = m.router().invokeStream(BODY)) {
            assertEquals(Router.Stream.CAPACITY, sub.requested.get());
            Thread producer = new Thread(() -> {
                for (int i = 0; i < 1000; i++) sinkRef[0].chunk(new byte[] {1});
                sinkRef[0].end();
            });
            producer.start();
            int n = 0;
            for (byte[] c : s) n++;
            producer.join(5000);
            assertEquals(1000, n);
            assertEquals(Router.Stream.CAPACITY + 1000, sub.requested.get());  // one more per chunk read
        }
    }

    @Test void closeWaitsForARunningFlushAndFlushesTheRest() throws Exception {
        List<MetricDatum> sent = java.util.Collections.synchronizedList(new ArrayList<>());
        CountDownLatch flushing = new CountDownLatch(1);
        AtomicInteger calls = new AtomicInteger();
        Made m = make(item(weights("eu-central-1", 1)), new HashMap<>(), b -> b.metricsNamespace("XrOverflow/Router")
                .metricsIntervalSeconds(0.02).metricsSink(d -> {
                    if (calls.getAndIncrement() == 0) {
                        flushing.countDown();
                        try { Thread.sleep(300); } catch (InterruptedException e) { return; }  // interrupted: lost
                    }
                    sent.addAll(d);
                }));
        m.router().invoke(BODY);
        assertTrue(flushing.await(5, TimeUnit.SECONDS));
        m.router().invoke(BODY);  // recorded while the first flush is still sending
        m.router().close();
        assertEquals(2.0, counts(sent).get("Requests/eu-central-1"));
    }

    @Test void maxInFlightHoldsAcrossThreads() throws Exception {
        int cap = 3;
        Map<String, AtomicInteger> current = new java.util.concurrent.ConcurrentHashMap<>();
        Map<String, AtomicInteger> peak = new java.util.concurrent.ConcurrentHashMap<>();
        CountDownLatch[] allIn = new CountDownLatch[1];
        CountDownLatch[] go = new CountDownLatch[1];
        Router.Transport blocking = new Router.Transport() {
            @Override public InvokeEndpointResponse invoke(String region, InvokeEndpointRequest request) {
                int now = current.computeIfAbsent(region, k -> new AtomicInteger()).incrementAndGet();
                peak.computeIfAbsent(region, k -> new AtomicInteger()).accumulateAndGet(now, Math::max);
                allIn[0].countDown();
                try { go[0].await(5, TimeUnit.SECONDS); } catch (InterruptedException e) { Thread.currentThread().interrupt(); }
                current.get(region).decrementAndGet();
                return InvokeEndpointResponse.builder().body(SdkBytes.fromUtf8String("ok")).build();
            }
            @Override public void openStream(String region, InvokeEndpointWithResponseStreamRequest request, Router.StreamSink sink) {
                throw new UnsupportedOperationException();
            }
        };
        Map<String, Object> it = item(weights("eu-central-1", 0.5, "eu-south-2", 0.5));
        Router r = Router.builder().workloadId("chat-eu").transport(blocking).itemLoader(() -> it).clock(() -> NOW)
                .endpointUrls(Map.of()).logger(QUIET).maxInFlight(cap).build();
        ExecutorService pool = Executors.newFixedThreadPool(2 * cap);
        try {
            // Two rounds: a slot leaked in the first would push the second over the cap in one Region.
            for (int round = 0; round < 2; round++) {
                allIn[0] = new CountDownLatch(2 * cap);
                go[0] = new CountDownLatch(1);
                peak.clear();
                List<Future<Router.Result>> results = new ArrayList<>();
                for (int i = 0; i < 2 * cap; i++) results.add(pool.submit(() -> r.invoke(BODY)));
                assertTrue(allIn[0].await(5, TimeUnit.SECONDS), "every request in flight at once");
                go[0].countDown();
                for (var f : results) f.get(5, TimeUnit.SECONDS);
                assertEquals(cap, peak.get("eu-central-1").get(), peak.toString());
                assertEquals(cap, peak.get("eu-south-2").get(), peak.toString());
            }
        } finally {
            pool.shutdownNow();
        }
    }

    @Test void metricsLatencyShedRetriesAndTimeToFirstByte() {
        List<MetricDatum> sent = new ArrayList<>();
        Consumer<Router.Builder> withMetrics = b -> b.metricsNamespace("XrOverflow/Router").metricsSink(sent::addAll)
                .metricsIntervalSeconds(0);
        Router r = make(item(weights("eu-central-1", 1)),
                new HashMap<>(Map.of("eu-central-1", svcError("ThrottlingException", "slow down"))), withMetrics).router();
        r.invoke(BODY);
        Router r2 = make(item(weights("eu-central-1", 1)), new HashMap<>(), withMetrics).router();
        try (Router.Stream s = r2.invokeStream(BODY)) { drain(s); }
        List<MetricDatum> data = new ArrayList<>(r.metrics().flush());
        data.addAll(r2.metrics().flush());
        Map<String, MetricDatum> by = new HashMap<>();
        for (MetricDatum d : data) by.put(d.metricName() + "/" + d.dimensions().get(1).value(), d);
        assertEquals(1.0, by.get("Shed/eu-central-1").value());
        assertEquals(1.0, by.get("Retries/eu-central-1").value());
        assertEquals(1.0, by.get("RequestLatency/eu-south-2").counts().stream().mapToDouble(Double::doubleValue).sum());
        assertTrue(by.containsKey("TimeToFirstByte/eu-central-1"));
        assertTrue(r.metrics().flush().isEmpty());  // counters reset after each flush
        assertEquals(data.size(), sent.size());
    }

    @Test void dynamoDbItemsBecomePlainValues() {
        Map<String, AttributeValue> raw = Map.of(
                "home", AttributeValue.fromS("eu-central-1"),
                "updated_at", AttributeValue.fromN("1000000"),
                "serving", AttributeValue.fromL(List.of(
                        AttributeValue.fromS("eu-central-1"))),
                "weights", AttributeValue.fromM(Map.of("eu-central-1",
                        AttributeValue.fromN("0.75"))));
        Map<String, Object> p = Router.plain(raw);
        assertEquals("eu-central-1", p.get("home"));
        assertEquals(1_000_000, ((Number) p.get("updated_at")).intValue());
        assertEquals(List.of("eu-central-1"), p.get("serving"));
        assertEquals(0.75, ((Number) ((Map<?, ?>) p.get("weights")).get("eu-central-1")).doubleValue());
    }

    @Test void theSdkClientsBuildWithoutCallingAws() {
        // Builds the DynamoDB and CloudWatch clients (explicit HTTP client, short timeouts) and closes them.
        Router r = Router.builder().workloadId("chat-eu").tableName("xr-overflow-state").tableRegion("eu-central-1")
                .metricsNamespace("XrOverflow/Router").metricsIntervalSeconds(0).maxInFlight(100)
                .transport(new FakeTransport(new HashMap<>())).endpointUrls(Map.of()).logger(QUIET).build();
        r.close();
    }

    // ---------------------------------------------------------------- outlier detection (error failover in the router)

    static List<String> runN(Router r, int n) {
        List<String> out = new ArrayList<>();
        for (int i = 0; i < n; i++) {
            try { out.add(r.invoke(BODY).region()); } catch (RuntimeException e) { out.add("error"); }
        }
        return out;
    }

    static Made outlierRouter(Map<String, RuntimeException> script, double[] now, Map<String, Object> weights,
                              Consumer<Router.Builder> extra) {
        return make(item(weights), script, b -> {
            b.breakerFailures(1000).staleSeconds(3600).outlierWindowSeconds(60).outlierMinRequests(10).clock(() -> now[0]);
            if (extra != null) extra.accept(b);
        });
    }

    @Test void outlierFailingHomeSendsMostTrafficToTheServingRegion() {
        double[] now = {NOW};
        Map<String, RuntimeException> script = new HashMap<>(Map.of("eu-central-1", modelError(500)));
        Made m = outlierRouter(script, now, weights("eu-central-1", 1), null);
        runN(m.router(), 10);
        assertEquals(10, m.transport().count("eu-central-1"));
        List<String> regions = runN(m.router(), 200);
        assertTrue(regions.stream().filter("eu-south-2"::equals).count() > 170, regions.subList(0, 20).toString());
        assertTrue(regions.stream().filter("error"::equals).count() > 2);   // a probe share keeps testing home
        assertEquals(0, m.transport().count("eu-north-1"));                  // cold Regions never receive shifted traffic
        m.router().close();
    }

    @Test void outlierShareGrowsBackAsTheWindowClears() {
        double[] now = {NOW};
        Map<String, RuntimeException> script = new HashMap<>(Map.of("eu-central-1", modelError(500)));
        Made m = outlierRouter(script, now, weights("eu-central-1", 1), null);
        runN(m.router(), 30);
        script.remove("eu-central-1");
        int before = m.transport().count("eu-south-2");
        now[0] += 61;
        runN(m.router(), 40);
        assertTrue(m.transport().count("eu-south-2") - before > 30);   // still mostly shifted (share 10%)
        for (int i = 0; i < 5; i++) { now[0] += 61; runN(m.router(), 40); }
        assertEquals(Set.of("eu-central-1"), Set.copyOf(runN(m.router(), 50)));   // full share restored
        m.router().close();
    }

    @Test void outlierIgnoresShedAndNeedsAGap() {
        double[] now = {NOW};
        Made shed = outlierRouter(new HashMap<>(Map.of("eu-central-1", modelError(503))), now, weights("eu-central-1", 1), null);
        runN(shed.router(), 40);
        assertEquals(40, shed.transport().count("eu-south-2"));   // every shed request retried there, none shifted
        shed.router().close();
        Map<String, RuntimeException> both = new HashMap<>(Map.of("eu-central-1", modelError(500), "eu-south-2", modelError(500)));
        Made m = outlierRouter(both, now, weights("eu-central-1", 0.5, "eu-south-2", 0.5), null);
        List<String> regions = runN(m.router(), 60);
        assertEquals(60, regions.stream().filter("error"::equals).count());
        int a = m.transport().count("eu-central-1"), b = m.transport().count("eu-south-2");
        assertTrue(Math.abs(a - b) < 20, a + " vs " + b);   // no shift: both stay near 50/50
        m.router().close();
        Made off = outlierRouter(new HashMap<>(Map.of("eu-central-1", modelError(500))), now, weights("eu-central-1", 1),
                                 b2 -> b2.outlierWindowSeconds(0));
        assertEquals(Set.of("error"), Set.copyOf(runN(off.router(), 30)));
        off.router().close();
    }

    @Test void retryModelErrorsOptIn() {
        Map<String, RuntimeException> script = new HashMap<>(Map.of("eu-central-1", modelError(500)));
        Made m = make(item(weights("eu-central-1", 1)), script, null);
        assertThrows(RuntimeException.class, () -> m.router().invoke(BODY));
        Made m2 = make(item(weights("eu-central-1", 1)), script, b -> b.retryModelErrors(true));
        Router.Result res = m2.router().invoke(BODY);
        assertEquals("eu-south-2", res.region());
        assertTrue(res.retried());
        script.put("eu-central-1", modelError(503));
        assertEquals("eu-south-2", m.router().invoke(BODY).region());
        m.router().close(); m2.router().close();
    }

    @Test void outlierOpenedCircuitComesBackAtTheProbeShare() {
        double[] now = {NOW};
        Map<String, RuntimeException> script = new HashMap<>(Map.of("eu-central-1", modelError(500)));
        Made m = make(item(weights("eu-central-1", 1)), script,
                      b -> b.breakerFailures(3).breakerSeconds(30).staleSeconds(3600).outlierWindowSeconds(60).outlierMinRequests(10).clock(() -> now[0]));
        runN(m.router(), 3);
        script.remove("eu-central-1");
        now[0] += 31;
        int before = m.transport().count("eu-central-1");
        List<String> regions = runN(m.router(), 100);
        assertTrue(m.transport().count("eu-central-1") > before);                        // the probe went home
        assertTrue(regions.stream().filter("eu-south-2"::equals).count() > 85, regions.toString());  // then ~5% home
        m.router().close();
    }
}
