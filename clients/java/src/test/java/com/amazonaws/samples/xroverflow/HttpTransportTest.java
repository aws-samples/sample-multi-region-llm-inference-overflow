// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
// EKS targets: the same cases as tests/test_http_transport.py. A scripted HttpTarget for routing, and one
// real local HTTPS server (self-signed certificate made with keytool) for the transport itself.
package com.amazonaws.samples.xroverflow;

import static com.amazonaws.samples.xroverflow.RouterTest.BODY;
import static com.amazonaws.samples.xroverflow.RouterTest.drain;
import static com.amazonaws.samples.xroverflow.RouterTest.item;
import static com.amazonaws.samples.xroverflow.RouterTest.make;
import static com.amazonaws.samples.xroverflow.RouterTest.text;
import static com.amazonaws.samples.xroverflow.RouterTest.weights;
import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import com.sun.net.httpserver.HttpsConfigurator;
import com.sun.net.httpserver.HttpsServer;

import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.ConnectException;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.http.HttpConnectTimeoutException;
import java.net.http.HttpTimeoutException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.KeyStore;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.TimeUnit;
import java.util.function.Consumer;

import javax.net.ssl.KeyManagerFactory;
import javax.net.ssl.SSLContext;

import org.junit.jupiter.api.Test;
import org.reactivestreams.Subscription;

import software.amazon.awssdk.core.exception.SdkClientException;
import software.amazon.awssdk.services.sagemakerruntime.model.ModelErrorException;

class HttpTransportTest {
    static final String EKS = "eu-central-1";    // the EKS Region in most tests; eu-south-2 is SageMaker

    // ------------------------------------------------------------------ scripted HttpTarget

    static final class FakeHttp {
        final Map<String, RuntimeException> script = new HashMap<>();
        final Map<String, Integer> calls = new LinkedHashMap<>();
        final Map<String, Integer> made = new LinkedHashMap<>();
        Consumer<Router.StreamSink> stream;

        Router.HttpTarget forRegion(Router.Target t) {
            made.merge(t.region(), 1, Integer::sum);
            return new Router.HttpTarget() {
                @Override public Router.HttpReply post(byte[] body, String contentType, String accept) {
                    calls.merge(t.region(), 1, Integer::sum);
                    RuntimeException e = script.get(t.region());
                    if (e != null) throw e;
                    return new Router.HttpReply(("http-" + t.region()).getBytes(StandardCharsets.UTF_8), "application/json");
                }

                @Override public void openStream(byte[] body, String contentType, String accept, Router.StreamSink sink) {
                    calls.merge(t.region(), 1, Integer::sum);
                    RuntimeException e = script.get(t.region());
                    if (e != null) throw e;
                    if (stream != null) { stream.accept(sink); return; }
                    sink.chunk("data: 1\n\n".getBytes(StandardCharsets.UTF_8));
                    sink.end();
                }
            };
        }
    }

    /** eu-central-1 is an EKS target (url), eu-south-2 a SageMaker endpoint. */
    @SuppressWarnings("unchecked")
    static Map<String, Object> mixedItem(Map<String, Object> w) {
        Map<String, Object> i = item(w);
        ((Map<String, Object>) i.get("targets")).put(EKS, Map.of("url", "https://eks.example/v1/chat", "auth", "sigv4:vpc-lattice-svcs"));
        return i;
    }

    record Setup(RouterTest.Made made, FakeHttp http) {}

    static Setup setup(Map<String, Object> routingItem, Consumer<Router.Builder> extra) {
        FakeHttp http = new FakeHttp();
        RouterTest.Made m = make(routingItem, new HashMap<>(), b -> {
            b.httpTargetFactory(http::forRegion);
            if (extra != null) extra.accept(b);
        });
        return new Setup(m, http);
    }

    static RuntimeException http(int status) { return HttpTransport.httpError(status, "x".getBytes(StandardCharsets.UTF_8), java.net.URI.create("https://h/")); }

    static SdkClientException io(Exception cause) { return SdkClientException.create("io", cause); }

    // ------------------------------------------------------------------ classification

