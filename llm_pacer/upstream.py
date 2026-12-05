"""Zero-dependency HTTP/HTTPS streaming forwarder, Retry-After parser & SSRF guard."""

from __future__ import annotations

import http.client
import ipaddress
import random
import re
import socket
import ssl
from dataclasses import dataclass
from typing import Dict, Iterator, List, Optional, Tuple
from urllib.parse import urlparse

from .credentials import CREDENTIAL_OVERRIDE_HEADER
from .providers import join_upstream_path

HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
}

INTERNAL_PACER_HEADERS = {
    "x-pacer-upstream",
    "x-pacer-lane",
    "x-pacer-provider",
    CREDENTIAL_OVERRIDE_HEADER,
}

_BLOCKED_METADATA_HOSTS = {
    "169.254.169.254",
    "metadata.google.internal",
    "metadata.goog",
    "100.100.100.200",
}


class DisallowedUpstreamError(ValueError):
    """Raised when a dynamic upstream URL or CONNECT target violates safety rules."""


def validate_upstream_host(hostname: str) -> None:
    """Block cloud instance metadata endpoints to prevent accidental SSRF."""
    h = hostname.strip().strip("[]").lower()
    if not h:
        raise DisallowedUpstreamError("Missing upstream hostname.")
    if h in _BLOCKED_METADATA_HOSTS:
        raise DisallowedUpstreamError(f"Upstream host '{hostname}' is blocked for security.")
    try:
        ip = ipaddress.ip_address(h)
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
            raise DisallowedUpstreamError(f"Upstream IP '{hostname}' is not allowed.")
    except ValueError:
        pass  # Standard DNS hostname


def validate_dynamic_upstream_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme.lower() not in ("http", "https"):
        raise DisallowedUpstreamError(f"Unsupported upstream scheme '{parsed.scheme}'.")
    validate_upstream_host(parsed.hostname or "")


@dataclass
class UpstreamResponse:
    status: int
    reason: str
    headers: List[Tuple[str, str]]
    _conn: http.client.HTTPConnection
    _resp: http.client.HTTPResponse

    def iter_chunks(self, chunk_size: int = 4096) -> Iterator[bytes]:
        """Yield bytes as they arrive.

        `read(n)` would block until n bytes accumulate, which delays every SSE frame
        until a 4 KiB buffer fills. `read1(n)` returns after a single socket read, so a
        token reaches the CLI when the provider emits it.
        """
        try:
            while True:
                chunk = self._resp.read1(chunk_size)
                if not chunk:
                    break
                yield chunk
        finally:
            self.close()

    def read_all(self) -> bytes:
        try:
            return self._resp.read()
        finally:
            self.close()

    def close(self) -> None:
        for closer in (getattr(self._resp, "close", None), self._conn.close):
            try:
                if closer is not None:
                    closer()
            except Exception:
                pass

    def _socket(self) -> Optional[socket.socket]:
        """Find the socket backing this response.

        `HTTPConnection.sock` is already None for close-delimited responses (which is
        what every SSE stream is), so fall back to the socket the response itself holds.
        """
        sock = getattr(self._conn, "sock", None)
        if sock is not None:
            return sock
        raw = getattr(getattr(self._resp, "fp", None), "raw", None)
        return getattr(raw, "_sock", None)

    def abort(self) -> None:
        """Wake a reader thread blocked on this response.

        Only the socket is shut down here: calling `close()` on a buffered response while
        another thread is inside `read1()` blocks on the buffer's lock and would freeze
        the event loop. The reader thread closes the response when its read returns.
        """
        sock = self._socket()
        if sock is None:
            return
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass


