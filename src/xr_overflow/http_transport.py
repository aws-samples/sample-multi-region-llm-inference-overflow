# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""HTTP transport for EKS targets: POST JSON to an OpenAI-compatible server, optionally streaming SSE.

The router treats an EKS Region like a SageMaker one; only the call differs. This module speaks
HTTPS with the standard library (one connection per request, 2 s connect, 120 s read), signs with
SigV4 when the target says so (VPC Lattice `vpc-lattice-svcs`, API Gateway `execute-api`), presents a
client certificate for mTLS, and turns HTTP failures into exceptions shaped like botocore's
ClientError so the router's retry, overload and circuit rules apply unchanged:

  429, 503              overload (shed): retried elsewhere, neutral for the circuit
  424                   SageMaker runtime in front of a HyperPod model: ModelError with the model's own
                        status taken from the message ("Received server error (503) from primary"), so
                        a 503 behind it is a shed and anything else counts
  502                   the gateway could not reach a pod: retried elsewhere, counts as a failure
  504                   the gateway gave up waiting; the model may have run: not retried, counts
  other 5xx             model error: not retried, counts
  4xx                   the request: not retried, neutral
  connect failures      EndpointConnectionError / ConnectTimeoutError: retried, count
  read failures         ReadTimeoutError / ConnectionClosedError: not retried, count
