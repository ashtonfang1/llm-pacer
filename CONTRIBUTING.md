# Contributing to llm-pacer

Thanks for helping. This project is deliberately small: one stdlib-only process that
queues LLM traffic. Most good contributions are a test, a provider preset, or a bug
report with a repro.

## Quick start

```bash
git clone https://github.com/ashtonfang1/llm-pacer
cd llm-pacer
python3 -m llm_pacer demo        # zero-key end-to-end check
make test                        # full suite, no dependencies
```

Nothing to install: Python 3.10+ and the standard library are the whole toolchain.

## The four non-negotiables

A pull request that breaks any of these will be declined, however useful it is:

1. **No model fallbacks.** Never swap, downgrade or reroute a request to another model.
2. **No payload rewriting.** Do not parse-and-rebuild prompts, tool calls, thinking
   blocks or multimodal parts. Token counting may inspect a payload; it must not change it.
3. **No hidden local `429`s for burst traffic.** Waiting in the queue is the feature.
   Only a full queue, a queue timeout, or an exhausted daily quota may reject.
4. **No third-party runtime dependencies.** `dependencies = []` in `pyproject.toml`
   stays empty. Dev-only tooling is fine; it must not be imported at runtime.

## Good first contributions

- **Add a provider preset** in `llm_pacer/config.py` (`BUILTIN_PROVIDER_PRESETS`) with
  its OpenAI-compatible base URL and conservative limits, plus a test.
- **A CLI config template** in `llm_pacer/cli.py` (`CLI_CONFIG_TEMPLATES`), verified
  against the CLI's real config format.
- **A path-healing case** that a real CLI produces and we currently get wrong. Add the
  input/expected pair to `TestRoutingAndPathNormalization`.
- **A protocol edge case**: new usage shapes, new `Retry-After` formats, chunked
  request bodies, gzip, HTTP/1.0 clients.

## Changing the scheduler

The scheduler is the heart of the project (`llm_pacer/limiter.py`). If you touch it:

- Keep admission **strict FIFO**. Any priority scheme changes the product.
- Preserve `reserve → reconcile` token accounting: estimated at admission, actual from
  the response, never double-counted on retry.
- Add a deterministic test using the injected `clock=lambda: fake_now` pattern in
  `tests/test_pacer.py` rather than sleeping through real 60-second windows.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

- Every behaviour change needs a test that fails without your change.
- Tests must pass on Python 3.10–3.13 and must not require network access, API keys, or
  wall-clock waits longer than a few seconds.

## Pull requests

- One concern per PR. Describe the failure mode before the fix.
- Include the command you ran and its output.
- Match the surrounding style: `from __future__ import annotations`, typed signatures,
  stdlib only.
- Update `CHANGELOG.md` under `Unreleased` for user-visible changes.

## Reporting bugs

Use the bug report template and include:

- The CLI and version you pointed at the proxy (or the raw `curl`).
- Your lane config (`rpm`/`tpm`/`concurrency`) with secrets removed.
- The relevant `llm-pacer status` output and the proxy log lines around the failure.

Never paste API keys. Redact `Authorization` and `x-api-key` headers.

## Conduct

Be decent. See [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).
