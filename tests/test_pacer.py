"""End-to-end and unit test suite for llm-pacer v0.2.0 (zero external dependencies)."""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import http.server
import io
import json
import logging
import os
import socket
import socketserver
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

from llm_pacer.cli import render_cli_snippet
from llm_pacer.config import PacerConfig, ProviderLimits
from llm_pacer.limiter import ProviderLane
from llm_pacer.credentials import ROTATING, SHARED, STATIC, classify_credential
from llm_pacer.providers import (
    StreamUsageTracker,
    detect_and_profile_request,
    join_upstream_path,
)
from llm_pacer.proxy import PacerProxyServer


def _fp(headers: dict, query: str = ""):
    """Fingerprint a static credential exactly as the classifier does."""
    return classify_credential(headers, query).fingerprint

# IsolatedAsyncioTestCase enables asyncio debug mode, which logs every slow callback.
# Keep CI output readable while still failing loudly on real errors.
logging.getLogger("asyncio").setLevel(logging.ERROR)


class _CaptureWriter:
    """Minimal StreamWriter stand-in that records what the proxy would send."""

    def __init__(self) -> None:
        self.data = b""
        self.closed = False

    def write(self, chunk: bytes) -> None:
        self.data += chunk

    async def drain(self) -> None:
        return None

    def is_closing(self) -> bool:
        return self.closed

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        return None


class _StubProfile:
    wire_format = "openai"


class _MockUpstreamHandler(http.server.BaseHTTPRequestHandler):
    """Simulates Gemini, Anthropic, OpenAI, Groq (/openai/v1), OpenRouter (/api/v1), and WebSockets."""

    fail_first_429_count = 0
    fail_first_statuses: list[int] = []
    recorded_paths: list[str] = []
    recorded_headers: list[dict[str, str]] = []
    force_status: int | None = None
    force_body: bytes = b""

    def log_message(self, format: str, *args) -> None:
        pass

    def do_GET(self) -> None:
        _MockUpstreamHandler.recorded_paths.append(self.path)
        if self.headers.get("Upgrade", "").lower() == "websocket":
            self.protocol_version = "HTTP/1.1"
            self.send_response(101, "Switching Protocols")
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.end_headers()
            self.wfile.flush()
            # Echo one frame line and close cleanly
            line = self.rfile.readline()
            if line:
                self.wfile.write(b"WS_ECHO:" + line)
                self.wfile.flush()
            return

        resp = json.dumps({"ok": True, "path": self.path}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(resp)))
        self.end_headers()
        self.wfile.write(resp)

    def do_POST(self) -> None:
        _MockUpstreamHandler.recorded_paths.append(self.path)
        length = int(self.headers.get("Content-Length", "0"))
        raw_body = self.rfile.read(length) if length else b""
        _MockUpstreamHandler.recorded_headers.append(
            {k.lower(): v for k, v in self.headers.items()}
        )

        if _MockUpstreamHandler.force_status is not None:
            status = _MockUpstreamHandler.force_status
            err = _MockUpstreamHandler.force_body or json.dumps(
                {"error": {"message": "forced upstream error", "code": status}}
            ).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            if status == 401:
                self.send_header("WWW-Authenticate", 'Bearer realm="test"')
            self.send_header("Content-Length", str(len(err)))
            self.end_headers()
            self.wfile.write(err)
            return

        if _MockUpstreamHandler.fail_first_statuses:
            status = _MockUpstreamHandler.fail_first_statuses.pop(0)
            err = json.dumps({"error": {"message": "service overloaded"}}).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("retry-after", "0.25")
            self.send_header("Content-Length", str(len(err)))
            self.end_headers()
            self.wfile.write(err)
            return

        if _MockUpstreamHandler.fail_first_429_count > 0:
            _MockUpstreamHandler.fail_first_429_count -= 1
            err = json.dumps(
                {
                    "error": {
                        "code": 429,
                        "message": "Resource has been exhausted",
                        "details": [{"retryDelay": "0.25s"}],
                    }
                }
            ).encode("utf-8")
            self.send_response(429)
            self.send_header("Content-Type", "application/json")
            self.send_header("x-ratelimit-reset-requests", "250ms")
            self.send_header("Content-Length", str(len(err)))
            self.end_headers()
            self.wfile.write(err)
            return

        # 0. Deliberately slow SSE streams: first chunk now, rest after a pause.
        # slow=1 proves frames are forwarded as they arrive instead of buffered;
        # slow=2 stays open long enough to prove shutdown cancels in-flight work.
        if "slow=2" in self.path:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(b'data: {"choices":[{"delta":{"content":"first-chunk"}}]}\n\n')
            self.wfile.flush()
            time.sleep(6.0)
            self.wfile.write(b'data: {"choices":[{"delta":{"content":"last-chunk"}}]}\n\n')
            self.wfile.flush()
            return

        if "slow=1" in self.path:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(b'data: {"choices":[{"delta":{"content":"first-chunk"}}]}\n\n')
            self.wfile.flush()
            time.sleep(1.5)
            self.wfile.write(
                b'data: {"choices":[{"delta":{"content":"last-chunk"}}],'
                b'"usage":{"total_tokens":7}}\n\n'
            )
            self.wfile.flush()
            return

        # 1. Gemini SSE stream
        if "streamGenerateContent" in self.path:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            events = [
                {"candidates": [{"content": {"parts": [{"text": "Hello "}]}}]},
                {
                    "candidates": [{"content": {"parts": [{"text": "Gemini!"}]}}],
                    "usageMetadata": {
                        "promptTokenCount": 12,
                        "candidatesTokenCount": 8,
                        "totalTokenCount": 20,
                    },
                },
            ]
            for ev in events:
                self.wfile.write(f"data: {json.dumps(ev)}\n\n".encode("utf-8"))
                self.wfile.flush()
                time.sleep(0.02)
            return

        # 2. Anthropic /v1/messages SSE stream or JSON
        if self.path == "/v1/messages":
            payload = json.loads(raw_body.decode("utf-8") or "{}")
            if payload.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                chunks = [
                    'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":25,"output_tokens":1}}}\n\n',
                    'event: content_block_delta\ndata: {"type":"content_block_delta","delta":{"text":"Hi Claude"}}\n\n',
                    'event: message_delta\ndata: {"type":"message_delta","usage":{"output_tokens":15}}\n\n',
                ]
                for ch in chunks:
                    self.wfile.write(ch.encode("utf-8"))
                    self.wfile.flush()
                return
            resp = json.dumps(
                {"id": "msg_1", "type": "message", "usage": {"input_tokens": 11, "output_tokens": 9}}
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)
            return

        # 3. Strict path validation for Groq (/openai/v1/chat/completions) & OpenRouter (/api/v1/chat/completions)
        if self.path.split("?")[0] in (
            "/v1/chat/completions",
            "/openai/v1/chat/completions",
            "/api/v1/chat/completions",
            "/v1beta/openai/chat/completions",
            "/v1/responses",
        ):
            resp = json.dumps(
                {
                    "id": "chatcmpl-123",
                    "seen_path": self.path,
                    "choices": [{"message": {"role": "assistant", "content": "Hi OpenAI"}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)
            return

        # Return 404 if a double-v1 path like /v1/v1/... or /openai/v1/v1/... leaked!
        self.send_response(404)
        err = json.dumps({"error": f"Unexpected path: {self.path}"}).encode("utf-8")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(err)))
        self.end_headers()
        self.wfile.write(err)


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address) -> None:
        # Clients are cancelled on purpose in the shutdown test; keep CI output clean.
        pass


