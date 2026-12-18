# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""EKS targets in the router: HTTP status classification, SSE streaming, SigV4 headers, mixed routing
items. A local HTTPS server (self-signed, generated with the stdlib-free openssl CLI when available)
covers the real socket path; everything else uses fakes."""

import json
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from xr_overflow import http_transport as ht  # noqa: E402
from xr_overflow.router import NoRouteError, Router, Target, _circuit_outcome, _overloaded, _retryable  # noqa: E402

NOW = 1_700_000_000.0


def item(weights, serving=("eu-central-1", "eu-north-1")):
    return {"home": "eu-central-1", "updated_at": NOW, "weights": weights, "serving": list(serving), "reason": "test",
            "targets": {"eu-central-1": {"kind": "eks", "url": "https://euc1.example/v1/chat/completions", "auth": "none", "endpoint": "gemma"},
                        "eu-north-1": {"kind": "eks", "url": "https://eun1.example/v1/chat/completions", "auth": "sigv4:vpc-lattice-svcs", "endpoint": "gemma"},
                        "eu-west-1": {"endpoint": "sm-euw1"}}}


class FakeHttp:
    """Stands in for HttpTarget: scripted (status, body) or exception per Region."""

    def __init__(self, target, script):
        self.url, self.auth, self.region, self.script, self.calls = target.url, target.auth, target.region, script, []

    def post(self, body, content_type="application/json", accept=None, stream=False):
        self.calls.append((body, content_type, accept, stream))
        outcome = self.script.get(self.region)
        if isinstance(outcome, Exception):
            raise outcome
        if stream:
            return 200, {"content-type": "text/event-stream"}, FakeEvents(outcome or [b"data: a\n\n", b"data: [DONE]\n\n"])
        return 200, {"content-type": "application/json"}, outcome or f"ok-{self.region}".encode()


class FakeEvents:
    def __init__(self, chunks):
        self.chunks, self.closed = chunks, False

    def __iter__(self):
        for c in self.chunks:
            yield {"PayloadPart": {"Bytes": c}}

    def close(self):
        self.closed = True


class FakeSageMaker:
    def __init__(self):
        self.calls = []

    def invoke_endpoint(self, **kw):
        self.calls.append(kw)
        import io
        return {"Body": io.BytesIO(b"ok-sm"), "ContentType": "application/json"}


def make_router(routing_item, script=None, **kw):
    script = script or {}
    fakes, sm = {}, FakeSageMaker()

    def http_factory(t):
        fakes[t.region] = FakeHttp(t, script)
        return fakes[t.region]
    kw.setdefault("load_item", lambda: routing_item)
    kw.setdefault("clock", lambda: NOW)
    r = Router("llm", "xr-overflow-state", "eu-central-1", http_factory=http_factory, client_factory=lambda region: sm, **kw)
    return r, fakes, sm


class Classification(unittest.TestCase):
    def test_statuses(self):
        cases = {503: ("retry", "neutral"), 429: ("retry", "neutral"), 502: ("retry", "failed"),
                 504: ("no", "failed"), 500: ("no", "failed"), 400: ("no", "neutral"), 403: ("no", "neutral")}
        for status, (retry, circuit) in cases.items():
            e = ht.HttpError(status, b"x", "https://h/v1")
            self.assertEqual(_retryable(e), retry == "retry", status)
            self.assertEqual(_circuit_outcome(e), circuit, status)
        self.assertTrue(_overloaded(ht.HttpError(503, b"", "u")))
        self.assertFalse(_overloaded(ht.HttpError(502, b"", "u")))

    def test_transport_errors(self):
        self.assertTrue(_retryable(ht.EndpointConnectionError("x")))
        self.assertTrue(_retryable(ht.ConnectTimeoutError("x")))
        self.assertFalse(_retryable(ht.ReadTimeoutError("x")))
        self.assertFalse(_retryable(ht.ConnectionClosedError("x")))
        for e in (ht.EndpointConnectionError("x"), ht.ReadTimeoutError("x"), ht.ConnectionClosedError("x")):
            self.assertEqual(_circuit_outcome(e), "failed")


class Routing(unittest.TestCase):
    def test_eks_and_sagemaker_targets_in_one_item(self):
        r, fakes, sm = make_router(item({"eu-central-1": 0.5, "eu-west-1": 0.5}))
        seen = {r.invoke(b"{}").region for _ in range(40)}
        self.assertEqual(seen, {"eu-central-1", "eu-west-1"})
        self.assertTrue(fakes["eu-central-1"].calls and sm.calls)
        self.assertEqual(sm.calls[0]["EndpointName"], "sm-euw1")

    def test_shed_503_is_retried_in_the_other_region_and_does_not_open_the_circuit(self):
        r, fakes, _ = make_router(item({"eu-central-1": 1.0}), {"eu-central-1": ht.HttpError(503, b"queue full", "u")},
                                  breaker_failures=2)
        for _ in range(5):
            res = r.invoke(b"{}")
            self.assertEqual((res.region, res.retried), ("eu-north-1", True))
        self.assertEqual(r._health["eu-central-1"].open_until, 0.0)
        self.assertEqual(len(fakes["eu-central-1"].calls), 5)

    def test_502_is_retried_and_opens_the_circuit(self):
        r, fakes, _ = make_router(item({"eu-central-1": 1.0}), {"eu-central-1": ht.HttpError(502, b"no healthy upstream", "u")},
                                  breaker_failures=2)
        r.invoke(b"{}"); r.invoke(b"{}")
        self.assertGreater(r._health["eu-central-1"].open_until, NOW)
        self.assertEqual(r.invoke(b"{}").region, "eu-north-1")
        self.assertEqual(len(fakes["eu-central-1"].calls), 2)

    def test_500_reaches_the_caller_and_counts(self):
        r, _, _ = make_router(item({"eu-central-1": 1.0}), {"eu-central-1": ht.HttpError(500, b"boom", "u")}, breaker_failures=3)
        for _ in range(3):
            with self.assertRaises(ht.HttpError):
                r.invoke(b"{}")
        self.assertEqual(r.invoke(b"{}").region, "eu-north-1")  # circuit open: home skipped

    def test_stream_events_flow_and_close_releases(self):
        r, fakes, _ = make_router(item({"eu-central-1": 1.0}), {"eu-central-1": [b"data: {\"x\":1}\n\n", b"data: [DONE]\n\n"]},
                                  max_in_flight=1)
        region, stream = r.invoke_stream(b"{}")
        self.assertEqual(region, "eu-central-1")
        self.assertEqual(stream.content_type, "text/event-stream")
        self.assertEqual(r._health["eu-central-1"].in_flight, 1)
        chunks = list(stream)
        self.assertEqual(chunks, [b"data: {\"x\":1}\n\n", b"data: [DONE]\n\n"])
        self.assertEqual(r._health["eu-central-1"].in_flight, 0)
        # Early close: slot back, connection closed, circuit untouched.
        region, s2 = r.invoke_stream(b"{}")
        first = next(s2)
        s2.close()
        self.assertEqual(r._health["eu-central-1"].in_flight, 0)
        self.assertEqual(r._health["eu-central-1"].failures, 0)

    def test_stream_open_failure_is_retried(self):
        r, _, _ = make_router(item({"eu-central-1": 1.0}), {"eu-central-1": ht.EndpointConnectionError("refused")})
        region, stream = r.invoke_stream(b"{}")
        self.assertEqual(region, "eu-north-1")
        self.assertTrue(stream.retried)
        self.assertEqual(len(list(stream)), 2)

    def test_target_change_recreates_the_http_target(self):
        it = item({"eu-central-1": 1.0})
        r, fakes, _ = make_router(it)
        r.invoke(b"{}")
        first = fakes["eu-central-1"]
        it["targets"]["eu-central-1"]["url"] = "https://new.example/v1/chat/completions"
        r._route = None  # force a refresh
        r.invoke(b"{}")
        self.assertIsNot(fakes["eu-central-1"], first)
        self.assertEqual(fakes["eu-central-1"].url, "https://new.example/v1/chat/completions")


class SigV4(unittest.TestCase):
    def test_signed_headers_for_lattice(self):
        try:
            import boto3
            import botocore  # noqa: F401
        except ImportError:
            self.skipTest("botocore not installed")
        if getattr(boto3, "__version__", "") == "stub":  # another test module stubbed boto3 out
            self.skipTest("boto3 stubbed by the stdlib-only tests")
        fake_credentials = dict(zip(("aws_access_key_id", "aws_secret_access_key", "aws_session_token"),
                                    ("AKIAEXAMPLE", "EXAMPLE" * 5, "tok")))  # the documented example key, not a secret
        session = boto3.Session(region_name="eu-central-1", **fake_credentials)
        t = ht.HttpTarget("https://svc.lattice.example/v1/chat/completions", "eu-central-1", "sigv4:vpc-lattice-svcs", session=session)
        body = b'{"model":"m"}'
        headers = t._sign(body, {"Content-Type": "application/json"})
        self.assertIn("Authorization", headers)
        self.assertIn("vpc-lattice-svcs/aws4_request", headers["Authorization"])
        self.assertIn("x-amz-content-sha256", headers["Authorization"].lower())
        self.assertEqual(headers["X-Amz-Security-Token"], "tok")
        self.assertEqual(headers["x-amz-content-sha256"], "UNSIGNED-PAYLOAD")  # Lattice refuses signed payloads
        t2 = ht.HttpTarget("https://abc.execute-api.eu-central-1.amazonaws.com/prod/v1", "eu-central-1", "sigv4:execute-api", session=session)
        self.assertEqual(len(t2._sign(body, {"Content-Type": "application/json"})["x-amz-content-sha256"]), 64)


# ---------------------------------------------------------------------- a real HTTPS server (SSE)

def es_frame(headers, payload=b""):
    """One AWS event-stream frame (CRCs left at zero: the transport does not check them)."""
    h = b"".join(bytes([len(k)]) + k.encode() + b"\x07" + len(v).to_bytes(2, "big") + v.encode() for k, v in headers.items())
    total = 12 + len(h) + len(payload) + 4
    return total.to_bytes(4, "big") + len(h).to_bytes(4, "big") + b"\0\0\0\0" + h + payload + b"\0\0\0\0"


class SSEHandler(BaseHTTPRequestHandler):
    seen = []   # (path, X-Amzn-SageMaker-Accept) of event-stream requests

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(n) or b"{}")
        if self.path.endswith("/invocations-response-stream"):
            SSEHandler.seen.append((self.path, self.headers.get("X-Amzn-SageMaker-Accept")))
            self.send_response(200); self.send_header("Content-Type", "application/vnd.amazon.eventstream"); self.end_headers()
            part = {":message-type": "event", ":event-type": "PayloadPart", ":content-type": "application/octet-stream"}
            for i in range(3):
                self.wfile.write(es_frame(part, f"data: {{\"i\": {i}}}\n\n".encode())); self.wfile.flush()
            if "boom" in self.path:
                self.wfile.write(es_frame({":message-type": "exception", ":exception-type": "ModelStreamError"}, b'{"Message":"model died"}'))
            self.wfile.flush()
            return
        if self.path.endswith("/shed"):
            self.send_response(503); self.send_header("Content-Type", "application/json"); self.end_headers()
            self.wfile.write(b'{"error":"queue full"}'); return
        if body.get("stream"):
            self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()
            for i in range(3):
                self.wfile.write(f"data: {{\"i\": {i}}}\n\n".encode()); self.wfile.flush()
            self.wfile.write(b"data: [DONE]\n\n"); self.wfile.flush()
            return
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
        self.wfile.write(json.dumps({"echo": body, "auth": self.headers.get("Authorization", "")}).encode())

    def log_message(self, *a):
        pass


class RealServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which("openssl"):
            raise unittest.SkipTest("openssl not available")
        cls.dir = tempfile.mkdtemp()
        crt, key = os.path.join(cls.dir, "s.crt"), os.path.join(cls.dir, "s.key")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", crt, "-days", "1",
                        "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost"], check=True, capture_output=True)
        cls.crt = crt
        cls.server = HTTPServer(("127.0.0.1", 0), SSEHandler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); ctx.load_cert_chain(crt, key)
        cls.server.socket = ctx.wrap_socket(cls.server.socket, server_side=True)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True); cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        shutil.rmtree(cls.dir, ignore_errors=True)

    def target(self, path="/v1/chat/completions"):
        return ht.HttpTarget(f"https://localhost:{self.port}{path}", "eu-central-1", "none", ca_file=self.crt)

    def test_post_and_stream(self):
        status, headers, data = self.target().post(ht.chat_body("m", [{"role": "user", "content": "hi"}]))
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["echo"]["model"], "m")
        status, headers, events = self.target().post(ht.chat_body("m", [], stream=True), stream=True)
        self.assertEqual(headers["content-type"], "text/event-stream")
        chunks = [e["PayloadPart"]["Bytes"] for e in events]
        self.assertEqual(len(chunks), 4)
        self.assertEqual(chunks[0], b'data: {"i": 0}\n\n')
        self.assertEqual(chunks[-1], b"data: [DONE]\n\n")

    def test_sagemaker_runtime_url_streams_through_the_response_stream_api(self):
        """A SageMaker runtime URL with sigv4:sagemaker: a stream goes to /invocations-response-stream and the
        event-stream frames come back as chunks as they arrive (the /invocations path returns it whole)."""
        try:
            import boto3
        except ImportError:
            self.skipTest("botocore not installed")
        if getattr(boto3, "__version__", "") == "stub":
            self.skipTest("boto3 stubbed by the stdlib-only tests")
        fake = dict(zip(("aws_access_key_id", "aws_secret_access_key"), ("AKIAEXAMPLE", "EXAMPLE" * 5)))
        session = boto3.Session(region_name="eu-central-1", **fake)

        def target(name):
            return ht.HttpTarget(f"https://localhost:{self.port}/endpoints/{name}/invocations", "eu-central-1",
                                 "sigv4:sagemaker", session=session, ca_file=self.crt)
        SSEHandler.seen.clear()
        status, headers, events = target("m").post(b'{"stream": true}', stream=True)
        self.assertEqual(headers["content-type"], "application/vnd.amazon.eventstream")
        chunks = [e["PayloadPart"]["Bytes"] for e in events]
        self.assertEqual(chunks, [f'data: {{"i": {i}}}\n\n'.encode() for i in range(3)])
        self.assertEqual(SSEHandler.seen, [("/endpoints/m/invocations-response-stream", "text/event-stream")])
        # Not a stream: the plain path, as before.
        status, headers, data = target("m").post(b'{"x": 1}')
        self.assertEqual(json.loads(data)["echo"], {"x": 1})
        # An exception frame in the stream fails it as a 5xx (counts toward the circuit, not retried).
        status, headers, events = target("boom").post(b'{"stream": true}', stream=True)
        with self.assertRaises(ht.HttpError) as cm:
            list(events)
        self.assertEqual(cm.exception.status, 500)
        self.assertIn("ModelStreamError", str(cm.exception))

    def test_503_is_an_overload_error(self):
        with self.assertRaises(ht.HttpError) as cm:
            self.target("/v1/shed").post(b"{}")
        self.assertEqual(cm.exception.status, 503)
        self.assertTrue(_overloaded(cm.exception) and _retryable(cm.exception))

    def test_untrusted_certificate_is_a_tls_error_not_a_region_failure(self):
        t = ht.HttpTarget(f"https://localhost:{self.port}/v1", "eu-central-1", "none")  # no ca_file: self-signed is untrusted
        with self.assertRaises(ht.TlsError) as cm:
            t.post(b"{}")
        self.assertFalse(_retryable(cm.exception))
        self.assertEqual(_circuit_outcome(cm.exception), "neutral")

    def test_connection_refused(self):
        t = ht.HttpTarget("https://127.0.0.1:1/v1", "eu-central-1", "none")
        with self.assertRaises(ht.EndpointConnectionError):
            t.post(b"{}")

    def test_router_end_to_end_over_https(self):
        base = f"https://localhost:{self.port}"
        it = {"home": "eu-central-1", "updated_at": NOW, "weights": {"eu-central-1": 1.0}, "serving": ["eu-central-1", "eu-north-1"],
              "reason": "t", "targets": {"eu-central-1": {"url": f"{base}/v1/shed", "auth": "none", "endpoint": "a"},
                                         "eu-north-1": {"url": f"{base}/v1/chat/completions", "auth": "none", "endpoint": "b"}}}
        r = Router("llm", "t", "eu-central-1", load_item=lambda: it, clock=lambda: NOW,
                   http_factory=lambda t: ht.HttpTarget(t.url, t.region, t.auth, ca_file=self.crt))
        res = r.invoke(ht.chat_body("m", []))
        self.assertEqual((res.region, res.retried), ("eu-north-1", True))  # home shed, retried at once
        region, stream = r.invoke_stream(ht.chat_body("m", [], stream=True))
        self.assertEqual(region, "eu-north-1")
        self.assertEqual(len(list(stream)), 4)


if __name__ == "__main__":
    unittest.main()


class KeepAliveHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    connections = 0

    def setup(self):
        KeepAliveHandler.connections += 1
        super().setup()

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0)); self.rfile.read(n)
        if self.path.endswith("/shed"):
            body, code = b'{"error":"queue full"}', 503
        elif self.path.endswith("/close"):
            self.send_response(200); self.send_header("Content-Length", "2"); self.send_header("Connection", "close")
            self.end_headers(); self.wfile.write(b"{}"); self.close_connection = True; return
        else:
            body, code = b'{"ok": true}', 200
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

    def log_message(self, *a):
        pass


class KeepAlive(unittest.TestCase):
    """The transport reuses one connection per thread (round 23: the TLS handshake was ~95 ms of a 258 ms
    cross-Region request); a server that closes is followed; a kept connection the server dropped is retried once."""
    @classmethod
    def setUpClass(cls):
        if not shutil.which("openssl"):
            raise unittest.SkipTest("openssl not available")
        cls.dir = tempfile.mkdtemp()
        cls.crt, key = os.path.join(cls.dir, "s.crt"), os.path.join(cls.dir, "s.key")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", cls.crt, "-days", "1",
                        "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost"], check=True, capture_output=True)
        from http.server import ThreadingHTTPServer  # kept-alive connections would block a single-threaded server
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), KeepAliveHandler)
        cls.server.daemon_threads = True
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); ctx.load_cert_chain(cls.crt, key)
        cls.server.socket = ctx.wrap_socket(cls.server.socket, server_side=True)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True); cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        shutil.rmtree(cls.dir, ignore_errors=True)

    def target(self, path="/v1/chat/completions"):
        return ht.HttpTarget(f"https://localhost:{self.port}{path}", "eu-central-1", "none", ca_file=self.crt)

    def test_one_connection_per_thread_across_requests_and_errors(self):
        KeepAliveHandler.connections = 0
        t = self.target()
        for _ in range(3):
            self.assertEqual(t.post(b"{}")[0], 200)
        with self.assertRaises(ht.HttpError):
            self.target("/v1/shed").post(b"{}")  # a different target object: its own connection
        with self.assertRaises(ht.HttpError):
            self._shed(t)
        self.assertEqual(KeepAliveHandler.connections, 2)
        # Another thread gets its own connection; the first thread's is untouched.
        done = []
        th = threading.Thread(target=lambda: done.append(t.post(b"{}")[0])); th.start(); th.join()
        self.assertEqual((done, KeepAliveHandler.connections), ([200], 3))

    def _shed(self, t):
        shed = self.target("/v1/shed"); shed._local = t._local  # same thread-local pool, 503 keeps the connection
        shed.post(b"{}")

    def test_server_close_is_followed_and_a_dropped_connection_is_retried(self):
        KeepAliveHandler.connections = 0
        t = self.target("/v1/close")
        self.assertEqual(t.post(b"{}")[0], 200)
        self.assertIsNone(getattr(t._local, "conn", None))  # Connection: close -> not kept
        t2 = self.target()
        self.assertEqual(t2.post(b"{}")[0], 200)
        kept = t2._local.conn
        kept.sock.close()  # the server side went away (idle timeout): the next post retries on a fresh connection
        self.assertEqual(t2.post(b"{}")[0], 200)
        self.assertIsNot(t2._local.conn, kept)


class SageMakerRuntime424(unittest.TestCase):
    def test_424_carries_the_models_status(self):
        # Round 19: a HyperPod model behind its SageMaker endpoint. The runtime answers 424 and names
        # the model's status in the message; a 503 behind it is a shed (retried elsewhere, neutral).
        e = ht.HttpError(424, b'{"ErrorCode":"INTERNAL_FAILURE_FROM_MODEL","Message":"Received server error (503) from primary"}', "https://runtime.sagemaker.eu-north-1.amazonaws.com/endpoints/x/invocations")
        self.assertEqual(e.response["Error"]["Code"], "ModelError")
        self.assertEqual(e.response["OriginalStatusCode"], 503)
        e = ht.HttpError(424, b'{"Message":"something else"}', "https://runtime.sagemaker.eu-north-1.amazonaws.com/endpoints/x/invocations")
        self.assertEqual((e.response["Error"]["Code"], e.response["OriginalStatusCode"]), ("ModelError", 500))

