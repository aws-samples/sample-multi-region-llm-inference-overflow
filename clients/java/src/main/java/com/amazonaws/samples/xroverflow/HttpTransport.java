// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
package com.amazonaws.samples.xroverflow;

import java.io.BufferedInputStream;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.KeyFactory;
import java.security.KeyStore;
import java.security.PrivateKey;
import java.security.cert.Certificate;
import java.security.cert.CertificateFactory;
import java.security.spec.PKCS8EncodedKeySpec;
import java.time.Duration;
import java.util.Base64;
import java.util.Collection;
import java.util.Locale;
import java.util.Set;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.CompletionException;
import java.util.concurrent.atomic.AtomicBoolean;

import javax.net.ssl.KeyManagerFactory;
import javax.net.ssl.SSLContext;
import javax.net.ssl.TrustManagerFactory;

import org.reactivestreams.Subscription;

import software.amazon.awssdk.awscore.exception.AwsErrorDetails;
import software.amazon.awssdk.awscore.exception.AwsServiceException;
import software.amazon.awssdk.auth.credentials.AwsCredentialsProvider;
import software.amazon.awssdk.auth.credentials.DefaultCredentialsProvider;
import software.amazon.awssdk.core.exception.SdkClientException;
import software.amazon.awssdk.http.ContentStreamProvider;
import software.amazon.awssdk.http.SdkHttpMethod;
import software.amazon.awssdk.http.SdkHttpRequest;
import software.amazon.awssdk.http.auth.aws.signer.AwsV4HttpSigner;
import software.amazon.awssdk.services.sagemakerruntime.model.ModelErrorException;

/**
 * HTTPS transport for one EKS target (the Java side of {@code xr_overflow.http_transport}): POSTs to an
 * OpenAI-compatible server, optionally streaming SSE, with SigV4 or a client certificate (mTLS) as the
 * target's {@code auth} says. HTTP failures become exceptions that {@link Router#retryable},
 * {@link Router#overloaded} and {@link Router#circuitOutcome} classify:
 *
 * <pre>
 *   429, 503   ModelError + status: overload, retried elsewhere, neutral for the circuit
 *   424        SageMaker runtime wrapping a HyperPod model's error: ModelError with the model's own status
 *              parsed from the message ("server error (503)"), 500 if absent
 *   502        InternalDependencyException: retried elsewhere, counts
 *   504        GatewayTimeout: the model may have run, not retried, counts
 *   other 5xx  ModelError + status: not retried, counts
 *   4xx        ValidationError (401/403 AccessDeniedException): not retried, neutral
 *   connect failure (refused, DNS, connect timeout, TLS handshake): retried, counts
 *   timeout or IOException after sending: not retried, counts
 * </pre>
 */
public final class HttpTransport implements Router.HttpTarget {
    static final Duration CONNECT_TIMEOUT = Duration.ofSeconds(2);
    static final Duration REQUEST_TIMEOUT = Duration.ofSeconds(120);

    private final URI uri;
    private final String region;
    private final String auth;
    private final HttpClient client;
    private final AwsCredentialsProvider credentials;
    private final AwsV4HttpSigner signer = AwsV4HttpSigner.create();

    /**
     * @param certPath client certificate chain (PEM), or null
     * @param keyPath  its PKCS#8 private key (PEM), or null; auth "mtls" needs both
     * @param caFile   extra trusted CA certificates (PEM) instead of the JDK's, or null (tests)
     * @param creds    for "sigv4:&lt;service&gt;"; null means the default provider chain
     */
    public HttpTransport(Router.Target target, AwsCredentialsProvider creds, String certPath, String keyPath,
                         String caFile) {
        this.uri = URI.create(target.url());
        if (!"https".equalsIgnoreCase(uri.getScheme())) {
            throw new IllegalArgumentException("EKS target must be https: " + target.url());
        }
        this.region = target.region();
        this.auth = target.auth() != null ? target.auth() : "none";
        if (auth.equals("mtls") && (certPath == null || keyPath == null)) {
            throw new IllegalArgumentException(
                    "auth 'mtls' needs clientCert(cert, key) or XR_CLIENT_CERT/XR_CLIENT_KEY");
        }
        if (!auth.equals("none") && !auth.equals("mtls") && !auth.startsWith("sigv4:")) {
            throw new IllegalArgumentException("unknown auth '" + auth + "' (none, mtls or sigv4:<service>)");
        }
        this.credentials = auth.startsWith("sigv4:") ? (creds != null ? creds : DefaultCredentialsProvider.create()) : null;
        try {
            this.client = HttpClient.newBuilder().version(HttpClient.Version.HTTP_1_1)
                    .connectTimeout(CONNECT_TIMEOUT).sslContext(sslContext(certPath, keyPath, caFile)).build();
        } catch (Exception e) {
            throw new IllegalArgumentException("cannot set up TLS for " + target.url() + ": " + e.getMessage(), e);
        }
    }

