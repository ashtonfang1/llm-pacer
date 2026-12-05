"""Async HTTP/1.1, WebSocket & CONNECT local pacing proxy with SSE heartbeats (zero fallbacks)."""

from __future__ import annotations

import asyncio
import json
import logging
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.client import responses as HTTP_REASON_PHRASES
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse

from . import __version__
from .config import PacerConfig, ProviderLimits
from .credentials import NONE, ROTATING, SHARED, STATIC
from .limiter import (
    DailyQuotaExhaustedError,
    ProviderLane,
    QueueFullError,
    QueueTimeoutError,
)
from .providers import (
    RequestProfile,
    StreamUsageTracker,
    detect_and_profile_request,
    extract_actual_tokens_from_json,
    join_upstream_path,
)
from .upstream import (
    INTERNAL_PACER_HEADERS,
    DisallowedUpstreamError,
    UpstreamResponse,
    is_permanent_quota_or_billing_429,
    open_upstream_request,
    parse_retry_after,
    validate_dynamic_upstream_url,
    validate_upstream_host,
)

logger = logging.getLogger("llm_pacer")

MAX_DYNAMIC_LANES = 256

# Generous enough for base64 image/audio parts, small enough that one client cannot
# park a handler on a bogus `Content-Length` until the process exits.
MAX_REQUEST_BODY_BYTES = 64 * 1024 * 1024

_EXTRA_REASON_PHRASES = {499: "Client Closed Request"}


class ClientDisconnectedError(Exception):
    """Raised when the caller hung up while its request waited for a lane slot."""