class TestRoutingAndPathNormalization(unittest.TestCase):
    def test_detect_gemini_anthropic_openai(self) -> None:
        g_prof = detect_and_profile_request(
            "POST",
            "/v1beta/models/gemini-2.5-pro:streamGenerateContent?alt=sse",
            {"x-goog-api-key": "test"},
            b'{"contents":[{"parts":[{"text":"hi"}]}]}',
        )
        self.assertEqual(g_prof.provider, "gemini")
        self.assertEqual(g_prof.wire_format, "gemini")
        self.assertEqual(g_prof.model, "gemini-2.5-pro")
        self.assertTrue(g_prof.is_sse)

        a_prof = detect_and_profile_request(
            "POST",
            "/messages",  # Bare path auto-heals to /v1/messages!
            {"anthropic-version": "2023-06-01"},
            b'{"model":"claude-sonnet-4-5","stream":true,"max_tokens":256}',
        )
        self.assertEqual(a_prof.provider, "anthropic")
        self.assertEqual(a_prof.upstream_path_and_query, "/v1/messages")
        self.assertTrue(a_prof.is_sse)

        o_prof = detect_and_profile_request(
            "POST",
            "/v1/v1/chat/completions",  # Double /v1/v1 auto-heals!
            {"Authorization": "Bearer sk-test"},
            b'{"model":"gpt-5","stream":false}',
        )
        self.assertEqual(o_prof.provider, "openai")
        self.assertEqual(o_prof.upstream_path_and_query, "/v1/chat/completions")

    def test_algebraic_join_upstream_path(self) -> None:
        self.assertEqual(
            join_upstream_path("https://api.groq.com/openai/v1", "/v1/chat/completions"),
            "/openai/v1/chat/completions",
        )
        self.assertEqual(
            join_upstream_path("https://api.groq.com/openai/v1", "/chat/completions"),
            "/openai/v1/chat/completions",
        )
        self.assertEqual(
            join_upstream_path("https://openrouter.ai/api/v1", "/v1/v1/chat/completions"),
            "/api/v1/chat/completions",
        )
        self.assertEqual(
            join_upstream_path("https://open.bigmodel.cn/api/paas/v4", "/chat/completions"),
            "/api/paas/v4/chat/completions",
        )
        self.assertEqual(
            join_upstream_path("https://generativelanguage.googleapis.com/v1beta/openai", "/v1/chat/completions"),
            "/v1beta/openai/chat/completions",
        )

    def test_env_discovery_and_cli_templates(self) -> None:
        with patch.dict(
            os.environ,
            {
                "PACER_CUSTOMGW_UPSTREAM": "https://gw.example.com/v1",
                "PACER_CUSTOMGW_RPM": "42",
                "PACER_GROQ_RPM": "19",
            },
            clear=False,
        ):
            cfg = PacerConfig.default()
            self.assertIn("customgw", cfg.providers)
            self.assertEqual(cfg.providers["customgw"].rpm, 42)
            self.assertEqual(cfg.providers["groq"].rpm, 19)

        for cli_target in ("all", "opencode", "codex", "goose", "aichat", "mods"):
            rendered = render_cli_snippet(cli_target, 8787)
            self.assertIn("127.0.0.1:8787", rendered)

    def test_credential_fingerprint_forms(self) -> None:
        fp = _fp
        self.assertEqual(len(fp({"Authorization": "Bearer sk-a"}) or ""), 8)
        self.assertEqual(fp({"Authorization": "Bearer sk-a"}), fp({"authorization": "bearer sk-a"}))
        # The same key in a different header is the same credential.
        self.assertEqual(fp({"Authorization": "Bearer sk-a"}), fp({"X-Api-Key": "sk-a"}))
        self.assertNotEqual(fp({"Authorization": "Bearer sk-a"}), fp({"Authorization": "Bearer sk-b"}))
        # Authorization wins when several credentials are present.
        self.assertEqual(
            fp({"Authorization": "Bearer sk-a", "x-api-key": "sk-b"}),
            fp({"Authorization": "Bearer sk-a"}),
        )
        self.assertEqual(fp({}, "alt=sse&key=AIza-query"), fp({"x-goog-api-key": "AIza-query"}))
        # Short-lived session tokens stay on the shared provider lane.
        self.assertIsNone(fp({"Authorization": "Bearer ya29.google-oauth"}))
        self.assertIsNone(fp({"Authorization": "Bearer sk-ant-oat01-claude-oauth"}))
        self.assertIsNone(fp({"Authorization": "Bearer 1//0g-opaque-session"}))
        jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig"
        self.assertIsNone(fp({"Authorization": f"Bearer {jwt}"}))
        # Signed schemes change on every request and must never create a lane.
        self.assertIsNone(fp({"Authorization": "AWS4-HMAC-SHA256 Credential=x, Signature=y"}))
        self.assertIsNone(fp({"Authorization": 'OAuth oauth_consumer_key="x", oauth_signature="y"'}))
        # A JWT front door with an injected provider key still keys by the key.
        self.assertEqual(
            fp({"Authorization": f"Bearer {jwt}", "x-api-key": "sk-injected"}),
            fp({"x-api-key": "sk-injected"}),
        )
        self.assertEqual(len(fp({"Authorization": "Basic dXNlcjpwYXNz"}) or ""), 8)
        self.assertIsNone(fp({}))
        self.assertNotIn("sk-a", fp({"Authorization": "Bearer sk-a"}) or "")

    def test_classifier_distinguishes_static_and_rotating_credentials(self) -> None:
        jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig"
        static = classify_credential({"Authorization": f"Bearer {jwt}", "x-api-key": "sk-provider"})
        self.assertEqual(static.kind, STATIC)
        self.assertEqual(static.fingerprint, _fp({"x-api-key": "sk-provider"}))
        signed = classify_credential(
            {"Authorization": "AWS4-HMAC-SHA256 Credential=x, Signature=y"}
        )
        self.assertEqual(signed.kind, ROTATING)
        self.assertIsNone(signed.fingerprint)
        self.assertEqual(classify_credential({}).kind, "none")

    def test_explicit_credential_override(self) -> None:
        opaque = {"Authorization": "Bearer 1//0g-opaque-session"}
        self.assertEqual(classify_credential(opaque).kind, ROTATING)
        forced = classify_credential({**opaque, "X-Pacer-Credential": "shared"})
        self.assertEqual(forced.kind, ROTATING)

        masked = {
            "Authorization": "Bearer gw-static",
            "x-api-key": "sk-provider",
            "X-Pacer-Credential": "x-api-key",
        }
        chosen = classify_credential(masked)
        self.assertEqual(chosen.kind, STATIC)
        self.assertEqual(chosen.fingerprint, _fp({"x-api-key": "sk-provider"}))
        self.assertEqual(
            classify_credential({**masked, "X-Pacer-Credential": "none"}).kind, "none"
        )
        # A named source that is absent must not fall back to another credential.
        self.assertEqual(
            classify_credential(
                {"Authorization": "Bearer sk-static", "X-Pacer-Credential": "x-api-key"}
            ).kind,
            "none",
        )

    def test_lane_by_key_config_sources(self) -> None:
        with patch.dict(
            os.environ,
            {
                "PACER_LANE_BY_KEY": "0",
                "PACER_MAX_KEY_LANES": "7",
                "PACER_SHARED_TOKEN_PREFIXES": "opaque-, AQ.",
            },
            clear=False,
        ):
            cfg = PacerConfig.default()
            self.assertFalse(cfg.lane_by_key)
            self.assertEqual(cfg.max_key_lanes, 7)
            self.assertEqual(cfg.shared_token_prefixes, ["opaque-", "AQ."])

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "pacer.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"lane_by_key": "false"}, handle)
            self.assertFalse(PacerConfig.from_file(path).lane_by_key)
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(
                    {
                        "max_key_lanes": 9,
                        "shared_token_prefixes": ["sess_"],
                    },
                    handle,
                )
            cfg = PacerConfig.from_file(path)
            self.assertEqual(cfg.max_key_lanes, 9)
            self.assertEqual(cfg.shared_token_prefixes, ["sess_"])

    def test_stream_usage_tracker(self) -> None:
        tracker = StreamUsageTracker("anthropic")
        tracker.feed(b'data: {"type":"message_start","message":{"usage":{"input_tokens":30,"output_tokens":2}}}\n\n')
        tracker.feed(b'data: {"type":"message_delta","usage":{"output_tokens":18}}\n\n')
        self.assertEqual(tracker.actual_tokens, 48)