"""

from __future__ import annotations

import hashlib
import http.client
import json
import re
import os
import socket
import struct
import threading
import ssl
import urllib.parse
from typing import Any, Iterator, Mapping

CONNECT_TIMEOUT = 2.0
READ_TIMEOUT = 120.0


class EndpointConnectionError(Exception):
    """No connection could be made (refused, unresolvable, unreachable)."""


class ConnectTimeoutError(Exception):
    """The TCP/TLS handshake did not finish in time."""


class ReadTimeoutError(Exception):
    """The request was sent; the response did not arrive in time."""


class ConnectionClosedError(Exception):
    """The connection dropped after the request was sent."""


class TlsError(Exception):
    """The server's certificate was not trusted (or the client certificate was refused): a configuration
    problem, not a Region failure. Not retried elsewhere, neutral for the circuit."""


_INNER_STATUS = re.compile(r"server error \((\d{3})\)")


class HttpError(Exception):
    """A non-2xx response, with a botocore-like `response` so the router can classify it."""

    def __init__(self, status: int, body: bytes, url: str):
        text = body[:300].decode(errors="replace")
        super().__init__(f"HTTP {status} from {url}: {text}")
        self.status, self.body, self.url = status, body, url
        original = status
        if status == 424:                 # SageMaker runtime wrapping the model's error (HyperPod endpoint)
            code = "ModelError"
            m = _INNER_STATUS.search(text)
            original = int(m.group(1)) if m else 500
        elif status in (429, 503):
            code = "ModelError"           # the server shed the request (vLLM bounded queue, a 429 from a gateway)
        elif status == 502:
            code = "InternalDependencyException"  # the gateway found no healthy pod: retry elsewhere, counts
        elif status == 504:
            code = "GatewayTimeout"       # the model may have run: not retried, counts (see router._circuit_outcome)
        elif status >= 500:
            code = "ModelError"
        elif status in (401, 403):
            code = "AccessDeniedException"
        else:
            code = "ValidationError"
        self.response = {"Error": {"Code": code, "Message": text}, "OriginalStatusCode": original,
                         "ResponseMetadata": {"HTTPStatusCode": status}}


class HttpTarget:
    """One Region's HTTP entry point: URL, auth, TLS material. Thread-safe: each thread keeps its own
    connection and reuses it across requests (round 23 measured the TLS handshake at ~95 ms of a 258 ms
    cross-Region request); a streaming response owns its connection and closes it when done."""

    def __init__(self, url: str, region: str, auth: str = "none", session: Any = None,
                 client_cert: tuple[str, str] | None = None, ca_file: str | None = None,
                 connect_timeout: float = CONNECT_TIMEOUT, read_timeout: float = READ_TIMEOUT):
        self.url, self.region, self.auth = url, region, auth
        self.session = session
        self._parts = urllib.parse.urlsplit(url)
        if self._parts.scheme != "https":
            raise ValueError(f"EKS target must be https: {url}")
        self.connect_timeout, self.read_timeout = connect_timeout, read_timeout
        self._ctx = ssl.create_default_context()  # system roots (public certificates, e.g. VPC Lattice's)
        if ca_file:
            self._ctx.load_verify_locations(cafile=ca_file)  # plus the private or test CA
        cert = client_cert or _cert_from_env()
        if auth == "mtls":
            if not cert:
                raise ValueError("auth 'mtls' needs client_cert=(cert, key) or XR_CLIENT_CERT/XR_CLIENT_KEY")
            self._ctx.load_cert_chain(cert[0], cert[1])
        elif cert:
            self._ctx.load_cert_chain(cert[0], cert[1])  # harmless if the server does not ask
        self._creds = None
        self._local = threading.local()

    def close(self) -> None:
        """Drop this thread's kept connection (tests and long-lived callers that retire a target)."""
        conn = getattr(self._local, "conn", None)
        self._local.conn = None
        if conn is not None:
            conn.close()

    # ------------------------------------------------------------------ requests

    def post(self, body: bytes, content_type: str = "application/json", accept: str | None = None,
             stream: bool = False) -> tuple[int, dict[str, str], Any]:
        """Send; return (status, headers, body bytes) or, with stream=True, (status, headers, response)
        where response is the open http.client response (read it, then close())."""
        headers = {"Content-Type": content_type, "Accept": accept or ("text/event-stream" if stream else "application/json"),
                   "Host": self._parts.netloc, "User-Agent": "xr-overflow-router"}
        # A SageMaker runtime URL (a HyperPod model's endpoint, or any endpoint addressed by URL): its
        # /invocations path returns a stream whole once the model has finished (rounds 19 and 25), while the
        # response-stream API sends it as it is produced, framed as an AWS event stream. Streams go there.
        path = self._parts.path
        event_stream = stream and self.auth == "sigv4:sagemaker" and path.endswith("/invocations")
        if event_stream:
            path += "-response-stream"
            headers["X-Amzn-SageMaker-Accept"] = headers.pop("Accept")
        if self.auth.startswith("sigv4:"):
            headers.update(self._sign(body, headers, path))
        reused = getattr(self._local, "conn", None) is not None
        conn = self._take_connection()
        try:
            conn.putrequest("POST", path + (f"?{self._parts.query}" if self._parts.query else ""),
                            skip_host=True, skip_accept_encoding=True)
            for k, v in headers.items():
                conn.putheader(k, v)
            conn.putheader("Content-Length", str(len(body)))
            conn.endheaders(body)
            conn.sock.settimeout(self.read_timeout)
            resp = conn.getresponse()
        except socket.timeout:
            conn.close()
            raise ReadTimeoutError(self.url) from None
        except (ConnectionResetError, BrokenPipeError, http.client.RemoteDisconnected, ssl.SSLEOFError, OSError) as e:
            conn.close()
            if reused:
                # The server closed an idle kept-alive connection (ALB idle timeout, pod restart): one
                # fresh attempt before reporting it; the request was not processed if the write failed.
                return self.post(body, content_type, accept, stream)
            raise ConnectionClosedError(f"{self.url}: {e}") from None
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        keep = resp.version >= 11 and hdrs.get("connection", "").lower() != "close"
        if resp.status >= 400:
            data = _read_all(resp)
            self._give_back(conn, keep)
            raise HttpError(resp.status, data, self.url)
        if stream:
            if event_stream or "vnd.amazon.eventstream" in hdrs.get("content-type", ""):
                return resp.status, hdrs, _EventStreamResponse(conn, resp)
            return resp.status, hdrs, _StreamingResponse(conn, resp)  # the stream owns and closes it
        try:
            data = _read_all(resp)
        except Exception:
            conn.close()
            raise
        self._give_back(conn, keep)
        return resp.status, hdrs, data

    def _take_connection(self) -> http.client.HTTPSConnection:
        conn = getattr(self._local, "conn", None)
        self._local.conn = None
        return conn if conn is not None else self._connect()

    def _give_back(self, conn: http.client.HTTPSConnection, keep: bool) -> None:
        if keep and conn.sock is not None:
            self._local.conn = conn
        else:
            conn.close()

    def _connect(self) -> http.client.HTTPSConnection:
        port = self._parts.port or 443
        conn = http.client.HTTPSConnection(self._parts.hostname, port, timeout=self.connect_timeout, context=self._ctx)  # nosemgrep: httpsconnection-detected - explicit SSLContext, certificate and host checks on
        try:
            conn.connect()
        except socket.timeout:
            raise ConnectTimeoutError(self.url) from None
        except ssl.SSLError as e:
            raise TlsError(f"{self.url}: {e}") from None
        except (ConnectionRefusedError, socket.gaierror, OSError) as e:
            raise EndpointConnectionError(f"{self.url}: {e}") from None
        return conn

    # ------------------------------------------------------------------ SigV4

    def _sign(self, body: bytes, headers: Mapping[str, str], path: str | None = None) -> dict[str, str]:
        from botocore.auth import SigV4Auth
        from botocore.awsrequest import AWSRequest
        service = self.auth.split(":", 1)[1]
        if self._creds is None:
            factory = self.session or __import__("boto3")
            session = factory if hasattr(factory, "get_credentials") else factory.Session()
            self._creds = session.get_credentials()
        if self._creds is None:
            raise PermissionError("no AWS credentials for SigV4 signing")
        # VPC Lattice requires the x-amz-content-sha256 header and refuses signed payloads ("Signed payloads
        # are not supported", round 18): it must be UNSIGNED-PAYLOAD there. API Gateway accepts a signed hash.
        unsigned = service == "vpc-lattice-svcs"
        url = self.url if path is None or path == self._parts.path else urllib.parse.urlunsplit(self._parts._replace(path=path))
        req = AWSRequest(method="POST", url=url, data=body,
                         headers={"Content-Type": headers["Content-Type"],
                                  "x-amz-content-sha256": "UNSIGNED-PAYLOAD" if unsigned else hashlib.sha256(body).hexdigest()})
        if unsigned:
            req.context["payload_signing_enabled"] = False
        SigV4Auth(self._creds, service, self.region).add_auth(req)
        out = {k: v for k, v in req.headers.items() if k.lower() in ("authorization", "x-amz-date", "x-amz-security-token")}
        out["x-amz-content-sha256"] = req.headers.get("x-amz-content-sha256") or req.headers.get("X-Amz-Content-SHA256") \
            or ("UNSIGNED-PAYLOAD" if unsigned else hashlib.sha256(body).hexdigest())
        return out