    // ------------------------------------------------------------------ requests

    @Override public Router.HttpReply post(byte[] body, String contentType, String accept) {
        HttpRequest req = request(body, contentType, accept != null ? accept : "application/json");
        HttpResponse<byte[]> resp;
        try {
            resp = client.send(req, HttpResponse.BodyHandlers.ofByteArray());
        } catch (IOException e) {
            throw clientError(e);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            throw SdkClientException.create("interrupted calling " + uri, e);
        }
        if (resp.statusCode() >= 400) throw httpError(resp.statusCode(), resp.body(), uri);
        return new Router.HttpReply(resp.body(), resp.headers().firstValue("content-type").orElse(null));
    }

    @Override public void openStream(byte[] body, String contentType, String accept, Router.StreamSink sink) {
        // A SageMaker runtime URL (a HyperPod model's endpoint, or any endpoint addressed by URL): /invocations
        // returns a stream whole once the model has finished (rounds 19 and 25); the response-stream API sends it
        // as it is produced, framed as an AWS event stream. Streams go there.
        boolean eventStream = auth.equals("sigv4:sagemaker") && uri.getPath().endsWith("/invocations");
        URI target = eventStream ? URI.create(uri.toString().replaceFirst("/invocations(\\?|$)", "/invocations-response-stream$1")) : uri;
        HttpRequest req = request(target, body, contentType, accept != null ? accept : "text/event-stream", eventStream);
        CompletableFuture<HttpResponse<InputStream>> future =
                client.sendAsync(req, HttpResponse.BodyHandlers.ofInputStream());
        HttpResponse<InputStream> resp;
        try {
            resp = future.join();
        } catch (CompletionException e) {
            Throwable c = e.getCause() != null ? e.getCause() : e;
            throw c instanceof IOException io ? clientError(io)
                    : c instanceof RuntimeException re ? re : SdkClientException.create(String.valueOf(c), c);
        }
        InputStream in = resp.body();
        if (resp.statusCode() >= 400) {
            byte[] data;
            try (in) {
                data = in.readNBytes(4096);
            } catch (IOException e) {
                data = new byte[0];
            }
            throw httpError(resp.statusCode(), data, uri);
        }
        AtomicBoolean cancelled = new AtomicBoolean();
        // Cancel drops the connection, which stops the server generating. Demand is not tracked: chunk()
        // blocks the reader thread while the router holds enough unread chunks (the sink's documented fallback).
        sink.subscription(new Subscription() {
            @Override public void request(long n) {}
            @Override public void cancel() {
                cancelled.set(true);
                try { in.close(); } catch (IOException ignored) { /* already closed */ }
                future.cancel(true);
            }
        });
        sink.contentType(resp.headers().firstValue("content-type").orElse(null));
        // shortcut: no read timeout between events once the stream is open (the request timeout covers the
        // wait for the first bytes); add a watchdog if a server can stall mid-stream.
        boolean framed = eventStream || resp.headers().firstValue("content-type").orElse("").contains("vnd.amazon.eventstream");
        Thread reader = new Thread(() -> { if (framed) pumpFrames(in, sink, cancelled); else pump(in, sink, cancelled); },
                                   "xr-http-stream");
        reader.setDaemon(true);
        reader.start();
    }

    // One SSE event (up to and including the blank line) per chunk.
    private void pump(InputStream raw, Router.StreamSink sink, AtomicBoolean cancelled) {
        ByteArrayOutputStream event = new ByteArrayOutputStream();
        try (InputStream in = new BufferedInputStream(raw)) {
            int lineStart = 0;
            int b;
            while ((b = in.read()) != -1) {
                event.write(b);
                if (b == '\n') {
                    boolean blank = event.size() - lineStart == 1
                            || (event.size() - lineStart == 2 && event.toByteArray()[lineStart] == '\r');
                    if (blank) {
                        sink.chunk(event.toByteArray());
                        event.reset();
                    }
                    lineStart = event.size();
                }
            }
            if (cancelled.get()) return;
            if (event.size() > 0) sink.chunk(event.toByteArray());
            sink.end();
        } catch (IOException e) {
            if (!cancelled.get()) sink.error(clientError(e));
        } catch (RuntimeException e) {
            if (!cancelled.get()) sink.error(e);
        }
    }

