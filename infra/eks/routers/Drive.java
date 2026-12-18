// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
// In-cluster router check, Java port: same env and JSON report as drive.py.
import com.amazonaws.samples.xroverflow.Router;
import java.nio.charset.StandardCharsets;
import java.util.*;
import java.util.concurrent.*;
import java.util.concurrent.atomic.AtomicInteger;

public class Drive {
  public static void main(String[] a) throws Exception {
    Map<String, String> env = System.getenv();
    Router.Builder b = Router.builder().workloadId(env.get("XR_WORKLOAD")).tableName(env.get("XR_TABLE"))
        .tableRegion(env.get("XR_TABLE_REGION")).logger((l, m, t) -> {});
    if (env.get("XR_CA_FILE") != null && !env.get("XR_CA_FILE").isEmpty()) b.caFile(env.get("XR_CA_FILE"));
    if (env.get("XR_MAX_IN_FLIGHT") != null && !env.get("XR_MAX_IN_FLIGHT").isEmpty()) b.maxInFlight(Integer.parseInt(env.get("XR_MAX_IN_FLIGHT")));
    if (env.get("XR_METRICS_NAMESPACE") != null && !env.get("XR_METRICS_NAMESPACE").isEmpty()) b.metricsNamespace(env.get("XR_METRICS_NAMESPACE"));
    Router r = b.build();
    String bodyS = env.getOrDefault("XR_BODY", "{\"model\": \"m\", \"messages\": [{\"role\": \"user\", \"content\": \"hi\"}], \"max_tokens\": 16}");
    byte[] body = bodyS.getBytes(StandardCharsets.UTF_8);
    byte[] sbody = env.getOrDefault("XR_STREAM_BODY", bodyS.replace("\"max_tokens\"", "\"stream\": true, \"max_tokens\"")).getBytes(StandardCharsets.UTF_8);
    double rps = Double.parseDouble(env.getOrDefault("XR_RPS", "5")); double secs = Double.parseDouble(env.getOrDefault("XR_SECONDS", "60"));
    Map<String, AtomicInteger> by = new ConcurrentHashMap<>(); Map<String, AtomicInteger> errors = new ConcurrentHashMap<>();
    AtomicInteger retried = new AtomicInteger(); List<Long> lat = Collections.synchronizedList(new ArrayList<>());
    ExecutorService ex = Executors.newCachedThreadPool();
    long end = System.currentTimeMillis() + (long) (secs * 1000); double next = System.currentTimeMillis();
    while (System.currentTimeMillis() < end) {
      ex.submit(() -> { long t0 = System.currentTimeMillis(); try { Router.Result res = r.invoke(body); by.computeIfAbsent(res.region(), k -> new AtomicInteger()).incrementAndGet(); if (res.retried()) retried.incrementAndGet(); lat.add(System.currentTimeMillis() - t0); }
        catch (Exception e) { errors.computeIfAbsent(e.getClass().getSimpleName(), k -> new AtomicInteger()).incrementAndGet(); } });
      next += 1000 / rps; Thread.sleep(Math.max(0, (long) next - System.currentTimeMillis()));
    }
    ex.shutdown(); ex.awaitTermination(180, TimeUnit.SECONDS);
    List<Long> sorted = new ArrayList<>(lat); Collections.sort(sorted);
    StringBuilder out = new StringBuilder("{\"lang\": \"java\", \"by_region\": {");
    out.append(String.join(", ", by.entrySet().stream().map(e -> "\"" + e.getKey() + "\": " + e.getValue()).toList()));
    out.append("}, \"retried\": ").append(retried.get()).append(", \"errors\": {");
    out.append(String.join(", ", errors.entrySet().stream().map(e -> "\"" + e.getKey() + "\": " + e.getValue()).toList())).append("}");
    out.append(", \"p50_ms\": ").append(sorted.isEmpty() ? "null" : sorted.get(sorted.size() / 2));
    out.append(", \"p90_ms\": ").append(sorted.isEmpty() ? "null" : sorted.get((int) (sorted.size() * 0.9)));
    String streamError = null;
    try (Router.Stream s = r.invokeStream(sbody)) {
      int n = 0; boolean done = false;
      for (byte[] c : s) { n++; if (new String(c, StandardCharsets.UTF_8).contains("[DONE]")) done = true; }
      out.append(", \"stream\": {\"region\": \"").append(s.region()).append("\", \"chunks\": ").append(n).append(", \"done\": ").append(done).append("}");
      Router.Stream s2 = r.invokeStream(sbody); s2.iterator().next(); s2.close();
      out.append(", \"early_close_ok\": true");
    } catch (Exception e) { streamError = e.getClass().getSimpleName() + ": " + e.getMessage(); out.append(", \"stream_error\": \"").append(streamError.replace("\"", "'")).append("\""); }
    out.append("}");
    r.close();
    System.out.println(out);
    System.exit(errors.isEmpty() && streamError == null ? 0 : 1);
  }
}