class _StreamingResponse:
    """Iterates an SSE (or chunked) response as the dict events the router's Stream expects
    ({"PayloadPart": {"Bytes": ...}}), one SSE event (up to the blank line) per item. close() drops
    the connection, which stops the server generating."""

    def __init__(self, conn: http.client.HTTPSConnection, resp: http.client.HTTPResponse):
        self._conn, self._resp = conn, resp

    def __iter__(self) -> Iterator[dict[str, Any]]:
        buf = b""
        try:
            while True:
                try:
                    line = self._resp.readline()
                except socket.timeout:
                    raise ReadTimeoutError("stream read timed out") from None
                except (ConnectionResetError, http.client.IncompleteRead, ssl.SSLEOFError) as e:
                    raise ConnectionClosedError(str(e)) from None
                if not line:
                    if buf:
                        yield {"PayloadPart": {"Bytes": buf}}
                    return
                buf += line
                if line in (b"\n", b"\r\n"):  # end of one SSE event
                    yield {"PayloadPart": {"Bytes": buf}}
                    buf = b""
        finally:
            self.close()

    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:  # noqa: BLE001
            pass


class _EventStreamResponse:
    """Iterates a SageMaker response stream (application/vnd.amazon.eventstream) as the dict events the router's
    Stream expects: each PayloadPart frame is one item, as it arrives. An exception frame (ModelStreamError,
    InternalStreamFailure) raises HttpError 500 so the stream counts as failed. Frame layout: total length (4),
    headers length (4), prelude CRC (4), headers, payload, message CRC (4); the CRCs are not checked (TLS)."""

    def __init__(self, conn: http.client.HTTPSConnection, resp: http.client.HTTPResponse):
        self._conn, self._resp = conn, resp

    def _read(self, n: int) -> bytes:
        try:
            data = self._resp.read(n)
        except socket.timeout:
            raise ReadTimeoutError("stream read timed out") from None
        except (ConnectionResetError, http.client.IncompleteRead, ssl.SSLEOFError) as e:
            raise ConnectionClosedError(str(e)) from None
        return data

    def __iter__(self) -> Iterator[dict[str, Any]]:
        try:
            while True:
                prelude = self._read(12)
                if not prelude:
                    return
                if len(prelude) < 12:
                    raise ConnectionClosedError("event stream ended inside a frame")
                total, hlen = struct.unpack(">II", prelude[:8])
                rest = self._read(total - 12)
                if len(rest) < total - 12:
                    raise ConnectionClosedError("event stream ended inside a frame")
                headers, payload = _event_headers(rest[:hlen]), rest[hlen:-4]
                if headers.get(":message-type") == "exception" or headers.get(":message-type") == "error":
                    name = headers.get(":exception-type") or headers.get(":error-code") or "StreamError"
                    raise HttpError(500, payload or name.encode(), f"response stream: {name}")
                if headers.get(":event-type") == "PayloadPart" and payload:
                    yield {"PayloadPart": {"Bytes": payload}}
        finally:
            self.close()

    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:  # noqa: BLE001
            pass