    // One PayloadPart frame of an AWS event stream per chunk. Frame: total length (4), headers length (4), prelude
    // CRC (4), headers, payload, message CRC (4); the CRCs are not checked (TLS). An exception frame fails the stream.
    private void pumpFrames(InputStream raw, Router.StreamSink sink, AtomicBoolean cancelled) {
        try (java.io.DataInputStream in = new java.io.DataInputStream(new BufferedInputStream(raw))) {
            while (true) {
                int total;
                try {
                    total = in.readInt();
                } catch (java.io.EOFException end) {
                    break;
                }
                int hlen = in.readInt();
                in.readInt();
                byte[] headers = in.readNBytes(hlen);
                byte[] payload = in.readNBytes(total - 16 - hlen);
                in.readInt();
                java.util.Map<String, String> h = eventHeaders(headers);
                String type = h.getOrDefault(":message-type", "");
                if (type.equals("exception") || type.equals("error")) {
                    String name = h.getOrDefault(":exception-type", h.getOrDefault(":error-code", "StreamError"));
                    throw httpError(500, (name + ": " + new String(payload, StandardCharsets.UTF_8)).getBytes(StandardCharsets.UTF_8), uri);
                }
                if ("PayloadPart".equals(h.get(":event-type")) && payload.length > 0) sink.chunk(payload);
            }
            if (cancelled.get()) return;
            sink.end();
        } catch (IOException e) {
            if (!cancelled.get()) sink.error(clientError(e));
        } catch (RuntimeException e) {
            if (!cancelled.get()) sink.error(e);
        }
    }

    // String headers of one frame (name length, name, type 7, value length, value); other types are skipped.
    static java.util.Map<String, String> eventHeaders(byte[] raw) {
        java.util.Map<String, String> out = new java.util.HashMap<>();
        int[] sizes = {0, 0, 1, 2, 4, 8, -1, -1, 8, 16};
        int i = 0;
        while (i < raw.length) {
            int n = raw[i] & 0xff;
            String name = new String(raw, i + 1, n, StandardCharsets.UTF_8);
            i += 1 + n;
            int kind = raw[i++] & 0xff;
            if (kind == 6 || kind == 7) {
                int len = ((raw[i] & 0xff) << 8) | (raw[i + 1] & 0xff);
                if (kind == 7) out.put(name, new String(raw, i + 2, len, StandardCharsets.UTF_8));
                i += 2 + len;
            } else {
                i += kind < sizes.length ? Math.max(sizes[kind], 0) : 0;
            }
        }
        return out;
    }

    private HttpRequest request(byte[] body, String contentType, String accept) {
        return request(uri, body, contentType, accept, false);
    }

    private HttpRequest request(URI target, byte[] body, String contentType, String accept, boolean sageMakerStream) {
        HttpRequest.Builder rb = HttpRequest.newBuilder(target).timeout(REQUEST_TIMEOUT)
                .header("Content-Type", contentType).header(sageMakerStream ? "X-Amzn-SageMaker-Accept" : "Accept", accept)
                .header("User-Agent", "xr-overflow-router")
                .POST(HttpRequest.BodyPublishers.ofByteArray(body));
        if (auth.startsWith("sigv4:")) sign(target, body, contentType, accept).forEach((k, v) -> rb.header(k, v));
        return rb.build();
    }

    // ------------------------------------------------------------------ SigV4

    private java.util.Map<String, String> sign(URI target, byte[] body, String contentType, String accept) {
        String service = auth.substring("sigv4:".length());
        SdkHttpRequest.Builder sb = SdkHttpRequest.builder().method(SdkHttpMethod.POST).uri(target)
                .putHeader("Content-Type", contentType);
        var signed = signer.sign(r -> r.identity(credentials.resolveCredentials()).request(sb.build())
                .payload(ContentStreamProvider.fromByteArray(body))
                .putProperty(AwsV4HttpSigner.SERVICE_SIGNING_NAME, service)
                .putProperty(AwsV4HttpSigner.REGION_NAME, region)
                // VPC Lattice requires x-amz-content-sha256 but refuses signed payloads (UNSIGNED-PAYLOAD, round 18);
                // API Gateway accepts the signed hash.
                .putProperty(AwsV4HttpSigner.PAYLOAD_SIGNING_ENABLED, !service.equals("vpc-lattice-svcs")));
        java.util.Map<String, String> out = new java.util.LinkedHashMap<>();
        Set<String> ours = Set.of("content-type", "host", "content-length");
        signed.request().headers().forEach((k, v) -> {
            if (!ours.contains(k.toLowerCase(Locale.ROOT)) && !v.isEmpty()) out.put(k, v.get(0));
        });
        return out;
    }

    // ------------------------------------------------------------------ errors

    private static final java.util.regex.Pattern INNER_STATUS = java.util.regex.Pattern.compile("server error \\((\\d{3})\\)");