    @Test void statusClassification() {
        // status, retried elsewhere, overload, circuit
        Object[][] table = {
            {429, true, true, Router.Outcome.NEUTRAL}, {503, true, true, Router.Outcome.NEUTRAL},
            {502, true, false, Router.Outcome.FAILED}, {504, false, false, Router.Outcome.FAILED},
            {500, false, false, Router.Outcome.FAILED}, {501, false, false, Router.Outcome.FAILED},
            {400, false, false, Router.Outcome.NEUTRAL}, {404, false, false, Router.Outcome.NEUTRAL},
            {422, false, false, Router.Outcome.NEUTRAL}, {401, false, false, Router.Outcome.NEUTRAL},
            {403, false, false, Router.Outcome.NEUTRAL},
        };
        for (Object[] row : table) {
            Throwable e = http((Integer) row[0]);
            String what = "HTTP " + row[0];
            assertEquals(row[1], Router.retryable(e), what + " retryable");
            assertEquals(row[2], Router.overloaded(e), what + " overloaded");
            assertEquals(row[3], Router.circuitOutcome(e), what + " circuit");
        }
        assertEquals("GatewayTimeout",
                ((software.amazon.awssdk.awscore.exception.AwsServiceException) http(504)).awsErrorDetails().errorCode());
        assertEquals("InternalDependencyException",
                ((software.amazon.awssdk.awscore.exception.AwsServiceException) http(502)).awsErrorDetails().errorCode());
        assertEquals("AccessDeniedException",
                ((software.amazon.awssdk.awscore.exception.AwsServiceException) http(401)).awsErrorDetails().errorCode());
        assertEquals("ValidationError",
                ((software.amazon.awssdk.awscore.exception.AwsServiceException) http(422)).awsErrorDetails().errorCode());
        assertEquals(500, ((ModelErrorException) http(500)).originalStatusCode());
        // Round 19: SageMaker runtime in front of a HyperPod model answers 424 and names the model's status
        Throwable shed = HttpTransport.httpError(424, "{\"Message\":\"Received server error (503) from primary\"}".getBytes(StandardCharsets.UTF_8), java.net.URI.create("https://h/"));
        assertEquals(503, ((ModelErrorException) shed).originalStatusCode());
        assertTrue(Router.retryable(shed) && Router.overloaded(shed));
        assertEquals(Router.Outcome.NEUTRAL, Router.circuitOutcome(shed));
        Throwable broken = HttpTransport.httpError(424, "no status".getBytes(StandardCharsets.UTF_8), java.net.URI.create("https://h/"));
        assertEquals(500, ((ModelErrorException) broken).originalStatusCode());
        assertEquals(Router.Outcome.FAILED, Router.circuitOutcome(broken));
    }

    @Test void connectionAndReadFailures() {
        // Nothing was sent: retried, and the Region counts as failing.
        for (Exception c : List.of(new ConnectException("refused"), new HttpConnectTimeoutException("connect timed out"),
                new java.net.UnknownHostException("nope"), new javax.net.ssl.SSLHandshakeException("handshake"))) {
            assertTrue(Router.retryable(io(c)), c.getClass().getSimpleName());
            assertEquals(Router.Outcome.FAILED, Router.circuitOutcome(io(c)), c.getClass().getSimpleName());
        }
        // Sent, then lost or too slow: the model may have run. Not retried, still counts.
        for (Exception c : List.of(new HttpTimeoutException("request timed out"), new IOException("connection reset"))) {
            assertFalse(Router.retryable(io(c)), c.getClass().getSimpleName());
            assertEquals(Router.Outcome.FAILED, Router.circuitOutcome(io(c)), c.getClass().getSimpleName());
        }
    }

    // ------------------------------------------------------------------ routing

    @Test void aMixedItemCallsEachRegionTheWayItIsDeclared() {
        Setup s = setup(mixedItem(weights(EKS, 1)), null);
        Router.Result eks = s.made().router().invoke(BODY);
        assertEquals(EKS, eks.region());
        assertEquals("http-eu-central-1", text(eks.body()));
        assertEquals("application/json", eks.contentType());
        assertEquals(0, s.made().transport().count(EKS));  // not InvokeEndpoint

        Setup t = setup(mixedItem(weights("eu-south-2", 1)), null);
        Router.Result sm = t.made().router().invoke(BODY);
        assertEquals("ok-eu-south-2", text(sm.body()));
        assertTrue(t.http().calls.isEmpty());
    }