def open_upstream_request(
    upstream_base_url: str,
    method: str,
    path_and_query: str,
    headers: Dict[str, str],
    body: bytes,
    timeout_sec: float = 180.0,
) -> UpstreamResponse:
    """Open an HTTP/HTTPS connection to the upstream provider with algebraic /v1 path joining."""
    parsed = urlparse(upstream_base_url)
    scheme = parsed.scheme.lower()
    host = parsed.hostname or "localhost"
    port = parsed.port or (443 if scheme == "https" else 80)
    full_path = join_upstream_path(upstream_base_url, path_and_query)

    if scheme == "https":
        ctx = ssl.create_default_context()
        conn: http.client.HTTPConnection = http.client.HTTPSConnection(
            host, port, timeout=timeout_sec, context=ctx
        )
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout_sec)

    host_header = f"{host}:{port}" if parsed.port else host
    forward_headers: Dict[str, str] = {"Host": host_header}
    for k, v in headers.items():
        lk = k.lower()
        if lk in HOP_BY_HOP_HEADERS or lk in INTERNAL_PACER_HEADERS:
            continue
        # Request uncompressed responses so we can inspect usageMetadata / SSE tokens without gunzip overhead
        if lk == "accept-encoding":
            forward_headers[k] = "identity"
            continue
        forward_headers[k] = v

    if body:
        forward_headers["Content-Length"] = str(len(body))

    conn.request(method, full_path, body=body if body else None, headers=forward_headers)
    resp = conn.getresponse()
    resp_headers = [
        (k, v) for (k, v) in resp.getheaders() if k.lower() not in HOP_BY_HOP_HEADERS
    ]
    return UpstreamResponse(
        status=resp.status,
        reason=resp.reason,
        headers=resp_headers,
        _conn=conn,
        _resp=resp,
    )


_DURATION_TOKEN_RE = re.compile(r"(\d+(?:\.\d+)?)(ms|s|m|h)", re.IGNORECASE)


def _parse_go_style_duration(raw: str) -> float | None:
    """Parse duration headers like '650ms', '2.5s', or '1m2s' emitted by Groq/OpenAI/OpenRouter."""
    matches = list(_DURATION_TOKEN_RE.finditer(raw.strip()))
    if not matches:
        return None
    total = 0.0
    for m in matches:
        val = float(m.group(1))
        unit = m.group(2).lower()
        if unit == "ms":
            total += val / 1000.0
        elif unit == "s":
            total += val
        elif unit == "m":
            total += val * 60.0
        elif unit == "h":
            total += val * 3600.0
    return total if total > 0 else None


def parse_retry_after(
    headers: List[Tuple[str, str]],
    error_body: bytes,
    attempt: int,
    base_backoff_sec: float = 2.0,
) -> float:
    """Parse Retry-After, retry-after-ms, x-ratelimit-reset-*, or Gemini retryDelay with jitter."""
    hmap = {k.lower(): v.strip() for k, v in headers}

    if "retry-after-ms" in hmap:
        try:
            return max(0.2, float(hmap["retry-after-ms"]) / 1000.0) * random.uniform(1.02, 1.15)
        except ValueError:
            pass

    if "retry-after" in hmap:
        try:
            return max(0.5, float(hmap["retry-after"])) * random.uniform(1.02, 1.15)
        except ValueError:
            dur = _parse_go_style_duration(hmap["retry-after"])
            if dur is not None:
                return max(0.5, dur) * random.uniform(1.02, 1.15)

    for reset_hdr in ("x-ratelimit-reset-requests", "x-ratelimit-reset-tokens"):
        if reset_hdr in hmap:
            dur = _parse_go_style_duration(hmap[reset_hdr])
            if dur is not None:
                return min(120.0, max(0.3, dur)) * random.uniform(1.02, 1.15)

    # Gemini JSON errors often embed `"retryDelay": "22s"` inside details
    if error_body:
        text = error_body.decode("utf-8", errors="ignore")
        m = re.search(r'"retryDelay"\s*:\s*"([0-9.]+)s"', text)
        if m:
            try:
                return max(0.5, float(m.group(1))) * random.uniform(1.02, 1.12)
            except ValueError:
                pass

    exp = min(60.0, base_backoff_sec * (2 ** attempt))
    return exp * random.uniform(0.85, 1.25)


def is_permanent_quota_or_billing_429(error_body: bytes) -> bool:
    """Distinguish permanent billing/plan 429s from transient RPM/TPM rate-limit 429s."""
    if not error_body:
        return False
    lower = error_body.decode("utf-8", errors="ignore").lower()
    permanent_markers = (
        "insufficient_quota",
        "billing_hard_limit_reached",
        "credit balance is too low",
        "plan_and_billing",
        "insufficient balance",
    )
    return any(marker in lower for marker in permanent_markers)