    static AwsServiceException httpError(int status, byte[] body, URI uri) {
        String text = new String(body, 0, Math.min(body.length, 300), StandardCharsets.UTF_8);
        String message = "HTTP " + status + " from " + uri + ": " + text;
        String code;
        int original = status;
        if (status == 424) {                                            // SageMaker runtime in front of a HyperPod model
            code = "ModelError";
            java.util.regex.Matcher m = INNER_STATUS.matcher(text);
            original = m.find() ? Integer.parseInt(m.group(1)) : 500;
        } else if (status == 429 || status == 503) code = "ModelError";      // shed: retried elsewhere, neutral
        else if (status == 502) code = "InternalDependencyException";  // no healthy pod: retried, counts
        else if (status == 504) code = "GatewayTimeout";               // the model may have run: not retried, counts
        else if (status >= 500) code = "ModelError";
        else if (status == 401 || status == 403) code = "AccessDeniedException";
        else code = "ValidationError";
        AwsErrorDetails details = AwsErrorDetails.builder().errorCode(code).errorMessage(text).build();
        if (code.equals("ModelError")) {
            ModelErrorException.Builder b = ModelErrorException.builder();
            b.originalStatusCode(original);
            b.statusCode(status);
            b.message(message);
            b.awsErrorDetails(details);
            return b.build();
        }
        AwsServiceException.Builder b = AwsServiceException.builder();
        b.statusCode(status);
        b.message(message);
        b.awsErrorDetails(details);
        return b.build();
    }

    // The IOException keeps its type in the cause chain: ConnectException, HttpConnectTimeoutException and
    // SSLHandshakeException mean nothing ran (Router.retryable); any other IOException or HttpTimeoutException
    // means the request may have been sent.
    private SdkClientException clientError(IOException e) {
        return SdkClientException.create(e.getClass().getSimpleName() + " calling " + uri + ": " + e.getMessage(), e);
    }

    // ------------------------------------------------------------------ TLS

    private static SSLContext sslContext(String certPath, String keyPath, String caFile) throws Exception {
        KeyManagerFactory kmf = null;
        if (certPath != null && keyPath != null) {
            Collection<? extends Certificate> chain;
            try (InputStream in = Files.newInputStream(Path.of(certPath))) {
                chain = CertificateFactory.getInstance("X.509").generateCertificates(in);
            }
            PrivateKey key = privateKey(Files.readString(Path.of(keyPath)));
            KeyStore ks = KeyStore.getInstance("PKCS12");
            ks.load(null, null);
            ks.setKeyEntry("client", key, new char[0], chain.toArray(new Certificate[0]));
            kmf = KeyManagerFactory.getInstance(KeyManagerFactory.getDefaultAlgorithm());
            kmf.init(ks, new char[0]);
        }
        TrustManagerFactory tmf = null;
        if (caFile != null) {
            // The JDK's own roots plus the extra CA: a routing item may mix a Region behind a public certificate
            // (VPC Lattice, API Gateway) with one behind a private or test certificate.
            KeyStore ts = KeyStore.getInstance("PKCS12");
            ts.load(null, null);
            TrustManagerFactory system = TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm());
            system.init((KeyStore) null);
            int i = 0;
            for (javax.net.ssl.TrustManager tm : system.getTrustManagers()) {
                if (tm instanceof javax.net.ssl.X509TrustManager x509) {
                    for (Certificate c : x509.getAcceptedIssuers()) ts.setCertificateEntry("sys" + i++, c);
                }
            }
            try (InputStream in = Files.newInputStream(Path.of(caFile))) {
                for (Certificate c : CertificateFactory.getInstance("X.509").generateCertificates(in)) {
                    ts.setCertificateEntry("ca" + i++, c);
                }
            }
            tmf = TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm());
            tmf.init(ts);
        }
        SSLContext ctx = SSLContext.getInstance("TLSv1.3");
        ctx.init(kmf != null ? kmf.getKeyManagers() : null, tmf != null ? tmf.getTrustManagers() : null, null);
        return ctx;
    }

    private static PrivateKey privateKey(String pem) throws Exception {
        if (!pem.contains("BEGIN PRIVATE KEY")) {
            throw new IllegalArgumentException("client key must be an unencrypted PKCS#8 PEM (BEGIN PRIVATE KEY)");  // pragma: allowlist secret (a PEM header name)
        }
        String b64 = pem.replaceAll("-----[A-Z ]+-----", "").replaceAll("\\s", "");
        PKCS8EncodedKeySpec spec = new PKCS8EncodedKeySpec(Base64.getDecoder().decode(b64));
        Exception last = null;
        for (String alg : new String[] {"RSA", "EC", "Ed25519"}) {
            try {
                return KeyFactory.getInstance(alg).generatePrivate(spec);
            } catch (Exception e) {
                last = e;
            }
        }
        throw last;
    }

    // shortcut: Java 17's HttpClient has no close(); its threads end when it is garbage collected.
    @Override public void close() {}
}