class TestLimiterAndProxyV02(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        _MockUpstreamHandler.fail_first_429_count = 0
        _MockUpstreamHandler.fail_first_statuses = []
        _MockUpstreamHandler.recorded_paths.clear()
        _MockUpstreamHandler.recorded_headers.clear()
        _MockUpstreamHandler.force_status = None
        _MockUpstreamHandler.force_body = b""
        self.upstream = _ThreadedHTTPServer(("127.0.0.1", 0), _MockUpstreamHandler)
        self.upstream_port = self.upstream.server_address[1]
        self.upstream_thread = threading.Thread(target=self.upstream.serve_forever, daemon=True)
        self.upstream_thread.start()

        base_url = f"http://127.0.0.1:{self.upstream_port}"
        self.cfg = PacerConfig(
            host="127.0.0.1",
            port=0,
            max_queue_size=16,
            max_queue_wait_sec=10.0,
            heartbeat_interval_sec=0.10,
            max_upstream_retries=2,
            base_backoff_sec=0.2,
            providers={
                "gemini": ProviderLimits(upstream_base_url=base_url, rpm=10, tpm=50_000, rpd=500, concurrency=1),
                "anthropic": ProviderLimits(upstream_base_url=base_url, rpm=10, tpm=50_000, rpd=500, concurrency=2),
                "openai": ProviderLimits(upstream_base_url=base_url, rpm=10, tpm=50_000, rpd=500, concurrency=2),
                "groq": ProviderLimits(
                    upstream_base_url=f"{base_url}/openai/v1", rpm=10, tpm=50_000, rpd=500, concurrency=2
                ),
                "openrouter": ProviderLimits(
                    upstream_base_url=f"{base_url}/api/v1", rpm=10, tpm=50_000, rpd=500, concurrency=2
                ),
            },
        )
        self.proxy = PacerProxyServer(self.cfg)
        await self.proxy.start()
        self.proxy_url = f"http://127.0.0.1:{self.proxy.bound_port}"

    async def asyncTearDown(self) -> None:
        await self.proxy.close()
        self.upstream.shutdown()
        self.upstream.server_close()

    async def test_strict_fifo_order(self) -> None:
        fake_now = [1000.0]
        lane = ProviderLane(
            "gemini",
            ProviderLimits(upstream_base_url="http://localhost", rpm=2, tpm=1000, rpd=100, concurrency=1, safety_margin=1.0),
            max_queue_size=10,
            clock=lambda: fake_now[0],
        )
        admitted_order: list[int] = []

        async def worker(idx: int) -> None:
            lease = await lane.acquire(estimated_tokens=300)
            admitted_order.append(idx)
            await asyncio.sleep(0.01)
            await lane.release(lease, actual_tokens=50)

        t1 = asyncio.create_task(worker(1))
        await asyncio.sleep(0.005)
        t2 = asyncio.create_task(worker(2))
        await asyncio.sleep(0.005)
        t3 = asyncio.create_task(worker(3))

        await asyncio.gather(t1, t2)
        self.assertEqual(admitted_order, [1, 2])
        self.assertFalse(t3.done())

        fake_now[0] += 61.0
        lane._wakeup.set()
        await t3
        self.assertEqual(admitted_order, [1, 2, 3])
        await lane.shutdown()

    async def test_multi_provider_named_lanes_and_path_healing(self) -> None:
        def post_json(path: str, payload: dict) -> dict:
            req = urllib.request.Request(
                f"{self.proxy_url}{path}",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "Authorization": "Bearer sk-test"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                return json.loads(resp.read().decode("utf-8"))

        # 1. Groq with sloppy double /v1/v1 -> heals & deduplicates against /openai/v1!
        r_groq = await asyncio.to_thread(post_json, "/groq/v1/v1/chat/completions", {"model": "llama-3.3-70b"})
        self.assertEqual(r_groq["seen_path"], "/openai/v1/chat/completions")

        # 2. OpenRouter with bare /chat/completions -> joins cleanly onto /api/v1!
        r_or = await asyncio.to_thread(post_json, "/openrouter/chat/completions", {"model": "deepseek/deepseek-r1"})
        self.assertEqual(r_or["seen_path"], "/api/v1/chat/completions")

        # Verify independent lane token accounting
        self.assertEqual(self.proxy.lanes["groq"].snapshot()["tpm_used"], 15)
        self.assertEqual(self.proxy.lanes["openrouter"].snapshot()["tpm_used"], 15)
        self.assertEqual(self.proxy.lanes["openai"].snapshot()["tpm_used"], 0)

    async def test_dynamic_url_in_path_and_ssrf_block(self) -> None:
        # Dynamic URL-in-path using an unconfigured port/host alias via X-Pacer-Lane
        dyn_target = (
            f"{self.proxy_url}/http://127.0.0.1:{self.upstream_port}/chat/completions"
        )

        def call_dyn() -> dict:
            req = urllib.request.Request(
                dyn_target,
                data=b'{"model":"custom-indie-model"}',
                headers={
                    "Content-Type": "application/json",
                    "X-Pacer-Lane": "dynamic:custom-indie",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                return json.loads(resp.read().decode("utf-8"))

        res = await asyncio.to_thread(call_dyn)
        self.assertEqual(res["seen_path"], "/v1/chat/completions")
        self.assertIn("dynamic:custom-indie", self.proxy.lanes)
        self.assertEqual(self.proxy.lanes["dynamic:custom-indie"].snapshot()["tpm_used"], 15)

        # Verify SSRF guard blocks cloud metadata IP 169.254.169.254
        def call_ssrf() -> int:
            req = urllib.request.Request(
                f"{self.proxy_url}/http://169.254.169.254/latest/meta-data/",
                method="GET",
            )
            try:
                urllib.request.urlopen(req, timeout=3.0)
                return 200
            except urllib.error.HTTPError as e:
                return e.code

        code = await asyncio.to_thread(call_ssrf)
        self.assertEqual(code, 403)

    async def test_websocket_upgrade_and_connect_tunnel(self) -> None:
        # 1. WebSocket 101 Switching Protocols upgrade + bidirectional frame relay
        def run_ws_handshake() -> bytes:
            with socket.create_connection(("127.0.0.1", self.proxy.bound_port), timeout=5.0) as sock:
                handshake = (
                    "GET /v1/realtime?model=gpt-realtime HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{self.proxy.bound_port}\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                    "Sec-WebSocket-Version: 13\r\n\r\n"
                )
                sock.sendall(handshake.encode("latin-1"))
                buf = b""
                while b"\r\n\r\n" not in buf:
                    buf += sock.recv(1024)
                sock.sendall(b"ping-realtime\n")
                echo = sock.recv(1024)
                return buf + echo

        ws_raw = await asyncio.to_thread(run_ws_handshake)
        self.assertIn(b"101 Switching Protocols", ws_raw)
        self.assertIn(b"WS_ECHO:ping-realtime", ws_raw)

        # 2. HTTPS_PROXY HTTP CONNECT tunnel
        def run_connect_tunnel() -> dict:
            conn = http.client.HTTPConnection("127.0.0.1", self.proxy.bound_port, timeout=5.0)
            conn.set_tunnel("127.0.0.1", self.upstream_port)
            conn.request("GET", "/v1/tunnel-check")
            resp = conn.getresponse()
            data = json.loads(resp.read().decode("utf-8"))
            conn.close()
            return data

        tun_res = await asyncio.to_thread(run_connect_tunnel)
        self.assertTrue(tun_res["ok"])
        self.assertEqual(tun_res["path"], "/v1/tunnel-check")

    async def test_sse_heartbeat_and_429_retry(self) -> None:
        gemini_lane = self.proxy.lanes["gemini"]
        blocker = await gemini_lane.acquire(estimated_tokens=10)

        async def release_soon() -> None:
            await asyncio.sleep(0.25)
            await gemini_lane.release(blocker, actual_tokens=10)

        rel_task = asyncio.create_task(release_soon())

        def do_stream() -> str:
            req = urllib.request.Request(
                f"{self.proxy_url}/v1beta/models/gemini-2.5-flash:streamGenerateContent?alt=sse",
                data=b'{"contents":[{"parts":[{"text":"hello"}]}]}',
                headers={"Content-Type": "application/json", "x-goog-api-key": "dummy"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                return resp.read().decode("utf-8")

        raw_sse = await asyncio.to_thread(do_stream)
        await rel_task
        self.assertIn(": llm-pacer-queue-heartbeat", raw_sse)
        self.assertIn("Gemini!", raw_sse)
        self.assertEqual(gemini_lane.snapshot()["tpm_used"], 30)

        # Verify transient 429 retry with Go-style x-ratelimit-reset-requests header
        _MockUpstreamHandler.fail_first_429_count = 1

        def do_openai_429() -> dict:
            req = urllib.request.Request(
                f"{self.proxy_url}/chat/completions",  # bare path also heals here!
                data=b'{"model":"gpt-5"}',
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                return json.loads(resp.read().decode("utf-8"))

        res_429 = await asyncio.to_thread(do_openai_429)
        self.assertEqual(res_429["choices"][0]["message"]["content"], "Hi OpenAI")
        self.assertEqual(self.proxy.lanes["openai"].snapshot()["stats"]["upstream_429s"], 1)

    async def test_upstream_503_cools_the_lane_and_retries(self) -> None:
        _MockUpstreamHandler.fail_first_statuses = [503]

        def post() -> dict:
            req = urllib.request.Request(
                f"{self.proxy_url}/chat/completions",
                data=b'{"model":"gpt-5"}',
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                return json.loads(resp.read().decode("utf-8"))

        res = await asyncio.to_thread(post)
        self.assertEqual(res["choices"][0]["message"]["content"], "Hi OpenAI")
        snapshot = self.proxy.lanes["openai"].snapshot()
        self.assertEqual(snapshot["stats"]["upstream_429s"], 1)
        self.assertEqual(snapshot["stats"]["admitted"], 2)

    async def test_abandoned_queued_request_never_reaches_upstream(self) -> None:
        lane = self.proxy.lanes["openai"]
        blockers = [
            await lane.acquire(estimated_tokens=10)
            for _ in range(lane.limits.concurrency)
        ]

        def send_request() -> socket.socket:
            sock = socket.create_connection(("127.0.0.1", self.proxy.bound_port), timeout=5.0)
            body = b'{"model":"gpt-5"}'
            sock.sendall(
                b"POST /chat/completions HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Content-Type: application/json\r\n"
                + f"Content-Length: {len(body)}\r\n".encode("latin-1")
                + b"Connection: close\r\n\r\n"
                + body
            )
            return sock

        sock = await asyncio.to_thread(send_request)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and lane.snapshot()["queued"] == 0:
            await asyncio.sleep(0.02)
        self.assertEqual(lane.snapshot()["queued"], 1)

        sock.close()  # the client hangs up while still queued
        await asyncio.sleep(0.2)
        for blocker in blockers:  # the slot opens...
            await lane.release(blocker)
        await asyncio.sleep(0.6)  # ...and must not dispatch the abandoned request

        self.assertEqual(
            _MockUpstreamHandler.recorded_paths,
            [],
            "an abandoned queued request must not spend upstream quota",
        )
        self.assertEqual(lane.snapshot()["in_flight"], 0)

    async def test_abandoned_request_never_writes_a_second_status_line(self) -> None:
        profile = _StubProfile()
        reason = RuntimeError("gone")

        fresh = _CaptureWriter()
        await self.proxy._send_abandoned_response(fresh, profile, False, reason)
        self.assertTrue(fresh.data.startswith(b"HTTP/1.1 499"), fresh.data[:80])
        self.assertFalse(fresh.closed, "the handler owns the close, not this helper")

        # The queue heartbeat already committed a 200 preamble: only an SSE event may follow.
        streaming = _CaptureWriter()
        await self.proxy._send_abandoned_response(streaming, profile, True, reason)
        self.assertNotIn(b"HTTP/1.1", streaming.data)
        self.assertTrue(streaming.data.startswith(b"data: "), streaming.data[:80])

    async def test_failed_heartbeat_does_not_wedge_the_lane(self) -> None:
        lane = ProviderLane(
            name="heartbeat",
            limits=ProviderLimits(
                upstream_base_url="http://127.0.0.1:1",
                rpm=60,
                tpm=100000,
                rpd=1000,
                concurrency=1,
            ),
            max_queue_size=4,
            max_queue_wait_sec=10.0,
            heartbeat_interval_sec=0.05,
        )
        self.addAsyncCleanup(lane.shutdown)
        blocker = await lane.acquire(estimated_tokens=10)

        async def dead_heartbeat() -> None:
            raise ConnectionResetError("client socket died")

        with self.assertRaises(ConnectionResetError):
            await lane.acquire(estimated_tokens=10, on_heartbeat=dead_heartbeat)

        await lane.release(blocker)
        await asyncio.sleep(0.2)
        self.assertEqual(lane.snapshot()["queued"], 0)
        self.assertEqual(lane.snapshot()["in_flight"], 0)
        # A wedged lane would never admit again: this times out if the waiter leak returns.
        lease = await asyncio.wait_for(lane.acquire(estimated_tokens=10), timeout=3.0)
        await lane.release(lease)

    async def test_half_closed_client_gets_a_499_while_queued(self) -> None:
        lane = self.proxy.lanes["openai"]
        blockers = [
            await lane.acquire(estimated_tokens=10)
            for _ in range(lane.limits.concurrency)
        ]

        def send_then_half_close() -> socket.socket:
            sock = socket.create_connection(("127.0.0.1", self.proxy.bound_port), timeout=5.0)
            body = b'{"model":"gpt-5"}'
            sock.sendall(
                b"POST /chat/completions HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Content-Type: application/json\r\n"
                + f"Content-Length: {len(body)}\r\n".encode("latin-1")
                + b"Connection: close\r\n\r\n"
                + body
            )
            sock.shutdown(socket.SHUT_WR)
            return sock

        sock = await asyncio.to_thread(send_then_half_close)
        await asyncio.sleep(0.3)
        for blocker in blockers:
            await lane.release(blocker)
        data = await asyncio.to_thread(sock.recv, 512)
        sock.close()

        self.assertTrue(data.startswith(b"HTTP/1.1 499"), data[:120])
        self.assertEqual(_MockUpstreamHandler.recorded_paths, [])

    async def test_bad_content_length_is_rejected(self) -> None:
        def post(headers: bytes) -> int:
            with socket.create_connection(("127.0.0.1", self.proxy.bound_port), timeout=5.0) as sock:
                sock.sendall(headers)
                return int(sock.recv(64).split(b" ")[1])

        for value, expected in ((b"banana", 400), (b"-5", 400), (b"-1099511627776", 400), (b"1099511627776", 413)):
            raw = (
                b"POST /chat/completions HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Content-Type: application/json\r\n"
                b"Content-Length: " + value + b"\r\n\r\n"
            )
            code = await asyncio.to_thread(post, raw)
            self.assertEqual(code, expected, value)

    async def test_malformed_request_framing_returns_400(self) -> None:
        def send_bad_request() -> int:
            with socket.create_connection(("127.0.0.1", self.proxy.bound_port), timeout=5.0) as sock:
                sock.sendall(
                    b"POST /chat/completions HTTP/1.1\r\n"
                    b"Host: 127.0.0.1\r\n"
                    b"Content-Type: application/json\r\n"
                    b"Content-Length: banana\r\n\r\n"
                )
                return int(sock.recv(64).split(b" ")[1])

        code = await asyncio.to_thread(send_bad_request)
        self.assertEqual(code, 400)

    async def test_health_and_status_endpoints(self) -> None:
        def get_json(path: str) -> dict:
            with urllib.request.urlopen(f"{self.proxy_url}{path}", timeout=5.0) as resp:
                return json.loads(resp.read().decode("utf-8"))

        health = await asyncio.to_thread(get_json, "/_pacer/health")
        self.assertEqual(health["status"], "ok")

        status = await asyncio.to_thread(get_json, "/_pacer/status")
        self.assertIn("gemini", status["lanes"])
        self.assertIn("rpm_used", status["lanes"]["gemini"])
        self.assertIn("upstream_base_url", status["lanes"]["gemini"])

    async def test_connect_tunnel_blocks_cloud_metadata_ip(self) -> None:
        def connect_metadata() -> bytes:
            with socket.create_connection(("127.0.0.1", self.proxy.bound_port), timeout=5.0) as sock:
                sock.sendall(
                    b"CONNECT 169.254.169.254:80 HTTP/1.1\r\n"
                    b"Host: 169.254.169.254:80\r\n\r\n"
                )
                return sock.recv(4096)

        raw = await asyncio.to_thread(connect_metadata)
        self.assertIn(b"403", raw.split(b"\r\n", 1)[0])


class TestStreamingAndDisconnect(unittest.IsolatedAsyncioTestCase):
    """The product's central promise: frames reach the CLI as the provider emits them."""

    async def asyncSetUp(self) -> None:
        _MockUpstreamHandler.fail_first_429_count = 0
        _MockUpstreamHandler.fail_first_statuses = []
        _MockUpstreamHandler.recorded_paths.clear()
        _MockUpstreamHandler.recorded_headers.clear()
        _MockUpstreamHandler.force_status = None
        _MockUpstreamHandler.force_body = b""
        self.upstream = _ThreadedHTTPServer(("127.0.0.1", 0), _MockUpstreamHandler)
        self.upstream_port = self.upstream.server_address[1]
        threading.Thread(target=self.upstream.serve_forever, daemon=True).start()
        base_url = f"http://127.0.0.1:{self.upstream_port}"
        self.cfg = PacerConfig(
            host="127.0.0.1",
            port=0,
            providers={
                "openai": ProviderLimits(
                    upstream_base_url=base_url, rpm=60, tpm=500_000, rpd=500, concurrency=1
                ),
                "gemini": ProviderLimits(
                    upstream_base_url=base_url, rpm=60, tpm=500_000, rpd=500, concurrency=1
                ),
            },
        )
        self.proxy = PacerProxyServer(self.cfg)
        await self.proxy.start()
        self.proxy_url = f"http://127.0.0.1:{self.proxy.bound_port}"

    async def asyncTearDown(self) -> None:
        await self.proxy.close()
        self.upstream.shutdown()
        self.upstream.server_close()

    async def test_first_chunk_reaches_client_before_upstream_finishes(self) -> None:
        def stream() -> tuple[float, bytes, bytes]:
            req = urllib.request.Request(
                f"{self.proxy_url}/chat/completions?slow=1",
                data=b'{"model":"gpt-5","stream":true}',
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            started = time.monotonic()
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                first = resp.readline()
                elapsed = time.monotonic() - started
                rest = resp.read()
            return elapsed, first, rest

        elapsed, first, rest = await asyncio.to_thread(stream)
        self.assertIn(b"first-chunk", first)
        self.assertIn(b"last-chunk", rest)
        self.assertLess(
            elapsed,
            0.8,
            "first SSE chunk must reach the client immediately, not after the stream ends",
        )

    async def test_client_disconnect_releases_the_lane_promptly(self) -> None:
        lane = self.proxy.lanes["openai"]

        def start_and_abandon() -> bytes:
            with socket.create_connection(("127.0.0.1", self.proxy.bound_port), timeout=5.0) as sock:
                body = b'{"model":"gpt-5","stream":true}'
                sock.sendall(
                    b"POST /chat/completions?slow=1 HTTP/1.1\r\n"
                    b"Host: 127.0.0.1\r\n"
                    b"Content-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\n".encode("latin-1")
                    + b"Connection: close\r\n\r\n"
                    + body
                )
                buf = b""
                while b"first-chunk" not in buf:
                    chunk = sock.recv(1024)
                    if not chunk:
                        break
                    buf += chunk
                return buf

        raw = await asyncio.to_thread(start_and_abandon)
        self.assertIn(b"first-chunk", raw)

        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline and lane.snapshot()["in_flight"] > 0:
            await asyncio.sleep(0.05)
        self.assertEqual(
            lane.snapshot()["in_flight"],
            0,
            "the concurrency slot must be released once the client disconnects",
        )

    async def test_close_interrupts_an_in_flight_stream(self) -> None:
        def open_stream() -> socket.socket:
            sock = socket.create_connection(("127.0.0.1", self.proxy.bound_port), timeout=10.0)
            body = b'{"model":"gpt-5","stream":true}'
            sock.sendall(
                b"POST /chat/completions?slow=2 HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Content-Type: application/json\r\n"
                + f"Content-Length: {len(body)}\r\n".encode("latin-1")
                + b"Connection: close\r\n\r\n"
                + body
            )
            buf = b""
            while b"first-chunk" not in buf:
                chunk = sock.recv(1024)
                if not chunk:
                    break
                buf += chunk
            self.assertIn(b"first-chunk", buf)
            return sock

        sock = await asyncio.to_thread(open_stream)
        started = time.monotonic()
        await asyncio.wait_for(self.proxy.close(), timeout=5.0)
        elapsed = time.monotonic() - started
        sock.close()
        self.assertLess(
            elapsed,
            2.5,
            "shutdown must cancel in-flight streams instead of waiting for the upstream",
        )

    async def test_gemini_openai_compat_path_uses_the_gemini_lane(self) -> None:
        def post() -> dict:
            req = urllib.request.Request(
                f"{self.proxy_url}/v1beta/openai/chat/completions",
                data=b'{"model":"gemini-2.5-flash"}',
                headers={"Content-Type": "application/json", "Authorization": "Bearer test"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                return json.loads(resp.read().decode("utf-8"))

        res = await asyncio.to_thread(post)
        self.assertEqual(res["seen_path"], "/v1beta/openai/chat/completions")
        self.assertEqual(self.proxy.lanes["gemini"].snapshot()["tpm_used"], 15)
        self.assertEqual(self.proxy.lanes["openai"].snapshot()["tpm_used"], 0)


class TestLaneResolution(unittest.IsolatedAsyncioTestCase):
    async def test_openai_fallback_lane_is_created_on_demand(self) -> None:
        cfg = PacerConfig(
            host="127.0.0.1",
            port=0,
            providers={
                "my-vllm": ProviderLimits(upstream_base_url="http://127.0.0.1:8000/v1"),
            },
        )
        proxy = PacerProxyServer(cfg)
        await proxy.start()
        try:
            profile = detect_and_profile_request(
                "POST",
                "/v1/chat/completions",
                {"Authorization": "Bearer sk-test"},
                b'{"model":"gpt-5"}',
            )
            lane, limits = await proxy._resolve_lane_and_limits(profile)
            self.assertEqual(lane.name, "openai")
            self.assertEqual(limits.upstream_base_url, "https://api.openai.com")
        finally:
            await proxy.close()


class TestKeyAwareLanes(unittest.IsolatedAsyncioTestCase):
    """A key manager may rotate several static keys; each one owns its own quota."""

    async def asyncSetUp(self) -> None:
        _MockUpstreamHandler.fail_first_429_count = 0
        _MockUpstreamHandler.fail_first_statuses = []
        _MockUpstreamHandler.recorded_paths.clear()
        _MockUpstreamHandler.recorded_headers.clear()
        _MockUpstreamHandler.force_status = None
        _MockUpstreamHandler.force_body = b""
        self.upstream = _ThreadedHTTPServer(("127.0.0.1", 0), _MockUpstreamHandler)
        self.upstream_port = self.upstream.server_address[1]
        threading.Thread(target=self.upstream.serve_forever, daemon=True).start()
        base_url = f"http://127.0.0.1:{self.upstream_port}"
        self.cfg = PacerConfig(
            host="127.0.0.1",
            port=0,
            max_queue_wait_sec=10.0,
            providers={
                "openai": ProviderLimits(
                    upstream_base_url=base_url, rpm=100, tpm=500_000, rpd=5_000, concurrency=1
                ),
                "gemini": ProviderLimits(
                    upstream_base_url=base_url,
                    rpm=100,
                    tpm=500_000,
                    rpd=5_000,
                    concurrency=1,
                    wire_format="gemini",
                ),
            },
        )
        self.proxy = PacerProxyServer(self.cfg)
        await self.proxy.start()
        self.proxy_url = f"http://127.0.0.1:{self.proxy.bound_port}"

    async def asyncTearDown(self) -> None:
        await self.proxy.close()
        self.upstream.shutdown()
        self.upstream.server_close()

    def _profile(self, key: str, path: str = "/v1/chat/completions") -> object:
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        return detect_and_profile_request("POST", path, headers, b'{"model":"gpt-4o"}')

    def _post_headers(self, headers: dict) -> dict:
        req = urllib.request.Request(
            f"{self.proxy_url}/chat/completions",
            data=b'{"model":"gpt-5"}',
            headers={"Content-Type": "application/json", **headers},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _post(self, key_header: str, key: str, query: str = "") -> dict:
        req = urllib.request.Request(
            f"{self.proxy_url}/chat/completions{query}",
            data=b'{"model":"gpt-5"}',
            headers={"Content-Type": "application/json", key_header: key},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return json.loads(resp.read().decode("utf-8"))

    async def test_second_key_gets_its_own_slot(self) -> None:
        alpha_fp = _fp({"Authorization": "Bearer sk-alpha"})
        beta_fp = _fp({"Authorization": "Bearer sk-beta"})
        alpha_elapsed: list[float] = []

        def run_alpha() -> None:
            req = urllib.request.Request(
                f"{self.proxy_url}/chat/completions?slow=1",
                data=b'{"model":"gpt-5","stream":true}',
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer sk-alpha",
                },
                method="POST",
            )
            started = time.monotonic()
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                resp.read()
            alpha_elapsed.append(time.monotonic() - started)

        alpha_task = asyncio.create_task(asyncio.to_thread(run_alpha))
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if self.proxy.lanes["openai"].snapshot()["in_flight"] == 1:
                break
            await asyncio.sleep(0.02)
        self.assertEqual(self.proxy.lanes["openai"].snapshot()["in_flight"], 1)

        beta_started = time.monotonic()
        beta = await asyncio.to_thread(self._post, "x-api-key", "sk-beta")
        beta_elapsed = time.monotonic() - beta_started
        await alpha_task

        self.assertEqual(beta["choices"][0]["message"]["content"], "Hi OpenAI")
        self.assertLess(
            beta_elapsed,
            1.2,
            "a second key must not wait behind the first key's in-flight request",
        )
        self.assertGreater(alpha_elapsed[0], 1.0)
        self.assertEqual(self.proxy.lanes["openai"].credential, alpha_fp)
        self.assertIn(f"openai#{beta_fp}", self.proxy.lanes)
        self.assertEqual(self.proxy.lanes[f"openai#{beta_fp}"].credential, beta_fp)
        self.assertEqual(self.proxy.lanes[f"openai#{beta_fp}"].snapshot()["tpm_used"], 15)

    async def test_429_cooldown_does_not_cross_keys(self) -> None:
        alpha_lane, _ = await self.proxy._resolve_lane_and_limits(self._profile("sk-alpha"))
        beta_lane, _ = await self.proxy._resolve_lane_and_limits(self._profile("sk-beta"))
        self.assertIsNot(alpha_lane, beta_lane)

        await alpha_lane.report_upstream_429(30.0)
        self.assertGreater(alpha_lane.snapshot()["cooldown_remaining_sec"], 25)
        self.assertEqual(beta_lane.snapshot()["cooldown_remaining_sec"], 0)

        started = time.monotonic()
        payload = await asyncio.to_thread(self._post, "x-api-key", "sk-beta")
        self.assertEqual(payload["choices"][0]["message"]["content"], "Hi OpenAI")
        self.assertLess(time.monotonic() - started, 1.0)

    async def test_keys_and_query_keys_are_forwarded_verbatim(self) -> None:
        await asyncio.to_thread(self._post, "Authorization", "Bearer sk-live-alpha")
        self.assertEqual(
            _MockUpstreamHandler.recorded_headers[-1].get("authorization"),
            "Bearer sk-live-alpha",
        )

        await asyncio.to_thread(self._post, "x-api-key", "sk-live-beta")
        self.assertEqual(
            _MockUpstreamHandler.recorded_headers[-1].get("x-api-key"), "sk-live-beta"
        )

        def stream_gemini(key: str) -> None:
            req = urllib.request.Request(
                f"{self.proxy_url}/v1beta/models/gemini-2.5-flash:streamGenerateContent"
                f"?alt=sse&key={key}",
                data=b'{"contents":[{"parts":[{"text":"hi"}]}]}',
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                resp.read()

        await asyncio.to_thread(stream_gemini, "AIza-alpha")
        await asyncio.to_thread(stream_gemini, "AIza-beta")
        self.assertEqual(
            self.proxy.lanes["gemini"].credential,
            _fp({}, "alt=sse&key=AIza-alpha"),
        )
        self.assertIn(
            f"gemini#{_fp({}, 'alt=sse&key=AIza-beta')}", self.proxy.lanes
        )
        self.assertTrue(
            any("key=AIza-beta" in path for path in _MockUpstreamHandler.recorded_paths)
        )

        status = await asyncio.to_thread(self._get_status)
        self.assertNotIn("AIza-beta", status)
        self.assertNotIn("sk-live-beta", status)

    def _get_status(self) -> str:
        with urllib.request.urlopen(f"{self.proxy_url}/_pacer/status", timeout=5.0) as resp:
            return resp.read().decode("utf-8")

    async def test_keyed_lanes_work_for_a_custom_gateway(self) -> None:
        def call(key: str) -> dict:
            req = urllib.request.Request(
                f"{self.proxy_url}/v1/chat/completions",
                data=b'{"model":"gpt-5"}',
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {key}",
                    "X-Pacer-Upstream": f"http://127.0.0.1:{self.upstream_port}/v1",
                    "X-Pacer-Lane": "keyring",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                return json.loads(resp.read().decode("utf-8"))

        await asyncio.to_thread(call, "gw-alpha")
        await asyncio.to_thread(call, "gw-beta")
        alpha_fp = _fp({"Authorization": "Bearer gw-alpha"})
        beta_fp = _fp({"Authorization": "Bearer gw-beta"})
        self.assertIn("keyring", self.proxy.lanes)
        self.assertEqual(self.proxy.lanes["keyring"].credential, alpha_fp)
        self.assertIn(f"keyring#{beta_fp}", self.proxy.lanes)
        self.assertEqual(_MockUpstreamHandler.recorded_headers[-1].get("authorization"), "Bearer gw-beta")

    async def test_configured_shared_prefix_prevents_lane_churn(self) -> None:
        self.proxy.config.shared_token_prefixes = ["opaque-"]
        for token in ("opaque-one", "opaque-two", "opaque-three"):
            payload = await asyncio.to_thread(
                self._post_headers, {"Authorization": f"Bearer {token}"}
            )
            self.assertIn("choices", payload)
        self.assertEqual(self.proxy.lanes["openai"].credential, SHARED)
        self.assertFalse([name for name in self.proxy.lanes if "#" in name])

    async def test_rotating_oauth_tokens_share_the_provider_lane(self) -> None:
        lanes = []
        for token in (
            "ya29.first",
            "ya29.second",
            "sk-ant-oat01-token",
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig",
        ):
            lane, _ = await self.proxy._resolve_lane_and_limits(self._profile(token))
            lanes.append(lane)
        self.assertTrue(all(lane is lanes[0] for lane in lanes))
        self.assertEqual(lanes[0].name, "openai")
        self.assertEqual(lanes[0].credential, SHARED)

    async def test_keyless_request_stays_on_the_provider_lane(self) -> None:
        lane, _ = await self.proxy._resolve_lane_and_limits(self._profile(""))
        self.assertEqual(lane.name, "openai")
        self.assertEqual(lane.credential, SHARED)

    async def test_signed_auth_does_not_churn_lanes(self) -> None:
        def call(signature: str) -> dict:
            return self._post_headers(
                {
                    "Authorization": "AWS4-HMAC-SHA256 Credential=AKIA/20261205, "
                    f"Signature={signature}"
                }
            )

        await asyncio.to_thread(call, "first")
        await asyncio.to_thread(call, "second")
        self.assertEqual(self.proxy.lanes["openai"].credential, SHARED)
        self.assertFalse([name for name in self.proxy.lanes if "#" in name])
        self.assertIn("choices", await asyncio.to_thread(call, "third"))

        # The override is internal: it must never reach the upstream.
        await asyncio.to_thread(
            self._post_headers,
            {
                "Authorization": "Bearer 1//0g-opaque-session",
                "X-Pacer-Credential": "shared",
            },
        )
        self.assertNotIn("x-pacer-credential", _MockUpstreamHandler.recorded_headers[-1])

    async def test_oauth_after_a_static_key_gets_its_own_window(self) -> None:
        base = self.proxy.lanes["openai"]
        base.effective_rpd = 1

        first = await asyncio.to_thread(
            self._post_headers, {"Authorization": "Bearer sk-static"}
        )
        self.assertIn("choices", first)
        # The base lane's day is now spent. A session token must not inherit that 429.
        oauth = await asyncio.to_thread(
            self._post_headers, {"Authorization": "Bearer ya29.session"}
        )
        self.assertIn("choices", oauth)
        self.assertIn("openai#shared", self.proxy.lanes)
        self.assertEqual(base.snapshot()["rpd_used"], 1)
        self.assertEqual(self.proxy.lanes["openai#shared"].snapshot()["rpd_used"], 1)
        self.assertTrue(base.snapshot()["provider"].startswith("openai ["))

    async def test_local_429_names_the_bound_key(self) -> None:
        base = self.proxy.lanes["openai"]
        base.effective_rpd = 1
        key_fp = _fp({"Authorization": "Bearer sk-limit"})

        await asyncio.to_thread(
            self._post_headers, {"Authorization": "Bearer sk-limit"}
        )
        with self.assertRaises(urllib.error.HTTPError) as caught:
            await asyncio.to_thread(
                self._post_headers, {"Authorization": "Bearer sk-limit"}
            )
        body = caught.exception.read().decode("utf-8")
        self.assertEqual(caught.exception.code, 429)
        self.assertIn(f"openai [{key_fp}]", body)
        self.assertNotIn("sk-limit", body)

    async def test_child_lane_local_429_names_its_key(self) -> None:
        await asyncio.to_thread(
            self._post_headers, {"Authorization": "Bearer sk-alpha"}
        )
        beta_fp = _fp({"Authorization": "Bearer sk-beta"})
        beta_lane, _ = await self.proxy._resolve_lane_and_limits(
            self._profile("sk-beta")
        )
        self.assertEqual(beta_lane.credential, beta_fp)
        beta_lane.effective_rpd = 1

        await asyncio.to_thread(
            self._post_headers, {"Authorization": "Bearer sk-beta"}
        )
        with self.assertRaises(urllib.error.HTTPError) as caught:
            await asyncio.to_thread(
                self._post_headers, {"Authorization": "Bearer sk-beta"}
            )
        body = caught.exception.read().decode("utf-8")
        self.assertEqual(caught.exception.code, 429)
        self.assertIn(f"openai [{beta_fp}]", body)
        self.assertNotIn("sk-beta", body)

    async def test_oauth_first_then_static_gets_a_key_lane(self) -> None:
        base = self.proxy.lanes["openai"]
        base.effective_rpd = 1

        oauth = await asyncio.to_thread(
            self._post_headers, {"Authorization": "Bearer ya29.first"}
        )
        self.assertIn("choices", oauth)
        static = await asyncio.to_thread(
            self._post_headers, {"Authorization": "Bearer sk-late"}
        )
        self.assertIn("choices", static)
        static_fp = _fp({"Authorization": "Bearer sk-late"})
        self.assertEqual(base.credential, SHARED)
        self.assertIn(f"openai#{static_fp}", self.proxy.lanes)
        self.assertEqual(self.proxy.lanes[f"openai#{static_fp}"].credential, static_fp)

    async def test_concurrent_first_use_splits_into_one_lane_per_key(self) -> None:
        alpha = asyncio.to_thread(
            self._post_headers, {"Authorization": "Bearer sk-alpha"}
        )
        beta = asyncio.to_thread(
            self._post_headers, {"Authorization": "Bearer sk-beta"}
        )
        first, second = await asyncio.gather(alpha, beta)
        self.assertIn("choices", first)
        self.assertIn("choices", second)

        alpha_fp = _fp({"Authorization": "Bearer sk-alpha"})
        beta_fp = _fp({"Authorization": "Bearer sk-beta"})
        bindings = {self.proxy.lanes["openai"].credential}
        bindings.update(
            name.split("#", 1)[1]
            for name in self.proxy.lanes
            if name.startswith("openai#")
        )
        self.assertEqual(bindings, {alpha_fp, beta_fp})
        self.assertEqual(
            len(
                [
                    name
                    for name in self.proxy.lanes
                    if name == "openai" or name.startswith("openai#")
                ]
            ),
            2,
        )

    async def test_keyless_after_a_static_key_gets_its_own_window(self) -> None:
        base = self.proxy.lanes["openai"]
        base.effective_rpd = 1

        first = await asyncio.to_thread(
            self._post_headers, {"Authorization": "Bearer sk-static"}
        )
        self.assertIn("choices", first)
        keyless = await asyncio.to_thread(self._post_headers, {})
        self.assertIn("choices", keyless)
        self.assertIn("openai#shared", self.proxy.lanes)

    async def test_cap_is_visible_in_status(self) -> None:
        self.proxy.config.max_key_lanes = 0
        await self.proxy._resolve_lane_and_limits(self._profile("sk-alpha"))
        await self.proxy._resolve_lane_and_limits(self._profile("sk-beta"))
        self.assertTrue(self.proxy._lane_cap_warned)
        status = json.loads(await asyncio.to_thread(self._get_status))
        self.assertEqual(status["lane_by_key"], True)
        self.assertEqual(status["max_key_lanes"], 0)
        self.assertTrue(status["key_lane_cap_reached"])

    async def test_shared_lane_is_created_at_the_lane_cap(self) -> None:
        alpha_fp = _fp({"Authorization": "Bearer sk-alpha"})
        self.proxy.config.max_key_lanes = 0
        await self.proxy._resolve_lane_and_limits(self._profile("sk-alpha"))
        shared, _ = await self.proxy._resolve_lane_and_limits(
            self._profile("ya29.session")
        )
        # A new static key still falls back to the provider lane at the cap.
        fallback, _ = await self.proxy._resolve_lane_and_limits(
            self._profile("sk-beta")
        )
        self.assertEqual(shared.name, "openai")
        self.assertEqual(shared.credential, SHARED)
        self.assertIn("openai#shared", self.proxy.lanes)
        self.assertEqual(fallback.credential, alpha_fp)
        self.assertTrue(self.proxy._lane_cap_warned)

    async def test_cap_fallback_shares_the_base_window(self) -> None:
        self.proxy.config.max_key_lanes = 0
        base = self.proxy.lanes["openai"]
        base.effective_rpd = 1
        alpha_fp = _fp({"Authorization": "Bearer sk-alpha"})

        await asyncio.to_thread(
            self._post_headers, {"Authorization": "Bearer sk-alpha"}
        )
        with self.assertRaises(urllib.error.HTTPError) as caught:
            await asyncio.to_thread(
                self._post_headers, {"Authorization": "Bearer sk-beta"}
            )
        body = caught.exception.read().decode("utf-8")
        self.assertEqual(caught.exception.code, 429)
        self.assertIn(f"openai [{alpha_fp}]", body)
        status = json.loads(await asyncio.to_thread(self._get_status))
        self.assertTrue(status["key_lane_cap_reached"])

    async def test_lane_by_key_can_be_disabled(self) -> None:
        self.cfg.lane_by_key = False
        alpha_lane, _ = await self.proxy._resolve_lane_and_limits(self._profile("sk-alpha"))
        beta_lane, _ = await self.proxy._resolve_lane_and_limits(self._profile("sk-beta"))
        self.assertIs(alpha_lane, beta_lane)
        self.assertFalse([name for name in self.proxy.lanes if "#" in name])

    async def test_lane_cap_falls_back_instead_of_erroring(self) -> None:
        self.proxy.config.max_key_lanes = 0
        alpha_lane, _ = await self.proxy._resolve_lane_and_limits(self._profile("sk-alpha"))
        beta_lane, _ = await self.proxy._resolve_lane_and_limits(self._profile("sk-beta"))
        self.assertIs(alpha_lane, beta_lane)

    async def test_auth_error_passes_through_without_retry_or_cooldown(self) -> None:
        _MockUpstreamHandler.force_status = 401
        _MockUpstreamHandler.force_body = b'{"error":{"message":"invalid key"}}'

        def call() -> tuple[int, bytes, dict]:
            req = urllib.request.Request(
                f"{self.proxy_url}/chat/completions",
                data=b'{"model":"gpt-5"}',
                headers={"Content-Type": "application/json", "Authorization": "Bearer revoked"},
                method="POST",
            )
            try:
                urllib.request.urlopen(req, timeout=5.0)
                return 200, b"", {}
            except urllib.error.HTTPError as exc:
                return exc.code, exc.read(), dict(exc.headers)

        code, body, headers = await asyncio.to_thread(call)
        self.assertEqual(code, 401)
        self.assertEqual(body, b'{"error":{"message":"invalid key"}}')
        self.assertIn("www-authenticate", {k.lower() for k in headers})
        self.assertEqual(len(_MockUpstreamHandler.recorded_paths), 1, "401 must not be retried")
        self.assertEqual(
            self.proxy.lanes["openai"].snapshot()["cooldown_remaining_sec"],
            0,
            "an auth failure must not bench the lane",
        )


class TestDemoCommand(unittest.TestCase):
    def test_zero_key_demo_completes(self) -> None:
        from llm_pacer.demo import run_demo

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            exit_code = asyncio.run(run_demo(requests=3))
        output = buffer.getvalue()
        self.assertEqual(exit_code, 0)
        self.assertIn("0 upstream 429s, 0 fallbacks", output)
        self.assertIn("model_fallbacks=0", output)


if __name__ == "__main__":
    unittest.main(verbosity=2)