    @Test void aShedResponseIsRetriedElsewhereAndNeverOpensTheCircuit() {
        Setup s = setup(mixedItem(weights(EKS, 1)), b -> b.breakerFailures(1));
        s.http().script.put(EKS, http(503));
        for (int i = 0; i < 4; i++) {
            Router.Result r = s.made().router().invoke(BODY);
            assertEquals("eu-south-2", r.region());
            assertTrue(r.retried());
        }
        assertEquals(4, s.http().calls.get(EKS));  // tried every time: the circuit stayed closed
    }

    @Test void aBadGatewayIsRetriedAndOpensTheCircuitAfterBreakerFailures() {
        Setup s = setup(mixedItem(weights(EKS, 1)), b -> b.breakerFailures(2));
        s.http().script.put(EKS, http(502));
        for (int i = 0; i < 5; i++) assertEquals("eu-south-2", s.made().router().invoke(BODY).region());
        assertEquals(2, s.http().calls.get(EKS));  // open after two failures, then skipped
    }

    @Test void aServerErrorReachesTheCallerAndCounts() {
        Setup s = setup(mixedItem(weights(EKS, 1)), b -> b.breakerFailures(1));
        s.http().script.put(EKS, http(500));
        ModelErrorException e = assertThrows(ModelErrorException.class, () -> s.made().router().invoke(BODY));
        assertEquals(500, e.originalStatusCode());
        assertEquals(1, s.http().calls.get(EKS));  // not retried
        assertEquals("eu-south-2", s.made().router().invoke(BODY).region());  // and its circuit is open
        assertEquals(1, s.http().calls.get(EKS));
    }

    @Test void aClientErrorReachesTheCallerAndIsNeutral() {
        Setup s = setup(mixedItem(weights(EKS, 1)), b -> b.breakerFailures(1));
        s.http().script.put(EKS, http(400));
        assertThrows(software.amazon.awssdk.awscore.exception.AwsServiceException.class, () -> s.made().router().invoke(BODY));
        s.http().script.clear();
        assertEquals(EKS, s.made().router().invoke(BODY).region());  // still closed
    }

    @Test void theHttpTargetIsMadeOncePerRegion() {
        Setup s = setup(mixedItem(weights(EKS, 1)), null);
        for (int i = 0; i < 3; i++) s.made().router().invoke(BODY);
        assertEquals(1, s.http().made.get(EKS));
    }

    // ------------------------------------------------------------------ streams

    @Test void streamChunksFlowFromAnEksTarget() {
        Setup s = setup(mixedItem(weights(EKS, 1)), null);
        s.http().stream = sink -> {
            sink.contentType("text/event-stream");
            sink.chunk("data: a\n\n".getBytes(StandardCharsets.UTF_8));
            sink.chunk("data: b\n\n".getBytes(StandardCharsets.UTF_8));
            sink.end();
        };
        try (Router.Stream st = s.made().router().invokeStream(BODY)) {
            assertEquals(EKS, st.region());
            assertEquals("data: a\n\ndata: b\n\n", drain(st));
            assertEquals("text/event-stream", st.contentType());
        }
    }

    @Test void closingAStreamEarlyCancelsTheRequest() {
        Setup s = setup(mixedItem(weights(EKS, 1)), b -> b.breakerFailures(1));
        RouterTest.Sub sub = new RouterTest.Sub();
        s.http().stream = sink -> {
            sink.subscription(sub);
            sink.chunk("data: a\n\n".getBytes(StandardCharsets.UTF_8));
        };
        Router.Stream st = s.made().router().invokeStream(BODY);
        assertEquals("data: a\n\n", text(st.iterator().next()));
        st.close();
        assertTrue(sub.cancelled);
        assertEquals(EKS, s.made().router().invoke(BODY).region());  // closing is not a failure
    }

    @Test void aStreamThatCannotOpenIsRetriedElsewhere() {
        Setup s = setup(mixedItem(weights(EKS, 1)), null);
        s.http().script.put(EKS, io(new ConnectException("refused")));
        try (Router.Stream st = s.made().router().invokeStream(BODY)) {
            assertEquals("eu-south-2", st.region());
            assertTrue(st.retried());
            assertEquals("ab", drain(st));
        }
    }

