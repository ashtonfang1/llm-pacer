# Launch kit

Everything in the repository is done: code, tests, README, demo GIF, CI, release
workflow. Four settings live in **your** GitHub account and cannot be changed by a
push, so they are listed here with the exact steps. Everything else is copy-paste
launch material.

---

## 1. The four settings

**(a), (c) and (d) have `gh` one-liners; (b) and pinning are web-only.**

If `gh` is new to you, run `gh auth login` once, and use the web paths below if you
would rather not install it at all.

### a) Description and topics — 30 seconds

The description is the line under the repo name; topics are what GitHub search and
topic pages index. Both are empty right now.

```bash
gh repo edit ashtonfang1/llm-pacer \
  --description "Zero-dependency local rate-limit proxy for AI CLIs (Claude Code, Codex, Gemini CLI): strict FIFO queue, SSE keep-alives, no 429 storms." \
  --add-topic rate-limiting,rate-limiter,llm,ai-agents,claude-code,codex,gemini-cli,openai,anthropic,proxy,python,developer-tools
```

Without `gh`: **Settings → General → Description**, then the ⚙️ next to **About** on
the repo page for topics.

### b) Social preview — 1 minute, web only

GitHub has no API for this one.

**Settings → General → Social preview → Edit → upload `assets/social-preview.png`**
(1280×640, already in the repo).

This is the image X, Slack, Discord and iMessage show when someone pastes a link to
the repo. Without it they show a generic avatar. (Hacker News renders no previews.)

### c) First release — 1 minute

The tag is the trigger; do **not** create the release by hand.

```bash
git tag -a v0.2.0 -m "llm-pacer v0.2.0"   # skip if your clone already has the tag
git push origin v0.2.0
```

No terminal? **GitHub Desktop → History → right-click the commit → Create Tag… →
name it `v0.2.0` → Push origin.** That is a real tag push, so the workflow runs.
(Do not use the web "draft a release" form instead: a tag created that way does not
fire the `push` event, so you would get a release with no built files attached.)

`.github/workflows/release.yml` then runs the full test suite, builds the sdist and
wheel, and publishes the GitHub release with generated notes and both artifacts
attached. This path was verified locally with the same recipe (`python -m build` →
`llm_pacer-0.2.0.tar.gz` + `llm_pacer-0.2.0-py3-none-any.whl`, the wheel installs, and
`llm-pacer --version` reports 0.2.0). Check the Actions tab afterwards; if the run
fails, the build output is the first thing to look at. Confirm it worked with
`gh release view v0.2.0`.

Why it matters: a Releases entry, a downloadable version, a version badge in the
sidebar, and "v0.2.0" in the repo header instead of "no releases".

### d) Discussions — 10 seconds, optional

```bash
gh repo edit ashtonfang1/llm-pacer --enable-discussions
```

Or **Settings → Features → tick Discussions**. Then post a "Show your setup"
thread: questions get somewhere to go that is not the issue tracker.

### e) Check that a–d took effect

```bash
gh api repos/ashtonfang1/llm-pacer --jq '{description, topics, has_discussions}'  # after a and d
gh release view v0.2.0                                                             # after c
```

---

## 2. Launch posts

Post the Hacker News one first, then X, then Reddit an hour later. Reply to every
comment for the first two hours; that is what keeps a post on the front page.

### Show HN

**Title**

```
Show HN: Local proxy that stops your AI coding CLIs from 429ing each other
```

**First comment** (post it immediately, HN readers look for it)

```
I run Claude Code, Codex and Gemini CLI against the same paid quota. When one of
them bursts, all three start getting 429s, and a 40-minute refactor dies at minute
39. SDK retries do not help because the burst is the problem, not one unlucky
request.

llm-pacer is a localhost HTTP proxy: it queues requests FIFO per provider, keeps
the SSE connection warm with heartbeat comments while they wait, and when the
provider does push back it pauses that whole lane for the duration the provider
asked for — Retry-After, retry-after-ms, Gemini's retryDelay, or the reset headers
(that last one capped at 120 s), all jittered — then replays the same request
instead of retrying into the same wall.
It never routes to a different model, never rewrites the payload, and has zero
third-party dependencies (it is stdlib + asyncio, so `git clone` is the install).

`llm-pacer demo` runs a fake upstream and a burst of requests, so you can watch
the queue work in ten seconds without an API key.

Happy to answer anything about the pacing logic, SSE relay or the shutdown path.
```

Edit the first sentence to match what you actually run — that is the one detail a
Hacker News thread will check first.

### X / Bluesky

```
Your AI CLIs are fighting over one rate limit.

llm-pacer queues them FIFO on localhost, keeps the SSE alive while they wait,
and turns 429 storms into a short wait. No deps, no model routing, no payload
rewriting.

Ten-second demo, no API key:
github.com/ashtonfang1/llm-pacer
```

Attach `assets/demo.gif`.

### Reddit (r/ClaudeAI, r/LocalLLaMA — one at a time, a day apart)

**Title:** `I built a local proxy so my AI coding CLIs stop 429ing each other`

**Body**

```
Running two or three agent CLIs at once means they share one quota. One burst and
everything fails with 429, usually at the worst moment.

llm-pacer sits on localhost and does one thing: per-provider FIFO queue + pacing
inside a limit you set, with SSE heartbeats so the client does not time out while
it waits. When the provider pushes back anyway, it parks that lane for the duration
it asked for (Retry-After or the reset headers — the latter capped at 120 s — all
jittered) and replays the same request, instead of hammering retries.

What it deliberately does not do: route between models, rewrite payloads, log
prompts, or add a dashboard.

Zero dependencies, Python 3.10+, `llm-pacer demo` shows it working with a fake
upstream and no key: github.com/ashtonfang1/llm-pacer

Feedback welcome — especially if your CLI sends something it does not pace well.
```

---

## 3. First-hour checklist

- [ ] Repo pinned to your profile (profile page → **Customize your pins**) — free
      visibility from every profile visit
- [ ] Description + topics set
- [ ] Social preview uploaded
- [ ] `v0.2.0` tag pushed, release job green
- [ ] Discussions on
- [ ] Show HN posted, first comment posted, replies monitored
- [ ] X post with the GIF
- [ ] Star the repo from your own account (it shows in your followers' feeds)