def _event_headers(raw: bytes) -> dict[str, str]:
    """String headers of one event-stream frame (name length, name, type 7, value length, value); others skipped."""
    out: dict[str, str] = {}
    i = 0
    sizes = {0: 0, 1: 0, 2: 1, 3: 2, 4: 4, 5: 8, 8: 8, 9: 16}  # fixed-size value types
    while i < len(raw):
        n = raw[i]
        name = raw[i + 1:i + 1 + n].decode("utf-8", "replace")
        i += 1 + n
        kind = raw[i]
        i += 1
        if kind in (6, 7):  # byte array, string: 2-byte length
            (ln,) = struct.unpack(">H", raw[i:i + 2])
            value = raw[i + 2:i + 2 + ln]
            i += 2 + ln
            if kind == 7:
                out[name] = value.decode("utf-8", "replace")
        else:
            i += sizes.get(kind, 0)
    return out


def _read_all(resp: http.client.HTTPResponse) -> bytes:
    try:
        return resp.read()
    except socket.timeout:
        raise ReadTimeoutError("response read timed out") from None
    except (http.client.IncompleteRead, ConnectionResetError) as e:
        raise ConnectionClosedError(str(e)) from None


def _cert_from_env() -> tuple[str, str] | None:
    cert, key = os.environ.get("XR_CLIENT_CERT"), os.environ.get("XR_CLIENT_KEY")
    return (cert, key) if cert and key else None


def chat_body(model: str, messages: list[dict[str, str]], stream: bool = False, **params: Any) -> bytes:
    """A convenience for OpenAI-compatible servers (vLLM): the JSON body of a chat completion."""
    return json.dumps({"model": model, "messages": messages, "stream": stream, **params}).encode()