class BadRequestError(Exception):
    """Raised when the client sends a request this HTTP/1.1 front end cannot frame."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


class PacerProxyServer:
    """Zero-dependency asyncio proxy that queues and paces CLI LLM traffic without model fallbacks."""

    def __init__(self, config: PacerConfig) -> None:
        self.config = config
        self.started_at = time.time()
        self.lanes: Dict[str, ProviderLane] = {
            name: self._new_lane(name, limits) for name, limits in config.providers.items()
        }
        self._lane_lock = asyncio.Lock()
        self._server: Optional[asyncio.AbstractServer] = None
        self._conn_tasks: set[asyncio.Task] = set()
        self._lane_cap_warned = False
        # Each streamed response pins one worker thread for its whole life. The asyncio
        # default pool (min(32, cpu+4)) silently stalls streams past that count on small
        # machines, and lanes can be created lazily, so size from the queue bound
        # instead of the lanes present at startup.
        pool_size = min(256, max(16, config.max_queue_size))
        self._executor = ThreadPoolExecutor(
            max_workers=pool_size,
            thread_name_prefix="llm-pacer-upstream",
        )

    def _new_lane(
        self, name: str, limits: ProviderLimits, credential: Optional[str] = None
    ) -> ProviderLane:
        """Build a lane with this server's queue settings (shared by every lane source)."""
        return ProviderLane(
            name=name,
            limits=limits,
            max_queue_size=self.config.max_queue_size,
            max_queue_wait_sec=self.config.max_queue_wait_sec,
            heartbeat_interval_sec=self.config.heartbeat_interval_sec,
            credential=credential,
        )

    @property
    def bound_port(self) -> int:
        if self._server and self._server.sockets:
            return int(self._server.sockets[0].getsockname()[1])
        return self.config.port

    async def start(self) -> None:
        for lane in self.lanes.values():
            lane.ensure_started()
        self._server = await asyncio.start_server(
            self._track_connection, host=self.config.host, port=self.config.port
        )
        logger.info(
            "llm-pacer v%s listening on http://%s:%d (%d configured lanes)",
            __version__,
            self.config.host,
            self.bound_port,
            len(self.lanes),
        )

    async def close(self) -> None:
        """Stop accepting, cancel in-flight streams, then release every lane.

        Without cancelling handlers, `wait_closed()` blocks on live SSE connections, so
        Ctrl-C would keep streaming (and spending quota) until the upstream finished.
        """
        if self._server:
            self._server.close()
        pending = [task for task in self._conn_tasks if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.wait(pending, timeout=2.0)
        if self._server:
            try:
                await asyncio.wait_for(self._server.wait_closed(), timeout=2.0)
            except asyncio.TimeoutError:
                logger.debug("Timed out waiting for connections to close.")
        for lane in self.lanes.values():
            await lane.shutdown()
        self._executor.shutdown(wait=False)

    async def _track_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._conn_tasks.add(task)
        try:
            await self._handle_client(reader, writer)
        finally:
            if task is not None:
                self._conn_tasks.discard(task)

    def _find_configured_lane_by_endpoint(self, hostname: str, port: int, path: str = "") -> Optional[str]:
        h = hostname.lower()
        norm_p = path.strip("/")
        for name, limits in self.config.providers.items():
            if name.startswith(("dynamic:", "connect:")):
                continue
            parsed = urlparse(limits.upstream_base_url)
            p_port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
            if (parsed.hostname or "").lower() == h and p_port == port and parsed.path.strip("/") == norm_p:
                return name
        return None

    async def _resolve_base_lane_and_limits(
        self, profile: RequestProfile
    ) -> Tuple[ProviderLane, ProviderLimits]:
        """Resolve an existing lane, lazy-load a built-in preset, or spin up a dynamic host lane."""
        async with self._lane_lock:
            # 1. Dynamic upstream URL (/https://..., X-Pacer-Upstream, or HTTP forward proxy)
            if profile.dynamic_upstream_url:
                if not self.config.allow_dynamic_upstreams:
                    raise DisallowedUpstreamError(
                        "Dynamic upstream routing is disabled (set allow_dynamic_upstreams=true)."
                    )
                validate_dynamic_upstream_url(profile.dynamic_upstream_url)

                # Reuse an explicitly configured lane only when no custom lane name was requested
                dyn_parsed = urlparse(profile.dynamic_upstream_url)
                dyn_host = (dyn_parsed.hostname or "").lower()
                dyn_port = dyn_parsed.port or (443 if dyn_parsed.scheme.lower() == "https" else 80)
                auto_key = (
                    f"dynamic:{dyn_parsed.netloc.lower()}"
                    if dyn_parsed.port not in (None, 80, 443)
                    else f"dynamic:{dyn_host}"
                )
                if profile.provider == auto_key:
                    matched_name = self._find_configured_lane_by_endpoint(
                        dyn_host, dyn_port, dyn_parsed.path
                    )
                    if matched_name:
                        lane = self.lanes[matched_name]
                        lane.ensure_started()
                        return lane, self.config.providers[matched_name]

                lane_key = profile.provider
                if lane_key not in self.lanes:
                    if len(self.lanes) >= MAX_DYNAMIC_LANES:
                        raise DisallowedUpstreamError("Maximum dynamic provider lane cap reached.")
                    limits = self.config.build_dynamic_limits(
                        profile.dynamic_upstream_url, wire_format=profile.wire_format
                    )
                    self.config.providers[lane_key] = limits
                    lane = self._new_lane(lane_key, limits)
                    lane.ensure_started()
                    self.lanes[lane_key] = lane
                return self.lanes[lane_key], self.config.providers[lane_key]

            # 2. Already active lane
            if profile.provider in self.lanes:
                lane = self.lanes[profile.provider]
                lane.ensure_started()
                return lane, self.config.providers[profile.provider]

            # 3. Lazy-instantiate built-in preset (/groq, /openrouter, /deepseek, /mistral, etc.)
            preset_limits = self.config.resolve_preset_limits(profile.provider)
            if preset_limits is not None:
                self.config.providers[profile.provider] = preset_limits
                lane = self._new_lane(profile.provider, preset_limits)
                lane.ensure_started()
                self.lanes[profile.provider] = lane
                return lane, preset_limits

            # Fallback to the built-in openai lane, creating it on demand so a config
            # containing only custom lanes still serves plain OpenAI-style traffic.
            fallback = self.lanes.get("openai")
            if fallback is None:
                fallback_limits = self.config.build_dynamic_limits(
                    "https://api.openai.com", wire_format="openai"
                )
                self.config.providers["openai"] = fallback_limits
                fallback = self._new_lane("openai", fallback_limits)
                self.lanes["openai"] = fallback
            fallback.ensure_started()
            return fallback, self.config.providers["openai"]

    async def _resolve_lane_and_limits(
        self, profile: RequestProfile
    ) -> Tuple[ProviderLane, ProviderLimits]:
        """Resolve the provider lane, then bind it to the credential class in use.

        The first credential class to use a provider owns its base lane, so a normal
        single-key setup has exactly the queues, names and metrics it had before. Any
        other class gets a sibling lane with the same limits: its own FIFO, windows and
        429 cooldown. Static keys are isolated per key; rotating OAuth/signed traffic
        and keyless traffic share one "shared" lane, so they never inherit a static
        key's exhausted window and a signature that changes per request cannot churn
        lanes.
        """
        lane, limits = await self._resolve_base_lane_and_limits(profile)
        credential = profile.credential
        if not self.config.lane_by_key or credential is None:
            return lane, limits

        if credential.kind == STATIC and credential.fingerprint:
            binding = credential.fingerprint
        elif credential.kind in (ROTATING, NONE):
            binding = SHARED
        else:  # defensive: an unknown kind must not split anything
            return lane, limits

        async with self._lane_lock:
            if lane.credential is None:
                lane.credential = binding
                return lane, limits
            if lane.credential == binding:
                return lane, limits

            lane_name = f"{lane.name}#{binding}"
            sibling = self.lanes.get(lane_name)
            if sibling is None:
                at_cap = self._key_lane_count() >= self.config.max_key_lanes
                # The shared lane is the safety valve: even at the cap it is created,
                # so session/keyless traffic never inherits a static key's window.
                if at_cap and binding != SHARED:
                    self._warn_lane_cap()
                    return lane, limits
                sibling = self._new_lane(lane.name, limits, credential=binding)
                self.lanes[lane_name] = sibling
                if at_cap:
                    self._warn_lane_cap()
            sibling.ensure_started()
            return sibling, limits

    def _key_lane_count(self) -> int:
        return sum(1 for name in self.lanes if "#" in name)

    def _warn_lane_cap(self) -> None:
        if self._lane_cap_warned:
            return
        self._lane_cap_warned = True
        logger.warning(
            "Key-lane cap (%d) reached; new static keys share provider lanes and "
            "shared traffic keeps its own (see key_lane_cap_reached in /_pacer/status).",
            self.config.max_key_lanes,
        )

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            request_line = await reader.readline()
            if not request_line:
                return
            parts = request_line.decode("latin-1").strip().split(" ", 2)
            if len(parts) < 2:
                await self._send_json(writer, 400, {"error": "Malformed HTTP request line"})
                return
            method, target = parts[0].upper(), parts[1]

            headers: Dict[str, str] = {}
            while True:
                hline = await reader.readline()
                if not hline or hline in (b"\r\n", b"\n"):
                    break
                decoded = hline.decode("latin-1").rstrip("\r\n")
                if ":" in decoded:
                    k, v = decoded.split(":", 1)
                    headers[k.strip()] = v.strip()

            # Handle HTTPS_PROXY HTTP CONNECT TCP tunneling with per-host concurrency & rate pacing
            if method == "CONNECT":
                await self._handle_connect_tunnel(reader, writer, target)
                return

            body = await self._read_request_body(reader, headers)

            # Built-in local diagnostics & status endpoints
            if target in ("/_pacer/health", "/healthz") and method == "GET":
                await self._send_json(
                    writer,
                    200,
                    {
                        "status": "ok",
                        "version": __version__,
                        "uptime_sec": round(time.time() - self.started_at, 1),
                    },
                )
                return

            if target == "/_pacer/status" and method == "GET":
                await self._send_json(
                    writer,
                    200,
                    {
                        "version": __version__,
                        "uptime_sec": round(time.time() - self.started_at, 1),
                        "lane_by_key": self.config.lane_by_key,
                        "max_key_lanes": self.config.max_key_lanes,
                        "key_lane_cap_reached": self._lane_cap_warned,
                        "lanes": {
                            name: {
                                **lane.snapshot(),
                                "upstream_base_url": lane.limits.upstream_base_url,
                            }
                            for name, lane in self.lanes.items()
                        },
                    },
                )
                return

            lane_wf = {k: v.wire_format for k, v in self.config.providers.items()}
            profile = detect_and_profile_request(
                method,
                target,
                headers,
                body,
                known_lanes=self.config.providers.keys(),
                lane_wire_formats=lane_wf,
                shared_token_prefixes=tuple(self.config.shared_token_prefixes),
            )

            if profile.is_websocket:
                await self._dispatch_websocket_upgrade(reader, writer, method, headers, profile)
                return

            await self._dispatch_proxied_request(reader, writer, method, headers, body, profile)

        except BadRequestError as bad_exc:
            await self._send_json(
                writer,
                bad_exc.status,
                {"error": {"message": str(bad_exc), "type": "invalid_request"}},
            )
        except DisallowedUpstreamError as sec_exc:
            await self._send_json(
                writer,
                403,
                {"error": {"message": str(sec_exc), "type": "forbidden_upstream"}},
            )
        except (ConnectionResetError, BrokenPipeError, asyncio.IncompleteReadError):
            logger.debug("Client disconnected before response completed.")
        except Exception as exc:
            logger.exception("Unhandled proxy error: %s", exc)
            try:
                await self._send_json(
                    writer,
                    502,
                    {"error": {"message": f"llm-pacer internal error: {exc}", "type": "proxy_error"}},
                )
            except Exception:
                pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _read_request_body(
        self, reader: asyncio.StreamReader, headers: Dict[str, str]
    ) -> bytes:
        lower = {k.lower(): v for k, v in headers.items()}
        if lower.get("transfer-encoding", "").lower() == "chunked":
            chunks: List[bytes] = []
            while True:
                size_line = await reader.readline()
                if not size_line:
                    break
                try:
                    size = int(size_line.split(b";", 1)[0].strip(), 16)
                except ValueError as exc:
                    raise BadRequestError("Malformed chunk size in request body.") from exc
                if size < 0:
                    raise BadRequestError("Negative chunk size in request body.")
                if sum(len(chunk) for chunk in chunks) + size > MAX_REQUEST_BODY_BYTES:
                    raise BadRequestError(
                        f"Chunked request body exceeds the {MAX_REQUEST_BODY_BYTES} byte limit.",
                        status=413,
                    )
                if size == 0:
                    await reader.readline()  # trailing CRLF
                    break
                chunks.append(await reader.readexactly(size))
                await reader.readexactly(2)  # CRLF
            return b"".join(chunks)

        try:
            content_length = int(lower.get("content-length", "0") or "0")
        except ValueError as exc:
            raise BadRequestError("Malformed Content-Length header.") from exc
        if content_length < 0:
            raise BadRequestError("Negative Content-Length header.")
        if content_length > MAX_REQUEST_BODY_BYTES:
            raise BadRequestError(
                f"Request body of {content_length} bytes exceeds the "
                f"{MAX_REQUEST_BODY_BYTES} byte limit.",
                status=413,
            )
        if content_length > 0:
            return await reader.readexactly(content_length)
        return b""

    async def _pipe_bidirectional(
        self,
        r1: asyncio.StreamReader,
        w1: asyncio.StreamWriter,
        r2: asyncio.StreamReader,
        w2: asyncio.StreamWriter,
    ) -> None:
        async def copy_half(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
            try:
                while True:
                    data = await src.read(8192)
                    if not data:
                        break
                    dst.write(data)
                    await dst.drain()
            except Exception:
                pass
            finally:
                try:
                    if dst.can_write_eof():
                        dst.write_eof()
                except Exception:
                    pass

        t1 = asyncio.create_task(copy_half(r1, w2))
        t2 = asyncio.create_task(copy_half(r2, w1))
        _, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
        for p in pending:
            p.cancel()
            try:
                await p
            except asyncio.CancelledError:
                pass

    async def _handle_connect_tunnel(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
        target: str,
    ) -> None:
        """Pace and relay HTTPS_PROXY HTTP CONNECT tunnels for CLIs without base_url support."""
        if not self.config.allow_connect_tunnel:
            await self._send_json(
                client_writer,
                405,
                {"error": {"message": "HTTP CONNECT tunneling is disabled.", "type": "method_not_allowed"}},
            )
            return

        if ":" in target and not target.endswith("]"):
            host, port_s = target.rsplit(":", 1)
            port = int(port_s)
        else:
            host, port = target, 443
        host = host.strip("[]")
        validate_upstream_host(host)

        # Match to configured provider lane by hostname if possible, else create connect:<host> lane
        async with self._lane_lock:
            matched = self._find_configured_lane_by_endpoint(host, port)
            lane_name = matched or f"connect:{host.lower()}"
            if lane_name not in self.lanes:
                if len(self.lanes) >= MAX_DYNAMIC_LANES:
                    raise DisallowedUpstreamError("Maximum dynamic lane cap reached.")
                limits = self.config.build_dynamic_limits(f"https://{host}:{port}", wire_format="passthrough")
                self.config.providers[lane_name] = limits
                self.lanes[lane_name] = self._new_lane(lane_name, limits)
            lane = self.lanes[lane_name]
            lane.ensure_started()

        try:
            # No client-EOF watchdog here (unlike _acquire_slot): a tunnel carries raw
            # bytes as soon as it opens, so peeking at the reader could swallow them.
            lease = await lane.acquire(estimated_tokens=256)
        except (QueueFullError, QueueTimeoutError, DailyQuotaExhaustedError) as q_err:
            await self._send_json(client_writer, 429, {"error": {"message": str(q_err)}})
            return

        up_writer: Optional[asyncio.StreamWriter] = None
        try:
            up_reader, up_writer = await asyncio.wait_for(
                asyncio.open_connection(host, port),
                timeout=min(30.0, self.config.upstream_timeout_sec),
            )
            client_writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await client_writer.drain()
            await self._pipe_bidirectional(client_reader, client_writer, up_reader, up_writer)
        finally:
            if up_writer is not None:
                try:
                    up_writer.close()
                    await up_writer.wait_closed()
                except Exception:
                    pass
            await lane.release(lease, actual_tokens=0)

    async def _dispatch_websocket_upgrade(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
        method: str,
        headers: Dict[str, str],
        profile: RequestProfile,
    ) -> None:
        """Pace and forward HTTP/1.1 -> WebSocket (101 Switching Protocols) upgrades (e.g. Realtime APIs)."""
        lane, prov_cfg = await self._resolve_lane_and_limits(profile)
        try:
            # Same reasoning as the CONNECT path: WebSocket frames follow the 101, and
            # a peek could consume one, so the queue wait is not watched for EOF.
            lease = await lane.acquire(estimated_tokens=profile.estimated_tokens)
        except (QueueFullError, QueueTimeoutError, DailyQuotaExhaustedError) as q_err:
            await self._send_provider_error(
                client_writer,
                wire_format=profile.wire_format,
                status=429,
                message=str(q_err),
                sse_already_open=False,
            )
            return

        parsed = urlparse(prov_cfg.upstream_base_url)
        scheme = parsed.scheme.lower()
        host = parsed.hostname or "localhost"
        port = parsed.port or (443 if scheme in ("https", "wss") else 80)
        use_tls = scheme in ("https", "wss")
        full_path = join_upstream_path(prov_cfg.upstream_base_url, profile.upstream_path_and_query)

        up_writer: Optional[asyncio.StreamWriter] = None
        try:
            ssl_ctx = ssl.create_default_context() if use_tls else None
            up_reader, up_writer = await asyncio.wait_for(
                asyncio.open_connection(
                    host,
                    port,
                    ssl=ssl_ctx,
                    server_hostname=host if use_tls else None,
                ),
                timeout=min(30.0, self.config.upstream_timeout_sec),
            )

            host_hdr = f"{host}:{port}" if parsed.port else host
            req_lines = [f"{method} {full_path} HTTP/1.1\r\n", f"Host: {host_hdr}\r\n"]
            for k, v in headers.items():
                lk = k.lower()
                if lk in ("host",) or lk in INTERNAL_PACER_HEADERS:
                    continue
                req_lines.append(f"{k}: {v}\r\n")
            req_lines.append("\r\n")
            up_writer.write("".join(req_lines).encode("latin-1"))
            await up_writer.drain()

            await self._pipe_bidirectional(client_reader, client_writer, up_reader, up_writer)
        finally:
            if up_writer is not None:
                try:
                    up_writer.close()
                    await up_writer.wait_closed()
                except Exception:
                    pass
            await lane.release(lease)

    async def _acquire_slot(
        self,
        lane: ProviderLane,
        profile: RequestProfile,
        reader: Optional[asyncio.StreamReader],
        on_heartbeat,
    ):
        """Wait for a lane slot, abandoning the wait if the client hangs up.

        Without this, a Ctrl-C during a quiet queue wait still dispatches upstream once
        the slot opens, spending quota for a response nobody will read. The reader is
        safe to watch because every reply uses `Connection: close`, so a client never
        pipelines a second request on the same socket.
        """
        acquire_task = asyncio.create_task(
            lane.acquire(estimated_tokens=profile.estimated_tokens, on_heartbeat=on_heartbeat)
        )
        if reader is None:
            return await acquire_task

        watcher = asyncio.create_task(reader.read(1))
        try:
            await asyncio.wait({acquire_task, watcher}, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            acquire_task.cancel()
            watcher.cancel()
            raise

        # The client wins ties: if it hung up in the same tick the slot opened, the
        # request is already worthless, so hand the slot back instead of dispatching.
        if watcher.done():
            if not watcher.cancelled():
                watcher.exception()  # retrieve it so asyncio stops logging a reset
            await self._return_slot(acquire_task, lane)
            raise ClientDisconnectedError("it hung up while waiting for a slot")

        watcher.cancel()
        try:
            lease = acquire_task.result()
        except (QueueFullError, QueueTimeoutError, DailyQuotaExhaustedError):
            raise
        except Exception as exc:  # a failed heartbeat write means the client left
            raise ClientDisconnectedError(str(exc)) from exc

        if reader.at_eof():
            await lane.release(lease, actual_tokens=0)
            raise ClientDisconnectedError("it closed as the lane granted a slot")
        return lease

    async def _return_slot(self, acquire_task: asyncio.Task, lane: ProviderLane) -> None:
        """Cancel a pending acquire, releasing any lease it managed to take."""
        acquire_task.cancel()
        lease = None
        try:
            lease = await acquire_task
        except asyncio.CancelledError:
            if acquire_task.cancelled():
                return
            raise  # our own cancellation, not the acquire's
        except Exception:
            return
        if lease is not None:
            try:
                await lane.release(lease, actual_tokens=0)
            except Exception:
                pass

    async def _dispatch_proxied_request(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        method: str,
        headers: Dict[str, str],
        body: bytes,
        profile: RequestProfile,
    ) -> None:
        lane, prov_cfg = await self._resolve_lane_and_limits(profile)
        sse_headers_committed = False

        async def send_sse_heartbeat() -> None:
            nonlocal sse_headers_committed
            if not sse_headers_committed:
                await self._write_sse_preamble(writer, profile.provider)
                sse_headers_committed = True
            writer.write(b": llm-pacer-queue-heartbeat\n\n")
            await writer.drain()

        heartbeat_cb = send_sse_heartbeat if profile.is_sse else None

        attempt = 0
        while True:
            try:
                lease = await self._acquire_slot(lane, profile, reader, heartbeat_cb)
            except ClientDisconnectedError as gone:
                logger.debug("Client left before %s admitted it: %s", profile.provider, gone)
                await self._send_abandoned_response(
                    writer, profile, sse_headers_committed, gone
                )
                return
            except (QueueFullError, QueueTimeoutError, DailyQuotaExhaustedError) as q_err:
                await self._send_provider_error(
                    writer,
                    wire_format=profile.wire_format,
                    status=429,
                    message=str(q_err),
                    sse_already_open=sse_headers_committed,
                )
                return

            actual_tokens: Optional[int] = None
            upstream_resp: Optional[UpstreamResponse] = None
            try:
                upstream_resp = await asyncio.get_running_loop().run_in_executor(
                    self._executor,
                    open_upstream_request,
                    prov_cfg.upstream_base_url,
                    method,
                    profile.upstream_path_and_query,
                    headers,
                    body,
                    self.config.upstream_timeout_sec,
                )

                # Handle transient upstream 429 or 503/529 overload WITHOUT switching models
                if upstream_resp.status in (429, 503, 529):
                    err_body = await asyncio.get_running_loop().run_in_executor(
                        self._executor, upstream_resp.read_all
                    )
                    is_perm = upstream_resp.status == 429 and is_permanent_quota_or_billing_429(err_body)
                    actual_tokens = 0
                    if not is_perm and attempt < self.config.max_upstream_retries:
                        wait_sec = parse_retry_after(
                            upstream_resp.headers,
                            err_body,
                            attempt=attempt,
                            base_backoff_sec=self.config.base_backoff_sec,
                        )
                        logger.warning(
                            "%s Upstream returned %d on attempt %d/%d; cooling lane for %.2fs",
                            lane.label,
                            upstream_resp.status,
                            attempt + 1,
                            self.config.max_upstream_retries + 1,
                            wait_sec,
                        )
                        await lane.report_upstream_429(wait_sec)
                        attempt += 1
                        continue

                    if sse_headers_committed:
                        await self._write_sse_error_event(
                            writer, profile.wire_format, upstream_resp.status, err_body
                        )
                    else:
                        await self._write_raw_response(
                            writer,
                            upstream_resp.status,
                            upstream_resp.reason,
                            upstream_resp.headers,
                            err_body,
                        )
                    return

                resp_ct = ""
                for hk, hv in upstream_resp.headers:
                    if hk.lower() == "content-type":
                        resp_ct = hv.lower()
                        break

                should_stream = (
                    profile.is_streaming
                    or "text/event-stream" in resp_ct
                    or "application/x-ndjson" in resp_ct
                )

                if should_stream and 200 <= upstream_resp.status < 300:
                    actual_tokens = await self._stream_upstream_to_client(
                        writer,
                        upstream_resp,
                        profile,
                        sse_already_open=sse_headers_committed,
                    )
                else:
                    resp_body = await asyncio.get_running_loop().run_in_executor(
                        self._executor, upstream_resp.read_all
                    )
                    if 200 <= upstream_resp.status < 300:
                        try:
                            actual_tokens = extract_actual_tokens_from_json(
                                profile.wire_format,
                                json.loads(resp_body.decode("utf-8", errors="ignore")),
                            )
                        except json.JSONDecodeError:
                            actual_tokens = None
                    else:
                        actual_tokens = 0

                    if sse_headers_committed and upstream_resp.status >= 400:
                        await self._write_sse_error_event(
                            writer, profile.wire_format, upstream_resp.status, resp_body
                        )
                    else:
                        await self._write_raw_response(
                            writer,
                            upstream_resp.status,
                            upstream_resp.reason,
                            upstream_resp.headers,
                            resp_body,
                        )
                return
            finally:
                if upstream_resp is not None:
                    upstream_resp.close()
                await lane.release(lease, actual_tokens=actual_tokens)

    async def _stream_upstream_to_client(
        self,
        writer: asyncio.StreamWriter,
        upstream_resp: UpstreamResponse,
        profile: RequestProfile,
        sse_already_open: bool,
    ) -> Optional[int]:
        tracker = StreamUsageTracker(profile.wire_format)

        if not sse_already_open:
            status_line = f"HTTP/1.1 {upstream_resp.status} {upstream_resp.reason}\r\n"
            header_lines = [status_line]
            has_ct = False
            for k, v in upstream_resp.headers:
                if k.lower() == "content-type":
                    has_ct = True
                header_lines.append(f"{k}: {v}\r\n")
            if not has_ct and profile.is_sse:
                header_lines.append("Content-Type: text/event-stream; charset=utf-8\r\n")
            header_lines.append("Cache-Control: no-cache\r\n")
            header_lines.append(f"X-LLM-Pacer-Provider: {profile.provider}\r\n")
            header_lines.append("Connection: close\r\n\r\n")
            writer.write("".join(header_lines).encode("latin-1"))
            await writer.drain()

        loop = asyncio.get_running_loop()
        q: asyncio.Queue[Optional[bytes]] = asyncio.Queue(maxsize=32)
        # Set as soon as the client goes away so the reader thread stops pulling from
        # upstream instead of blocking forever on a queue nobody drains.
        stop = threading.Event()

        def offer(item: Optional[bytes], timeout: float = 10.0) -> bool:
            try:
                asyncio.run_coroutine_threadsafe(q.put(item), loop).result(timeout=timeout)
                return True
            except Exception:
                return False

        def pump_blocking() -> None:
            try:
                for chunk in upstream_resp.iter_chunks(4096):
                    if stop.is_set() or not offer(chunk):
                        break
            except Exception:
                logger.debug("Upstream stream ended early.", exc_info=True)
            finally:
                if not stop.is_set():
                    offer(None, timeout=2.0)

        pump_task = asyncio.ensure_future(
            loop.run_in_executor(self._executor, pump_blocking)
        )
        try:
            while True:
                chunk = await q.get()
                if chunk is None:
                    break
                tracker.feed(chunk)
                writer.write(chunk)
                await writer.drain()
        finally:
            stop.set()
            # Wake the reader thread even if it is parked inside a socket read, so the
            # lane's concurrency slot is released as soon as the client goes away.
            upstream_resp.abort()
            while True:
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    break
            try:
                await asyncio.wait_for(pump_task, timeout=5.0)
            except asyncio.TimeoutError:
                logger.debug("Upstream reader thread did not finish in time; abandoning it.")
            tracker.flush()

        return tracker.actual_tokens

    async def _write_sse_preamble(self, writer: asyncio.StreamWriter, provider: str) -> None:
        headers = (
            "HTTP/1.1 200 OK\r\n"
            "Content-Type: text/event-stream; charset=utf-8\r\n"
            "Cache-Control: no-cache\r\n"
            "X-Accel-Buffering: no\r\n"
            f"X-LLM-Pacer-Provider: {provider}\r\n"
            "Connection: close\r\n\r\n"
        )
        writer.write(headers.encode("latin-1"))
        await writer.drain()

    async def _write_sse_error_event(
        self, writer: asyncio.StreamWriter, wire_format: str, status: int, raw_body: bytes
    ) -> None:
        text = raw_body.decode("utf-8", errors="replace").strip()
        if not text:
            text = json.dumps({"error": {"message": f"Upstream HTTP {status}", "code": status}})
        if wire_format == "anthropic":
            payload = f"event: error\ndata: {text}\n\n"
        else:
            payload = f"data: {text}\n\n"
        writer.write(payload.encode("utf-8"))
        await writer.drain()

    async def _send_provider_error(
        self,
        writer: asyncio.StreamWriter,
        wire_format: str,
        status: int,
        message: str,
        sse_already_open: bool,
    ) -> None:
        if wire_format == "gemini":
            err_obj = {
                "error": {
                    "code": status,
                    "message": message,
                    "status": "RESOURCE_EXHAUSTED",
                }
            }
        elif wire_format == "anthropic":
            err_obj = {
                "type": "error",
                "error": {"type": "rate_limit_error", "message": message},
            }
        else:
            err_obj = {
                "error": {
                    "message": message,
                    "type": "rate_limit_error",
                    "code": "rate_limit_exceeded",
                }
            }

        raw = json.dumps(err_obj).encode("utf-8")
        if sse_already_open:
            await self._write_sse_error_event(writer, wire_format, status, raw)
        else:
            await self._write_raw_response(
                writer,
                status,
                "Too Many Requests",
                [("Content-Type", "application/json")],
                raw,
            )

    async def _write_raw_response(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        reason: str,
        headers: List[Tuple[str, str]],
        body: bytes,
    ) -> None:
        lines = [f"HTTP/1.1 {status} {reason}\r\n"]
        for k, v in headers:
            if k.lower() in ("content-length", "connection", "transfer-encoding"):
                continue
            lines.append(f"{k}: {v}\r\n")
        lines.append(f"Content-Length: {len(body)}\r\n")
        lines.append("Connection: close\r\n\r\n")
        writer.write("".join(lines).encode("latin-1") + body)
        await writer.drain()

    async def _send_abandoned_response(
        self,
        writer: asyncio.StreamWriter,
        profile: RequestProfile,
        sse_headers_committed: bool,
        reason: Exception,
    ) -> None:
        """Answer a request abandoned before dispatch, however far it got.

        If the queue heartbeat already put the SSE preamble on the wire, a second
        status line would corrupt the response, so only an SSE error event can follow.
        Best effort: a fully closed socket raises here, which is expected.
        """
        message = f"Client disconnected while queued: {reason}"
        payload = {"error": {"message": message, "type": "client_closed_request"}}
        try:
            if sse_headers_committed:
                await self._write_sse_error_event(
                    writer, profile.wire_format, 499, json.dumps(payload).encode("utf-8")
                )
            else:
                await self._send_json(writer, 499, payload)
        except Exception:
            pass

    async def _send_json(
        self, writer: asyncio.StreamWriter, status: int, payload: dict
    ) -> None:
        raw = json.dumps(payload, indent=2).encode("utf-8")
        reason = _EXTRA_REASON_PHRASES.get(status) or HTTP_REASON_PHRASES.get(status, "Unknown")
        await self._write_raw_response(
            writer, status, reason, [("Content-Type", "application/json")], raw
        )
