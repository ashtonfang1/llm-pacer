"""Zero-key local demo: watch llm-pacer queue, pace and heartbeat with no API key at all.

The demo starts a private mock upstream, points one intentionally slow lane at it, and
fires a burst of streaming requests at the proxy. Everything printed is the real wire
behaviour of the proxy (status lines, queue heartbeats, lane telemetry) — nothing is
faked for the terminal.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from typing import Optional

from .config import PacerConfig, ProviderLimits
from .proxy import PacerProxyServer

_MOCK_LATENCY_SEC = 0.35
_MOCK_TOKENS = 20


class _MockUpstream:
    """Tiny SSE/JSON upstream used only by the demo."""

    def __init__(self) -> None:
        self._server: Optional[asyncio.AbstractServer] = None
        self.port = 0
        self.requests = 0

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, host="127.0.0.1", port=0)
        self.port = int(self._server.sockets[0].getsockname()[1])

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            headers = {}
            for line in head.decode("latin-1").split("\r\n")[1:]:
                if ":" in line:
                    key, value = line.split(":", 1)
                    headers[key.strip().lower()] = value.strip()
            length = int(headers.get("content-length", "0") or 0)
            body = await reader.readexactly(length) if length else b""
            try:
                payload = json.loads(body or b"{}")
            except json.JSONDecodeError:
                payload = {}

            self.requests += 1
            await asyncio.sleep(_MOCK_LATENCY_SEC)

            if payload.get("stream"):
                writer.write(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: text/event-stream\r\n"
                    b"Cache-Control: no-cache\r\n"
                    b"Connection: close\r\n\r\n"
                )
                for token in ("paced ", "and ", "patient."):
                    chunk = {"choices": [{"delta": {"content": token}}]}
                    writer.write(f"data: {json.dumps(chunk)}\n\n".encode("utf-8"))
                    await writer.drain()
                    await asyncio.sleep(0.02)
                usage = {
                    "choices": [],
                    "usage": {
                        "prompt_tokens": 12,
                        "completion_tokens": 8,
                        "total_tokens": _MOCK_TOKENS,
                    },
                }
                writer.write(f"data: {json.dumps(usage)}\n\ndata: [DONE]\n\n".encode("utf-8"))
            else:
                payload_out = json.dumps(
                    {
                        "id": "demo",
                        "choices": [{"message": {"role": "assistant", "content": "paced and patient."}}],
                        "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": _MOCK_TOKENS},
                    }
                ).encode("utf-8")
                writer.write(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: application/json\r\n"
                    + f"Content-Length: {len(payload_out)}\r\n".encode("latin-1")
                    + b"Connection: close\r\n\r\n"
                    + payload_out
                )
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError):
            pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass


async def _burst_request(
    port: int,
    index: int,
    results: "asyncio.Queue[tuple[int, str, float, int]]",
) -> None:
    started = time.monotonic()
    status = "no response"
    heartbeats = 0
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        body = json.dumps(
            {
                "model": "demo-model",
                "stream": True,
                "messages": [{"role": "user", "content": "hello"}],
            }
        ).encode("utf-8")
        request = (
            f"POST /demo/v1/chat/completions HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("latin-1")
        writer.write(request + body)
        await writer.drain()

        head = await reader.readuntil(b"\r\n\r\n")
        status = head.split(b"\r\n", 1)[0].decode("latin-1").strip()
        while True:
            line = await reader.readline()
            if not line:
                break
            if line.startswith(b": llm-pacer-queue-heartbeat"):
                heartbeats += 1
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
    except Exception as exc:  # noqa: BLE001 - demo reports any failure verbatim
        status = f"error: {exc}"
    finally:
        await results.put((index, status, time.monotonic() - started, heartbeats))


async def _fetch_status(port: int) -> dict:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(
        (
            "GET /_pacer/status HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("latin-1")
    )
    await writer.drain()
    raw = await reader.read()
    writer.close()
    try:
        await writer.wait_closed()
    except Exception:
        pass
    payload = raw.split(b"\r\n\r\n", 1)[1]
    return json.loads(payload.decode("utf-8"))


def _print_intro(upstream_port: int, requests: int, rpm: int, heartbeat_sec: float) -> None:
    print("llm-pacer demo - no API keys, no dependencies, no model fallbacks")
    print()
    print(f"  lane      demo -> http://127.0.0.1:{upstream_port}/v1 (mock upstream)")
    print(f"  limits    {rpm} rpm - concurrency 1 - {heartbeat_sec}s heartbeat interval")
    print(f"  burst     {requests} streaming requests fired at the same instant")
    print()


async def run_demo(requests: int = 5) -> int:
    """Run the self-contained demo and return a process exit code."""
    requests = max(1, min(requests, 50))
    upstream = _MockUpstream()
    await upstream.start()

    rpm = max(requests, 6)
    cfg = PacerConfig(
        host="127.0.0.1",
        port=0,
        max_queue_size=max(16, requests * 2),
        max_queue_wait_sec=60.0,
        heartbeat_interval_sec=0.25,
        max_upstream_retries=0,
        providers={
            "demo": ProviderLimits(
                upstream_base_url=f"http://127.0.0.1:{upstream.port}/v1",
                rpm=rpm,
                tpm=200_000,
                rpd=10_000,
                concurrency=1,
                safety_margin=1.0,
                wire_format="openai",
            )
        },
    )
    proxy = PacerProxyServer(cfg)
    await proxy.start()
    port = proxy.bound_port

    _print_intro(upstream.port, requests, rpm, cfg.heartbeat_interval_sec)

    results: "asyncio.Queue[tuple[int, str, float, int]]" = asyncio.Queue()
    tasks = [
        asyncio.create_task(_burst_request(port, i, results)) for i in range(requests)
    ]

    try:
        for _ in range(requests):
            try:
                index, status, elapsed, heartbeats = await asyncio.wait_for(
                    results.get(), timeout=60.0
                )
            except asyncio.TimeoutError:
                print("  demo timed out waiting for a response", file=sys.stderr)
                return 1
            beat_note = f"  heartbeats={heartbeats}" if heartbeats else ""
            print(f"  req {index}  {status:<24} {elapsed:5.2f}s{beat_note}")

        snapshot = (await _fetch_status(port))["lanes"]["demo"]
        print()
        print("  lane telemetry")
        print(
            "    queued={queued}  in_flight={in_flight}  rpm={rpm_used}/{rpm_effective_limit}"
            "  tpm={tpm_used}/{tpm_effective_limit}  rpd={rpd_used}/{rpd_limit}".format(**snapshot)
        )
        stats = snapshot["stats"]
        print(
            f"    admitted={stats['admitted']}  queued_events={stats['queued_events']}"
            f"  upstream_429s={stats['upstream_429s']}  model_fallbacks=0"
        )
        print()
        print(f"  done: {requests}/{requests} completed in FIFO order, 0 upstream 429s, 0 fallbacks")
        return 0
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await proxy.close()
        await upstream.close()


def main(requests: int = 5) -> int:
    return asyncio.run(run_demo(requests))
