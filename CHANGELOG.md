# Changelog

All notable changes to this project are documented here. This project follows
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **Key-aware lanes.** The first credential class a provider sees keeps the provider
  lane; every additional static key gets its own FIFO, RPM/TPM/RPD windows and `429`
  cooldown, so a key manager or rotating key pool spends each key's quota and one
  key's `429` cannot stall another. OAuth tokens, JWTs and signed `Authorization`
  schemes (SigV4, OAuth1) share one sibling `shared` lane instead of churning a lane
  per signature, and they never inherit a static key's exhausted window. Extra opaque
  token prefixes come from `shared_token_prefixes` / `PACER_SHARED_TOKEN_PREFIXES`, or
  one request can say `X-Pacer-Credential: shared` or choose which credential to key
  by. `max_key_lanes` caps sibling key lanes; the shared lane is still created at the
  cap. Local `429` messages and `/status` name the bound key; credentials are forwarded
  byte for byte and appear in `/_pacer/status` only as a short, salted fingerprint.
  Opt out with `lane_by_key: false` or `PACER_LANE_BY_KEY=0`.
- **`--lane-by-key` / `--no-lane-by-key`** on `llm-pacer serve`.

## [0.2.0] — 2026-12-05

First public release.

### Added

- **Strict per-provider FIFO queues** with sliding 60-second RPM and TPM windows, a
  24-hour RPD window, active-concurrency caps and a configurable safety margin.
- **SSE keep-alive heartbeats** (`: llm-pacer-queue-heartbeat`) so streaming CLIs do not
  drop the socket while a request waits in the queue.
- **Lane-wide `429` / `503` / `529` cooldown** parsed from `Retry-After`,
  `retry-after-ms`, `x-ratelimit-reset-requests`, `x-ratelimit-reset-tokens` and Gemini's
  JSON `retryDelay`, replaying the identical request without changing models.
- **Native protocol pass-through**: Google Gemini (`/v1beta/models/*`), Anthropic
  `/v1/messages`, OpenAI `/v1/chat/completions` and `/v1/responses`, NDJSON streams, and
  WebSocket upgrades.
- **`/v1beta/openai` routing**: Gemini's OpenAI-compatible endpoint is served by the
  `gemini` lane, so OpenAI-only CLIs pace against Gemini quota instead of OpenAI's.
- **Unlimited named lanes** from JSON, CLI flags (`--upstream`, `--set-rpm`, `--set-tpm`)
  or `PACER_<NAME>_*` environment variables, plus lazy presets for OpenRouter, Groq,
  DeepSeek, Mistral, Together, xAI, Fireworks, Cerebras, Perplexity, Cohere and Ollama.
- **Zero-config dynamic routing**: `http://127.0.0.1:8787/https://<host>/v1`,
  `X-Pacer-Upstream` and `X-Pacer-Lane` create an isolated lane per host on first use.
- **Algebraic path healing**: duplicate `/v1/v1` and `/v1/v1beta` segments, bare
  `/chat/completions`, `/messages` and `/responses` paths, and base-URL prefix/suffix
  overlap are all normalised before the request leaves the proxy.
- **`HTTP CONNECT` tunnelling** with per-host connection pacing, so `HTTPS_PROXY`-only
  CLIs work without breaking TLS.
- **SSRF guards** blocking cloud metadata and link-local addresses for dynamic upstreams
  and tunnel targets.
- **`llm-pacer demo`**: a zero-key local demo of FIFO pacing, heartbeats and telemetry.
- **`llm-pacer env --cli <name>`** config templates for OpenCode, Codex, Goose, AIChat,
  Mods, Gemini CLI and Claude Code.
- **`/_pacer/health`** and **`/_pacer/status`** telemetry endpoints.
- CI on Python 3.10–3.13 with a zero-dependency test suite (`tests/`).

### Changed

- The proxy owns its upstream thread pool (sized from `max_queue_size`) instead of
  borrowing asyncio's default executor, so streams on lazily created lanes are not
  serialised behind a pool the app never sized.

### Fixed

- **Abandoned requests still spent quota.** A request whose client disconnected while it
  waited in the queue was dispatched upstream as soon as a slot opened. The wait now
  watches the connection and abandons it, and `acquire()` cleans up its waiter on
  cancellation so no concurrency slot is left behind.
- **A failed keep-alive write could wedge a lane forever.** Any exception from the
  heartbeat other than a timeout left the waiter in the FIFO; the slot was later granted
  to a task that no longer existed, so that lane never admitted another request. Every
  exit path now dequeues the waiter and returns a granted lease.
- **Half-closed clients got silence.** A client that shutdown its write half while queued
  now receives `499 Client Closed Request` instead of an empty connection.
- **Request bodies are capped.** Negative or non-numeric `Content-Length` headers are
  `400`, bodies over 64 MiB are `413`, so a bogus length cannot park a handler.
- **Malformed request framing answered with 502.** A non-numeric `Content-Length` or
  chunk size is now a 400 naming the offending header.
- **Ctrl-C did not cancel in-flight streams.** Shutdown waited for every open SSE
  connection, so a long generation kept streaming (and spending quota) after the user
  asked it to stop. Connections are now cancelled and the process exits immediately.
- **Streamed responses were buffered.** Reading the upstream with `read(4096)` held SSE
  frames until a 4 KiB block filled or the stream ended, which made token-by-token CLIs
  appear to hang. Frames are now forwarded as they arrive, with a test that fails if the
  buffering returns.
- A client disconnect during a streamed response could leave the upstream reader thread
  blocked on a full queue; it now stops promptly and the request is released.
- JSON error responses advertised `HTTP/1.1 <code> Error` instead of the correct reason
  phrase.
- A config containing only custom lanes raised `KeyError: 'openai'` for plain
  OpenAI-style traffic; the built-in lane is now created on demand.