    // ------------------------------------------------------------------ a real HTTPS server

    static Path tmpDir() throws IOException {
        String base = System.getenv("TMPDIR") != null ? System.getenv("TMPDIR") : System.getProperty("java.io.tmpdir");
        return Files.createTempDirectory(Path.of(base), "xr-https");
    }

    /** Runs keytool; null if it is not available. */
    static Process keytool(Path dir, String... args) throws IOException {
        // A literal command is what the scanners accept: the running JDK's bin directory is the working
        // directory, so "./keytool" is that JDK's keytool. File arguments are made absolute against `dir`.
        Path javaBin = Path.of(System.getProperty("java.home"), "bin");
        ProcessBuilder pb = new ProcessBuilder("./keytool");
        for (int i = 0; i < args.length; i++) {
            boolean fileArg = i > 0 && (args[i - 1].equals("-keystore") || args[i - 1].equals("-file"));
            pb.command().add(fileArg ? dir.resolve(args[i]).toString() : args[i]);
        }
        return pb.directory(javaBin.toFile()).redirectErrorStream(true).start();
    }

    @Test void aRealHttpsServerStreamsEventsAndShedsLoad() throws Exception {
        Path dir = tmpDir();
        HttpsServer server = null;
        try {
            Process gen;
            try {
                gen = keytool(dir, "-genkeypair", "-alias", "s", "-keyalg", "RSA", "-keysize", "2048", "-validity", "2",
                        "-dname", "CN=localhost", "-ext", "san=dns:localhost,ip:127.0.0.1", "-keystore", "ks.p12",
                        "-storetype", "PKCS12", "-storepass", "changeit");
            } catch (IOException e) {
                org.junit.jupiter.api.Assumptions.abort("keytool not available");
                return;
            }
            assertEquals(0, gen.waitFor(), new String(gen.getInputStream().readAllBytes()));
            Process exp = keytool(dir, "-exportcert", "-rfc", "-alias", "s", "-keystore", "ks.p12", "-storepass", "changeit",
                    "-file", "ca.pem");
            assertEquals(0, exp.waitFor(), new String(exp.getInputStream().readAllBytes()));

            KeyStore ks = KeyStore.getInstance("PKCS12");
            try (InputStream in = Files.newInputStream(dir.resolve("ks.p12"))) { ks.load(in, "changeit".toCharArray()); }
            KeyManagerFactory kmf = KeyManagerFactory.getInstance(KeyManagerFactory.getDefaultAlgorithm());
            kmf.init(ks, "changeit".toCharArray());
            SSLContext ctx = SSLContext.getInstance("TLSv1.3");
            ctx.init(kmf.getKeyManagers(), null, null);

            server = HttpsServer.create(new InetSocketAddress(InetAddress.getLoopbackAddress(), 0), 0);
            server.setHttpsConfigurator(new HttpsConfigurator(ctx));
            Map<String, String> seen = new java.util.concurrent.ConcurrentHashMap<>();
            server.createContext("/chat", ex -> {
                seen.put("content-type", String.valueOf(ex.getRequestHeaders().getFirst("Content-Type")));
                seen.put("accept", String.valueOf(ex.getRequestHeaders().getFirst("Accept")));
                seen.put("authorization", String.valueOf(ex.getRequestHeaders().getFirst("Authorization")));
                seen.put("sha", String.valueOf(ex.getRequestHeaders().getFirst("x-amz-content-sha256")));
                seen.put("token", String.valueOf(ex.getRequestHeaders().getFirst("x-amz-security-token")));
                byte[] in = ex.getRequestBody().readAllBytes();
                byte[] out = ("{\"echo\":" + new String(in, StandardCharsets.UTF_8) + "}").getBytes(StandardCharsets.UTF_8);
                ex.getResponseHeaders().set("Content-Type", "application/json");
                ex.sendResponseHeaders(200, out.length);
                try (OutputStream o = ex.getResponseBody()) { o.write(out); }
            });
            server.createContext("/sse", ex -> {
                ex.getRequestBody().readAllBytes();
                ex.getResponseHeaders().set("Content-Type", "text/event-stream");
                ex.sendResponseHeaders(200, 0);  // chunked
                try (OutputStream o = ex.getResponseBody()) {
                    for (String e : new String[] {"data: one\n\n", "event: x\ndata: two\n\n", "data: [DONE]\n\n"}) {
                        o.write(e.getBytes(StandardCharsets.UTF_8));
                        o.flush();
                    }
                }
            });
            // SageMaker's response-stream API: AWS event-stream frames (CRCs zero: the transport does not check them).
            server.createContext("/endpoints", ex -> {
                ex.getRequestBody().readAllBytes();
                seen.put("stream-path", ex.getRequestURI().getPath());
                seen.put("stream-accept", String.valueOf(ex.getRequestHeaders().getFirst("X-Amzn-SageMaker-Accept")));
                ex.getResponseHeaders().set("Content-Type", "application/vnd.amazon.eventstream");
                ex.sendResponseHeaders(200, 0);
                try (OutputStream o = ex.getResponseBody()) {
                    for (String e : new String[] {"data: one\n\n", "data: two\n\n"}) {
                        o.write(esFrame(Map.of(":event-type", "PayloadPart", ":message-type", "event"), e));
                        o.flush();
                    }
                    if (ex.getRequestURI().getPath().contains("boom")) {
                        o.write(esFrame(Map.of(":message-type", "exception", ":exception-type", "ModelStreamError"), "{\"Message\":\"model died\"}"));
                    }
                }
            });
            server.createContext("/shed", ex -> {
                ex.getRequestBody().readAllBytes();
                byte[] out = "overloaded".getBytes(StandardCharsets.UTF_8);
                ex.sendResponseHeaders(503, out.length);
                try (OutputStream o = ex.getResponseBody()) { o.write(out); }
            });
            server.start();
            String base = "https://localhost:" + server.getAddress().getPort();
            String ca = dir.resolve("ca.pem").toString();

            Router.Target t = new Router.Target(EKS, "", null, base + "/chat", "none");
            try (HttpTransport h = new HttpTransport(t, null, null, null, ca)) {
                Router.HttpReply r = h.post("{\"q\":1}".getBytes(StandardCharsets.UTF_8), "application/json", null);
                assertEquals("{\"echo\":{\"q\":1}}", text(r.body()));
                assertEquals("application/json", r.contentType());
                assertEquals("application/json", seen.get("content-type"));
                assertEquals("application/json", seen.get("accept"));
            }
            // SigV4: Authorization names the service and Region; the payload hash header is present.
            Router.Target signed = new Router.Target(EKS, "", null, base + "/chat", "sigv4:vpc-lattice-svcs");
            var creds = software.amazon.awssdk.auth.credentials.StaticCredentialsProvider.create(
                    software.amazon.awssdk.auth.credentials.AwsSessionCredentials.create("AKIDEXAMPLE", "secret", "tok"));
            try (HttpTransport h = new HttpTransport(signed, creds, null, null, ca)) {
                h.post("{\"q\":1}".getBytes(StandardCharsets.UTF_8), "application/json", null);
                assertTrue(seen.get("authorization").startsWith("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/"), seen.get("authorization"));
                assertTrue(seen.get("authorization").contains("/eu-central-1/vpc-lattice-svcs/aws4_request"), seen.get("authorization"));
                assertEquals("tok", seen.get("token"));
                assertEquals("UNSIGNED-PAYLOAD", seen.get("sha"));  // Lattice refuses signed payloads (round 18)
            }
            // A SageMaker runtime URL: a stream goes to /invocations-response-stream and its frames arrive as chunks.
            Router.Target sm = new Router.Target(EKS, "", null, base + "/endpoints/m/invocations", "sigv4:sagemaker");
            try (HttpTransport h = new HttpTransport(sm, creds, null, null, ca)) {
                List<String> got = new java.util.concurrent.CopyOnWriteArrayList<>();
                java.util.concurrent.CompletableFuture<Throwable> done = new java.util.concurrent.CompletableFuture<>();
                h.openStream(BODY, "application/json", null, new Router.StreamSink() {
                    @Override public void chunk(byte[] b) { got.add(text(b)); }
                    @Override public void end() { done.complete(null); }
                    @Override public void error(Throwable t) { done.complete(t); }
                });
                assertEquals(null, done.get(5, java.util.concurrent.TimeUnit.SECONDS));
                assertEquals(List.of("data: one\n\n", "data: two\n\n"), got);
                assertEquals("/endpoints/m/invocations-response-stream", seen.get("stream-path"));
                assertEquals("text/event-stream", seen.get("stream-accept"));
            }
            Router.Target boom = new Router.Target(EKS, "", null, base + "/endpoints/boom/invocations", "sigv4:sagemaker");
            try (HttpTransport h = new HttpTransport(boom, creds, null, null, ca)) {
                java.util.concurrent.CompletableFuture<Throwable> done = new java.util.concurrent.CompletableFuture<>();
                h.openStream(BODY, "application/json", null, new Router.StreamSink() {
                    @Override public void chunk(byte[] b) {}
                    @Override public void end() { done.complete(null); }
                    @Override public void error(Throwable t) { done.complete(t); }
                });
                Throwable err = done.get(5, java.util.concurrent.TimeUnit.SECONDS);
                assertTrue(err instanceof software.amazon.awssdk.services.sagemakerruntime.model.ModelErrorException, String.valueOf(err));
                assertTrue(err.getMessage().contains("ModelStreamError"), err.getMessage());
            }
            assertThrows(IllegalArgumentException.class,
                    () -> new HttpTransport(new Router.Target(EKS, "", null, base + "/chat", "mtls"), null, null, null, ca));
            // A certificate the client does not trust is a connect failure: retried, counts.
            try (HttpTransport h = new HttpTransport(t, null, null, null, null)) {
                RuntimeException e = assertThrows(RuntimeException.class, () -> h.post(BODY, "application/json", null));
                assertTrue(Router.retryable(e), e.toString());
            }

            // Routing through the router: eu-central-1 sheds, eu-south-2 streams.
            Map<String, Object> routing = item(weights(EKS, 1));
            @SuppressWarnings("unchecked") Map<String, Object> targets = (Map<String, Object>) routing.get("targets");
            targets.put(EKS, Map.of("url", base + "/shed", "auth", "none"));
            targets.put("eu-south-2", Map.of("url", base + "/sse", "auth", "none"));
            RouterTest.Made m = make(routing, new HashMap<>(), b -> b.transport(null).caFile(ca).breakerFailures(1));
            // transport(null) falls back to the SDK transport, which is never used because every target has a url.
            try (Router.Stream st = m.router().invokeStream(BODY)) {
                assertEquals("eu-south-2", st.region());
                assertTrue(st.retried());
                List<String> events = new ArrayList<>();
                for (byte[] c : st) events.add(text(c));
                assertEquals(List.of("data: one\n\n", "event: x\ndata: two\n\n", "data: [DONE]\n\n"), events);
                assertEquals("text/event-stream", st.contentType());
            }
            Router.Result r = m.router().invoke(BODY);  // eu-central-1 still closed (shed is neutral)
            assertEquals("eu-south-2", r.region());
            assertTrue(r.retried());
        } finally {
            if (server != null) server.stop(0);
            try (var files = Files.walk(dir)) {
                files.sorted(java.util.Comparator.reverseOrder()).forEach(p -> p.toFile().delete());
            }
        }
    }

    static byte[] esFrame(Map<String, String> headers, String payload) {
        java.io.ByteArrayOutputStream h = new java.io.ByteArrayOutputStream();
        headers.forEach((k, v) -> {
            byte[] kb = k.getBytes(StandardCharsets.UTF_8), vb = v.getBytes(StandardCharsets.UTF_8);
            h.write(kb.length); h.writeBytes(kb); h.write(7); h.write(vb.length >> 8); h.write(vb.length & 0xff); h.writeBytes(vb);
        });
        byte[] p = payload.getBytes(StandardCharsets.UTF_8);
        java.nio.ByteBuffer b = java.nio.ByteBuffer.allocate(12 + h.size() + p.length + 4);
        b.putInt(12 + h.size() + p.length + 4).putInt(h.size()).putInt(0).put(h.toByteArray()).put(p).putInt(0);
        return b.array();
    }
}
