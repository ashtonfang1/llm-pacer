<div align="center">

# llm-pacer

**Your AI coding agent doesn't need a faster model. It needs to wait its turn.**

New here? llm-pacer keeps Claude Code, Codex, Gemini CLI and other AI coding tools
from failing with `429 Too Many Requests` when they burst at the same time. It queues
the extra requests on your own machine and sends them in order — same model, same
payload, no downgrade.

Under the hood: a zero-dependency local proxy that holds bursty LLM traffic in strict
per-provider FIFO queues, paces it to your real RPM / TPM / RPD windows, and keeps
streaming CLI sockets alive with SSE heartbeats — **without ever swapping your model**.

[![CI](https://github.com/ashtonfang1/llm-pacer/actions/workflows/ci.yml/badge.svg)](https://github.com/ashtonfang1/llm-pacer/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)
[![Dependencies: none](https://img.shields.io/badge/dependencies-0-brightgreen.svg)](#design-rules-non-negotiable)
[![License: MIT](https://img.shields.io/badge/license-MIT-yellow.svg)](LICENSE)
[![PRs welcome](https://img.shields.io/badge/PRs-welcome-brightgreen.svg)](CONTRIBUTING.md)
[![Website](https://img.shields.io/badge/website-live-f5c469.svg)](https://ashtonfang1.github.io/llm-pacer/)

<img src="assets/demo.gif" alt="llm-pacer demo: five bursty streaming requests, queued in FIFO order with SSE heartbeats, ending with zero upstream 429s" width="880">

</div>

---

## The problem

Agentic CLIs issue bursts, not steady traffic. A single tool loop can fire five
requests in two seconds: read the file, run the tests, patch, re-run, summarize.
On free tiers and standard API tiers that burst hits the provider's requests-per-minute
ceiling, the SDK retries with backoff, the retries collide with the next burst, and the
run dies mid-refactor with `429 RESOURCE_EXHAUSTED` or `rate_limit_error`.

The usual fixes are worse than the crash:

- **Model fallbacks** silently downgrade your prompt to a weaker model, so the code
  you get back is not the code you asked for.
- **Fail-fast limiters** return a local `429` immediately instead of waiting, which
  just moves the crash into your CLI.
- **Retry storms** from multiple SDKs pile up on the same quota and make it worse.

`llm-pacer` takes the third option: **queue, don't fail, don't downgrade.**

## What it does

| | |
| :--- | :--- |
| **Strict FIFO per provider lane** | Five concurrent agent requests enter one queue and leave in the order they arrived — no starvation, no reordering. |
| **Sliding RPM / TPM / RPD pacing** | 60-second request and token windows plus a 24-hour request window, with a safety margin under the provider's hard limit. |
| **SSE heartbeats while queued** | A stream that has to wait is answered with `200 OK` and `: llm-pacer-queue-heartbeat` comment frames, so CLI read timers never drop the socket. |
| **429 cooldown, same model** | Upstream `429`/`503`/`529` pauses the whole lane using `Retry-After`, `retry-after-ms`, `x-ratelimit-reset-*` or Gemini's `retryDelay`, then replays the identical request. |
| **Zero payload rewriting** | Native Gemini `/v1beta` and `/v1beta/openai`, Anthropic `/v1/messages`, OpenAI `/v1/chat/completions` and `/v1/responses`, NDJSON, and WebSocket upgrades are forwarded with bodies untouched. Transport headers are rebuilt (hop-by-hop headers dropped, `Accept-Encoding: identity` so token usage stays inspectable), never the payload. |
| **Isolated lanes** | Every provider gets its own queue and its own windows, so Groq traffic can never starve your Gemini quota. Named lanes are unlimited; dynamically discovered hosts are capped at 256 to bound memory. |
| **A lane per key** | One key or a whole key ring: each additional static API key on a provider gets its own FIFO, windows and `429` cooldown, so a key manager can use every key's quota and one key cannot stall the others. Keys are forwarded untouched, never stored, and shown in `/status` only as a short fingerprint. |

## Try it in 10 seconds (no API key)

```bash
git clone https://github.com/ashtonfang1/llm-pacer
cd llm-pacer

python3 -m llm_pacer demo
```

The demo starts a local mock upstream, points one deliberately slow lane at it, and
fires five streaming requests at the same instant. You are watching the real proxy:
FIFO admission, heartbeats on the wire, and live lane telemetry — no keys, no network,
no dependencies.

```
  req 0  HTTP/1.1 200 OK           0.43s
  req 1  HTTP/1.1 200 OK           0.84s  heartbeats=1
  req 4  HTTP/1.1 200 OK           2.09s  heartbeats=6
    admitted=5  queued_events=4  upstream_429s=0  model_fallbacks=0
```

## Install

```bash
# run from a checkout (no install, no dependencies)
python3 -m llm_pacer serve

# or install the `llm-pacer` command
pipx install git+https://github.com/ashtonfang1/llm-pacer
# pip install .

# or run the container (binds 0.0.0.0 inside the container)
docker build -t llm-pacer . && docker run --rm -p 127.0.0.1:8787:8787 llm-pacer
```

Requires **Python 3.10+**. No third-party packages, ever — the whole proxy is stdlib
`asyncio`, `http.client` and `ssl`; the tests use stdlib `unittest`.

## Point your CLI at it

```bash
eval "$(llm-pacer env)"      # shell-safe exports for every provider
llm-pacer env --cli codex    # raw config block for one CLI
```

```bash
export ANTHROPIC_BASE_URL="http://127.0.0.1:8787"        # Claude Code, Anthropic SDKs
export OPENAI_BASE_URL="http://127.0.0.1:8787/v1"        # Codex, Aider, Cline, OpenAI SDKs
export OPENAI_MAX_RETRIES=0                               # let the queue do the waiting
export GOOGLE_GEMINI_BASE_URL="http://127.0.0.1:8787"     # Gemini CLI
```

Ready-made blocks: `llm-pacer env --cli <opencode|codex|goose|aichat|mods|gemini|claude>`.

| CLI pattern | Support | Mechanism |
| :--- | :--- | :--- |
| Env base-URL CLIs (Gemini CLI, Claude Code, Aider, Cline, llm, fabric) | Full pacing | `*_BASE_URL` exports |
| Config-file agents (OpenCode, Codex v0.119+, Goose, AIChat, Mods) | Full pacing | `llm-pacer env --cli <name>` |
| Multi-provider CLIs (Groq, OpenRouter, DeepSeek, Mistral, xAI, Ollama, vLLM) | Full pacing, isolated lanes | `/groq/v1`, `/openrouter/v1`, custom lanes |
| Realtime / WebSocket CLIs (`/v1/realtime`) | Session + concurrency paced | `101 Switching Protocols` relay |
| Hardcoded-endpoint CLIs (`HTTPS_PROXY` only) | Connection + concurrency paced | `HTTP CONNECT` tunnel (TLS stays encrypted) |

## Routes

Every provider gets a lane. Three ways to address one:

```text
http://127.0.0.1:8787/v1/chat/completions                 # built-in openai lane
http://127.0.0.1:8787/groq/v1/chat/completions            # named lane (lazy built-in preset)
http://127.0.0.1:8787/v1beta/openai/chat/completions      # Gemini's OpenAI-compatible endpoint
http://127.0.0.1:8787/https://api.cerebras.ai/v1          # any host, no config needed
```

That third route matters if your CLI only speaks OpenAI: it reaches Gemini's
OpenAI-compatible API while being paced against the **gemini** lane's quota, not the
OpenAI one.

Built-in lazy presets: `openrouter`, `groq`, `deepseek`, `mistral`, `together`, `xai`,
`fireworks`, `cerebras`, `perplexity`, `cohere`, `ollama` — plus unlimited custom lanes
from JSON, env vars, or `X-Pacer-Lane` / `X-Pacer-Upstream` headers.

**Path healing** is included, because real CLIs join URLs badly:

```text
/v1/v1/chat/completions          -> /v1/chat/completions
/chat/completions                -> /v1/chat/completions
/messages                        -> /v1/messages
https://api.groq.com/openai/v1 + /v1/chat/completions -> /openai/v1/chat/completions
https://open.bigmodel.cn/api/paas/v4 + /chat/completions -> /api/paas/v4/chat/completions
```

## Keys, key managers and aggregators

llm-pacer never reads, validates, stores or rewrites your credentials. `Authorization`
(Bearer, Token, Key, Basic), `x-api-key`, `x-goog-api-key`, `api-key` and Gemini's
`?key=` parameter are forwarded upstream exactly as received, so a CLI whose key comes
from a key manager works unchanged. A request with no credential is never rejected; it
uses the shared lane.

**One key or a key ring.** The first credential class to use a provider owns its base
lane (a static key, or the shared lane for session/keyless traffic), so a normal
single-key setup has exactly the queues, names and metrics it always had. Every additional key gets a sibling lane with the same limits — its own FIFO,
RPM/TPM/RPD windows and `429` cooldown. That is what a rotating key pool needs: each
key spends its own quota, and a `429` on one key cannot bench traffic on another. The
`/status` payload shows a short, salted fingerprint per keyed lane, never the key
itself, and fingerprints cannot be correlated across runs.

**Static keys vs session credentials.** Only long-lived keys claim a lane of their own.
OAuth tokens (`ya29.*`, `sk-ant-oat*`), JWTs and signed `Authorization` schemes (AWS
SigV4, OAuth1, Digest) change on every request; they share one `shared` lane instead of
creating a lane per signature, because a fresh window per refresh would defeat the
pacer. If a static key already owns the provider lane, rotating and keyless traffic
gets a sibling shared lane, so it never inherits that key's exhausted day or its
`429`. A JWT front door that injects the provider key in `x-api-key` is keyed by the
injected key — the credential the upstream actually charges.

For opaque shapes detection cannot know, add a prefix to `shared_token_prefixes`
(JSON list, or comma-separated `PACER_SHARED_TOKEN_PREFIXES`), or send an internal
header stripped before forwarding: `X-Pacer-Credential: shared` marks one request's
token as rotating, `none` treats it as keyless (the shared lane), and naming a source
(`authorization`, `x-api-key`, `x-goog-api-key`, `api-key`, `query`) keys by that
credential instead — useful when a static gateway key in `Authorization` hides the
provider key the upstream charges. A named source that is absent is treated as
keyless rather than falling back to a different credential.

Set `lane_by_key` to `false` (`PACER_LANE_BY_KEY=0` or `--no-lane-by-key`) when several
keys belong to one org-wide quota and should share a single window.

Sibling key lanes count toward `max_key_lanes` (default 256; the provider's base lane
does not count). At the cap, new static keys share the provider lane rather than
erroring, but the shared lane is still created so session and keyless traffic keep
their own window. Raise `max_key_lanes` for a larger key ring; `/_pacer/status` reports
the cap and `key_lane_cap_reached: true` so the loss of static-key isolation is
visible.

**Pointing at a gateway.** If an app in front of your providers (LiteLLM, a key
manager, a local router) exposes one OpenAI-compatible endpoint, give that app a lane
and keep using its key:

```bash
python3 -m llm_pacer serve --upstream keyring=http://127.0.0.1:4000/v1
export OPENAI_BASE_URL="http://127.0.0.1:8787/keyring/v1"
```

llm-pacer paces the burst and forwards the app's `Authorization` header untouched; the
app keeps ownership of the provider keys. When that app is instead the one sending
requests through llm-pacer with different provider keys, each key gets the isolated
lane described above.

**Not visible under `HTTPS_PROXY`.** A `CONNECT` tunnel is encrypted end to end, so
per-key lanes need base-URL routing (or `X-Pacer-Lane`); in tunnel mode pacing is per
host and concurrency only.

## Configure limits

Limits are yours to set. The queue dispatches at `rpm × safety_margin` and
`tpm × safety_margin` (default margin `0.92`), so the configured number stays slightly
below the provider's hard cliff — `rpm: 15` means an effective 13 requests per minute.
`llm-pacer status` always reports the limit it is actually pacing to
(`rpm_used / rpm_effective_limit`). Defaults are conservative starting points, not
guesses about your plan.

```jsonc
// pacer.config.json
{
  "port": 8787,
  "lane_by_key": true,
  "max_key_lanes": 256,
  "shared_token_prefixes": [],
  "heartbeat_interval_sec": 8.0,
  "max_upstream_retries": 2,
  "default_provider_limits": { "rpm": 30, "tpm": 100000, "rpd": 10000, "concurrency": 3 },
  "providers": {
    "gemini":    { "upstream_base_url": "https://generativelanguage.googleapis.com",
                   "rpm": 15, "tpm": 250000, "rpd": 1500, "concurrency": 2,
                   "safety_margin": 0.92 },
    "anthropic": { "upstream_base_url": "https://api.anthropic.com",
                   "rpm": 50, "tpm": 40000, "rpd": 10000, "concurrency": 3 },
    "my-vllm":   { "upstream_base_url": "http://127.0.0.1:8000/v1",
                   "rpm": 600, "tpm": 2000000, "rpd": 100000, "concurrency": 8 }
  }
}
```

```bash
python3 -m llm_pacer serve --config pacer.config.json \
  --upstream my-vllm=http://127.0.0.1:8000/v1 \
  --set-rpm groq=25 --set-tpm openrouter=150000

# or entirely from the environment
export PACER_GROQ_RPM=25
export PACER_MY_LANE_UPSTREAM=https://api.example.com/v1
export PACER_LANE_BY_KEY=0   # opt out: one shared window per provider
export PACER_MAX_KEY_LANES=512
export PACER_SHARED_TOKEN_PREFIXES="opaque-,AQ."  # extra rotating-token shapes
```

## Watch the queue

```bash
llm-pacer status                      # pretty JSON from /_pacer/status
curl -s localhost:8787/_pacer/health  # liveness
```

Each lane reports `queued`, `in_flight`, `rpm_used / rpm_effective_limit`,
`tpm_used / tpm_effective_limit`, `rpd_used / rpd_limit`, `cooldown_remaining_sec`,
and counters for admissions, queue-full rejections, timeouts and upstream `429`s.
Keyed lanes also carry `credential`: `null` until used, a short salted fingerprint for
a static key, or `"shared"` for rotating and keyless traffic, and `provider` includes
the binding (`openai [<fp>]`) so a local `429` names the key. The payload also reports
`lane_by_key`, `max_key_lanes` and `key_lane_cap_reached`.

## How it works

```text
CLI / SDK ──▶ detect lane + wire format ──▶ per-provider FIFO queue
                                                  │
                        sliding RPM/TPM/RPD + concurrency gate
                                                  │
                          : heartbeat  (only while the request waits)
                                                  ▼
                     upstream (payload untouched, same model)
                                                  │
                     usage reconciled from the response into the TPM window
```

- **Detection** uses paths and headers, never `User-Agent` or CLI names, so new CLIs
  work the day they ship.
- **Reservation, then reconciliation**: a request reserves an estimated token budget,
  and the actual `usage` from the response replaces it, so the TPM window converges on
  reality instead of drifting.
- **Cooldowns are lane-wide**: one upstream `429` benches that lane for everyone on
  it — the provider when keys share a lane, or just the one key when they do not — so
  a second CLI on the same key cannot hammer the wall behind your back, and a second
  key is not punished for the first key's limit.

## Measured, not asserted

The claims above are pinned by tests that fail when the behaviour regresses:

- **Streaming latency** — a deliberately trickling upstream sends one frame, waits
  1.5 s, then finishes. The first frame reaches the client in milliseconds; with a plain
  `read(4096)` the same test measures 1.5 s and fails.
- **Shutdown** — `close()` returns in under 0.1 s with a live SSE stream open, instead
  of waiting for the upstream to finish.
- **Abandoned requests** — a client that hangs up while still queued is never dispatched
  upstream, and its concurrency slot is returned rather than leaked.
- **Key isolation** — two keys on one provider hold independent concurrency slots and
  cooldowns, session/keyless traffic cannot inherit a static key's exhausted window,
  and a `401` from a revoked key is passed through without a retry or a lane cooldown.
  Signed requests (SigV4, OAuth1) never create lanes. Credentials reach the upstream
  byte for byte; the status payload never contains one.

## Design rules (non-negotiable)

1. **No model fallbacks.** A request either reaches the model you named or fails loudly.
2. **No payload rewriting.** Thinking blocks, prompt caching, tool calls, multimodal
   parts and unknown fields survive untouched.
3. **No hidden local `429`s for burst traffic.** Waiting is the feature.
4. **No third-party runtime dependencies.** `git clone` and run.

## When not to use this

`llm-pacer` is a pacer, not a gateway. It does not route between models, manage
virtual keys, log prompts, or give you a dashboard — LiteLLM or Portkey are better
fits for that. Your keys stay in your client and are forwarded untouched; llm-pacer
only counts them. It does one thing: keep bursty single-model traffic inside a quota
you already have.

One caveat: a client that sends a request and then shuts down its write half is
indistinguishable from one that hung up, so if it is still queued it gets a `499`
rather than a completion.

## Development

```bash
make test        # python3 -m unittest discover -s tests -v   (stdlib only, no deps)
make run         # serve with examples/pacer.config.json
make check-site  # validate the Pages site exactly as CI does
```

The landing page and its 429 guides live in `site/` and are published to
<https://ashtonfang1.github.io/llm-pacer/>. [docs/seo.md](docs/seo.md) records what the
build checks, how to submit the sitemap to Google, and the custom-domain checklist.

The suite covers strict FIFO ordering, path healing, named and dynamic lanes, SSE
heartbeats, `429` cooldown and retry, WebSocket upgrade relay, `CONNECT` tunnelling,
SSRF blocking, on-demand lane creation, first-byte streaming latency (a plain `read()`
buffers every SSE frame until 4 KiB arrive; the test fails in 1.5 s if that regresses),
client-disconnect slot release, and the zero-key demo. CI runs it on Python 3.10,
3.11, 3.12 and 3.13.

## Star this if…

…you have ever watched a 40-minute refactor die on a `429`, and you would rather it
waited ten seconds. Stars are how the next person with that problem finds this.

Contributions are welcome — see [CONTRIBUTING.md](CONTRIBUTING.md) for the
non-negotiables and the quick start.

## License

MIT — see [LICENSE](LICENSE).
